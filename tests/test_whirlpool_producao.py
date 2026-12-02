import smtplib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.middleware.sessions import SessionMiddleware

from modules.whirlpool import portal_jobs, routes
from modules.whirlpool.config import WhirlpoolSettings
from modules.whirlpool.portal import ResultadoTransportePortal
from modules.whirlpool.portal_service import WhirlpoolPortalDryRunService
from modules.whirlpool.repository import WhirlpoolRepository
from modules.whirlpool.service import WhirlpoolService
from modules.whirlpool.smtp import WhirlpoolSMTP
from tests.test_whirlpool import workbook_bytes


@pytest.fixture
def production(monkeypatch, tmp_path):
    values = {
        "WHIRLPOOL_PORTAL_ENABLED": "true", "WHIRLPOOL_PORTAL_DRY_RUN": "false",
        "WHIRLPOOL_PORTAL_AUTHORIZED_USERS": "OPERADOR", "WHIRLPOOL_SMTP_ENABLED": "true",
        "WHIRLPOOL_PORTAL_URL_1": "https://portal.example/one",
        "WHIRLPOOL_PORTAL_URL_2": "https://portal.example/two",
        "WHIRLPOOL_PORTAL_USER_1": "test", "WHIRLPOOL_PORTAL_USER_2": "test",
        "WHIRLPOOL_PORTAL_PASSWORD_1": "test", "WHIRLPOOL_PORTAL_PASSWORD_2": "test",
        "WHIRLPOOL_MAIL_SUBJECT": "Assunto de teste $transporte",
        "WHIRLPOOL_MAIL_BODY": "Corpo de teste $planta",
        "SMTP_HOST": "smtp.example", "SMTP_PORT": "587", "SMTP_FROM": "smtp@example.com",
        "SMTP_TIMEOUT": "5", "SMTP_USER": "", "SMTP_PASSWORD": "",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)

    service = WhirlpoolService(settings=WhirlpoolSettings(data_dir=tmp_path / "private", smtp_enabled=True))
    monkeypatch.setattr(routes, "_service", lambda: service)
    monkeypatch.setattr(routes, "obter_client", lambda request: (
        SimpleNamespace(usuario=request.session["usuario"]) if request.session.get("ssw_session_id") else None
    ))
    monkeypatch.setattr(portal_jobs, "PORTAL_JOBS", {})
    monkeypatch.setattr(routes, "PORTAL_JOBS", portal_jobs.PORTAL_JOBS)

    def inline(job, worker):
        worker(job)
        job.status = "done"

    monkeypatch.setattr(portal_jobs, "executar_job", inline)
    monkeypatch.setattr(routes, "executar_job", inline)

    class Portal:
        def baixar_documentos(self, items, folder, log, progress):
            results = []
            for index, item in enumerate(items):
                target = folder / str(index)
                target.mkdir()
                paths = [target / "PreCalculo.pdf", target / "Declaracao.pdf"]
                for path in paths:
                    path.write_bytes(b"%PDF-1.4\nteste")
                results.append(ResultadoTransportePortal(item.planta, item.transporte, "DOCUMENTOS_BAIXADOS", paths))
                progress(index + 1, len(items))
            return results

    consulta = WhirlpoolPortalDryRunService(settings=service.settings, portal=Portal())
    start = portal_jobs.executar_portal_job
    monkeypatch.setattr(routes, "executar_portal_job", lambda run, user, **kw: start(run, user, service=consulta, **kw))
    smtp = Mock()
    smtp.send_message.return_value = {}
    monkeypatch.setattr("modules.whirlpool.smtp.smtplib.SMTP", lambda *_args, **_kwargs: smtp)

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-test-only")
    app.include_router(routes.router)

    @app.post("/test/{sid}/{usuario}")
    def test_session(request: Request, sid: str, usuario: str):
        request.session.update(ssw_session_id=sid, usuario=usuario, whirlpool_csrf="csrf")

    return app, service, smtp


def preparar(client, content=None):
    result = client.post("/whirlpool/emails/simular", data={"csrf_token": "csrf"},
                         files={"arquivo": ("whirlpool.xlsx", content or workbook_bytes())}, follow_redirects=False)
    run = result.headers["location"].split("=")[-1]
    preview_request = client.post(f"/whirlpool/emails/{run}/previa", data={"csrf_token": "csrf"},
                                  follow_redirects=False)
    assert preview_request.status_code == 303
    preview = preview_request.headers["location"].rsplit("/", 1)[-1]
    return run, preview


def confirmar(client, run, preview, **override):
    data = {"csrf_token": "csrf", "preview_id": preview, "confirmacao": "CONFIRMAR ENVIO"}
    data.update(override)
    return client.post(f"/whirlpool/emails/{run}/enviar", data=data, follow_redirects=False)


def test_fluxo_manual_autorizado_confirma_previa_e_conserva_duplicidade(production):
    app, svc, smtp = production
    client, outsider = TestClient(app), TestClient(app)
    client.post("/test/owner/OPERADOR")
    outsider.post("/test/other/OPERADOR")
    run, preview = preparar(client)
    path = f"/whirlpool/emails/{run}/previa/{preview}/anexos/0/0"
    assert outsider.get(path).status_code == 404
    assert client.get(path).content == b"%PDF-1.4\nteste"
    page = client.get(f"/whirlpool/emails?execucao={run}")
    assert page.status_code == 200
    assert all(text in page.text for text in ("destino@example.com", "Assunto de teste T-100", "Corpo de teste PLANTA"))
    assert confirmar(client, run, preview, csrf_token="inválido").status_code == 403
    assert confirmar(client, run, "desatualizado").status_code == 409
    assert confirmar(outsider, run, preview).status_code == 404
    assert confirmar(client, run, preview, confirmacao="").status_code == 400
    smtp.send_message.assert_not_called()
    assert confirmar(client, run, preview).status_code == 303
    smtp.send_message.assert_called_once()
    message = smtp.send_message.call_args.args[0]
    assert smtp.send_message.call_args.kwargs["to_addrs"] == ["destino@example.com"]
    assert [part.get_filename() for part in message.iter_attachments()] == ["PreCalculo.pdf", "Declaracao.pdf"]
    assert confirmar(client, run, preview).status_code == 409
    assert client.get(f"/whirlpool/emails/{run}/relatorio-envio").status_code == 200
    assert outsider.get(f"/whirlpool/emails/{run}/relatorio-envio").status_code == 404
    persisted = WhirlpoolRepository(svc.settings.data_dir).obter_execucao(run)
    book = load_workbook(persisted["envio_result_path"])
    try:
        assert book["BASE"]["L2"].value == "OK"
    finally:
        book.close()
    run2, preview2 = preparar(client)
    assert confirmar(client, run2, preview2).status_code == 303
    assert svc.repository.obter_execucao(run2)["envio"]["resultados"][0]["estado"] == "BLOQUEADO"
    smtp.send_message.assert_called_once()


@pytest.mark.parametrize(("response", "expected"), [
    (TimeoutError("segredo"), "VERIFICAR_ENVIO"),
    ({"destino@example.com": (550, b"segredo")}, "VERIFICAR_ENVIO"),
    (smtplib.SMTPDataError(550, b"segredo"), "ERRO"),
])
def test_smtp_reporta_falha_ou_incerteza_sem_reenvio(production, response, expected):
    app, svc, smtp = production
    client = TestClient(app)
    client.post("/test/owner/OPERADOR")
    run, preview = preparar(client)
    if isinstance(response, Exception):
        smtp.send_message.side_effect = response
    else:
        smtp.send_message.return_value = response
    assert confirmar(client, run, preview).status_code == 303
    persisted = svc.repository.obter_execucao(run)
    assert persisted["envio"]["resultados"][0]["estado"] == expected
    assert "segredo" not in str(persisted["envio"])
    assert confirmar(client, run, preview).status_code == 409
    smtp.send_message.assert_called_once()
    if expected == "VERIFICAR_ENVIO":
        restarted = WhirlpoolRepository(svc.settings.data_dir)
        assert not restarted.reservar_chaves(tuple(persisted["previa"]["mensagens"][0]["chaves"]), "outro")


def test_anexo_alterado_nao_e_enviado(production):
    app, svc, smtp = production
    client = TestClient(app)
    client.post("/test/owner/OPERADOR")
    run, preview = preparar(client)
    record = svc.repository.obter_execucao(run)
    document = record["previa"]["mensagens"][0]["anexos"][0]
    svc.anexo_da_previa(run, preview, document).write_bytes(b"%PDF-1.4\noutro")
    assert confirmar(client, run, preview).status_code == 303
    assert not svc.repository.obter_execucao(run)["envio_real"]
    smtp.send_message.assert_not_called()


def test_falha_individual_preserva_envio_confirmado(production):
    app, svc, smtp = production
    client = TestClient(app)
    client.post("/test/owner/OPERADOR")
    book = load_workbook(BytesIO(workbook_bytes()))
    row = [cell.value for cell in book["BASE"][2]]
    row[1] = "T-200"
    book["BASE"].append(row)
    content = BytesIO()
    book.save(content)
    book.close()
    run, preview = preparar(client, content.getvalue())
    smtp.send_message.side_effect = [TimeoutError("resultado desconhecido"), {}]
    assert confirmar(client, run, preview).status_code == 303
    record = svc.repository.obter_execucao(run)
    assert record["envio"]["status"] == "COM_PENDENCIAS"
    assert [item["estado"] for item in record["envio"]["resultados"]] == ["VERIFICAR_ENVIO", "ENVIADO"]
    assert smtp.send_message.call_count == 2
    report = load_workbook(record["envio_result_path"])
    try:
        assert report["BASE"]["L2"].value is None
        assert report["BASE"]["L3"].value == "OK"
    finally:
        report.close()


def test_usuario_sem_permissao_nao_abre_modulo(production):
    app, _, smtp = production
    client = TestClient(app)
    client.post("/test/owner/SEM_ACESSO")
    assert client.get("/whirlpool/emails").status_code == 403
    smtp.send_message.assert_not_called()
