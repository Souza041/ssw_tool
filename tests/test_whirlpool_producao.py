import smtplib
import hashlib
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.middleware.sessions import SessionMiddleware

from modules.whirlpool import portal_jobs, routes
from modules.whirlpool.config import WhirlpoolSettings
from modules.whirlpool.excel import _normalizar, simular_planilha
from modules.whirlpool.portal import ResultadoTransportePortal
from modules.whirlpool.portal_service import WhirlpoolPortalDryRunService
from modules.whirlpool.repository import WhirlpoolRepository
from modules.whirlpool.service import WhirlpoolService, _chave_transporte
from modules.whirlpool.smtp import ASSUNTO_COMERCIAL, CORPO_COMERCIAL, WhirlpoolSMTP
from dotenv import dotenv_values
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
        "WHIRLPOOL_MAIL_SUBJECT": ASSUNTO_COMERCIAL, "WHIRLPOOL_MAIL_BODY": CORPO_COMERCIAL,
        "WHIRLPOOL_MAIL_CC": "copia@example.com; destino@example.com",
        "WHIRLPOOL_MAIL_FROM_NAME": "Equipe Whirlpool", "WHIRLPOOL_MAIL_SIGNATURE_FILE": "",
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
    app.state.consulta = consulta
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


def test_fluxo_manual_autorizado_confirma_previa_e_conserva_duplicidade(production, monkeypatch):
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
    subject = "Coleta: C-1 TR T-100 OI OI-1 NF NF-1 Chave CH-1 Prazo Máximo 01/11/2026 -"
    assert all(text in page.text for text in ("destino@example.com", "copia@example.com", subject, "<b>ATUALIZAR SEMPRE O SSW OPÇÃO 003</b>"))
    assert confirmar(client, run, preview, csrf_token="inválido").status_code == 403
    assert confirmar(client, run, "desatualizado").status_code == 409
    assert confirmar(outsider, run, preview).status_code == 404
    assert confirmar(client, run, preview, confirmacao="").status_code == 400
    smtp.send_message.assert_not_called()
    monkeypatch.setenv("WHIRLPOOL_MAIL_CC", "outro@example.com")
    monkeypatch.setenv("WHIRLPOOL_MAIL_FROM_NAME", "Nome posterior")
    monkeypatch.setenv("WHIRLPOOL_MAIL_BODY", "<p>Texto alterado após a aprovação.</p>")
    assert confirmar(client, run, preview).status_code == 303
    smtp.send_message.assert_called_once()
    message = smtp.send_message.call_args.args[0]
    assert smtp.send_message.call_args.kwargs["to_addrs"] == ["destino@example.com", "copia@example.com"]
    assert str(message["Subject"]) == subject
    assert message["From"].addresses[0].display_name == "Equipe Whirlpool"
    assert str(message["Cc"]) == "copia@example.com, destino@example.com"
    assert message.get_content_type() == "multipart/mixed"
    assert message.get_body(("html",)).get_content().strip() == CORPO_COMERCIAL
    assert "ATUALIZAR SEMPRE O SSW OPÇÃO 003" in message.get_body(("plain",)).get_content()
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
    assert confirmar(client, run2, preview2).status_code == 409
    assert svc.repository.obter_execucao(run2)["previa"]["impedimentos"][0]["estado"] == "BLOQUEADO"
    smtp.send_message.assert_called_once()


@pytest.mark.parametrize(("response", "expected"), [
    (TimeoutError("segredo"), "VERIFICAR_ENVIO"),
    ({"copia@example.com": (550, b"segredo")}, "VERIFICAR_ENVIO"),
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


def test_modelo_legado_e_configuracao_multilinha(tmp_path, monkeypatch):
    assert hashlib.sha256((CORPO_COMERCIAL + "\n").encode()).hexdigest() == (
        "afc37204c0d90d72739f3efd7c234720bd7c51df506003ac5f609ff6780d5bc5"
    )
    example = Path(__file__).resolve().parents[1] / ".env.example"
    environment = dotenv_values(example, encoding="utf-8")
    assert environment["WHIRLPOOL_MAIL_SUBJECT"] == ASSUNTO_COMERCIAL
    assert environment["WHIRLPOOL_MAIL_BODY"] == CORPO_COMERCIAL
    for key in ("WHIRLPOOL_MAIL_SUBJECT", "WHIRLPOOL_MAIL_BODY"):
        monkeypatch.setenv(key, environment[key])
    monkeypatch.setenv("SMTP_FROM", "smtp@example.com")
    monkeypatch.setenv("WHIRLPOOL_MAIL_CC", "")
    signature = tmp_path / "assinatura.html"
    signature.write_text('<p>Assinatura <strong>Equipe</strong></p><script>alert(1)</script><a href="javascript:bad()">Link</a>',
                         encoding="utf-8")
    signature.chmod(0o600)
    monkeypatch.setenv("WHIRLPOOL_MAIL_SIGNATURE_FILE", str(signature))
    draft = WhirlpoolSMTP(WhirlpoolSettings(data_dir=tmp_path)).modelo(
        dict(coletas="0001", transporte="02", oi="03", nf="04", chave="05", prazo="06/12/2026", planta="ABC")
    )
    assert draft["assunto"] == "Coleta: 0001 TR 02 OI 03 NF 04 Chave 05 Prazo Máximo 06/12/2026 -"
    assert draft["corpo_html"].startswith(CORPO_COMERCIAL)
    assert "<strong>Equipe</strong>" in draft["corpo_html"]
    assert "script" not in draft["corpo_html"]
    assert "alert(1)" not in draft["corpo_texto"]


@pytest.mark.parametrize(("raw", "expected"), [
    (None, ""), (float("nan"), ""), (0, "0"), (123.0, "123"),
    ("000123.0", "000123"), (" ABC.0 ", "ABC.0"), ("  01/12/2026  ", "01/12/2026"),
])
def test_normalizacao_comercial(raw, expected):
    assert _normalizar(raw) == expected


@pytest.mark.parametrize(("email", "other", "message"), [
    ("destino@example.com; inválido", None, "Destinatário inválido"),
    ("destino@example.com", "outro@example.com", "SIGLA duplicada"),
])
def test_destinatario_invalido_ou_sigla_conflitante_fica_em_pendencia(tmp_path, email, other, message):
    book = load_workbook(BytesIO(workbook_bytes()))
    book["email"]["B2"] = email
    if other:
        book["email"].append(["abc", other])
    source = tmp_path / "entrada.xlsx"
    book.save(source)
    book.close()
    operation = simular_planilha(source, tmp_path / "saida.xlsx")["operacoes"][0]
    assert operation["estado"] == "ERRO"
    assert message in operation["mensagem"]
    assert not operation["destinatarios"]


def test_portal_so_consulta_elegiveis_e_consolida_apenas_equivalentes(production):
    app, svc, smtp = production
    client = TestClient(app)
    client.post("/test/owner/OPERADOR")
    app.state.consulta.portal_settings = replace(app.state.consulta.portal_settings, max_transports=1)
    book = load_workbook(BytesIO(workbook_bytes()))
    sheet = book["BASE"]
    sheet["A2"] = "000123.0"
    sheet["D2"] = "0" * 43 + "1"
    sheet["F2"] = datetime(2026, 12, 6)
    sheet["F2"].number_format = "dd/mm/yyyy"
    sheet["G2"] = 7
    sheet["G2"].number_format = "0000"
    row = [cell.value for cell in sheet[2]]
    sheet.append(row)
    sheet["F3"].number_format = "dd/mm/yyyy"
    sheet["G3"].number_format = "0000"
    for transport, plant, sent, nf in [
        ("T-200", None, "", "NF-1"),
        ("T-300", "PLANTA", "OK", "NF-1"),
        ("T-400", "PLANTA", "", "NF-1"),
        ("T-400", "PLANTA", "", "NF-2"),
        ("T-500", "PLANTA", "", "NF-1"),
    ]:
        new = list(row)
        new[1], new[4], new[11], new[6] = transport, plant, sent, nf
        sheet.append(new)
    content = BytesIO()
    book.save(content)
    book.close()
    svc.repository.reservar_envio(_chave_transporte(("planta", "t-500")), "anterior")
    run, preview = preparar(client, content.getvalue())
    record = svc.repository.obter_execucao(run)
    assert record["portal_homologacoes"][0]["total_transportes"] == 1
    draft, = record["previa"]["mensagens"]
    assert draft["linhas"] == [2, 3]
    assert f"OI 000123 NF 0007 Chave {'0' * 43}1 Prazo Máximo 06/12/2026" in draft["assunto"]
    assert [row["estado"] for row in record["previa"]["impedimentos"]] == ["ERRO", "IGNORADO", "ERRO", "BLOQUEADO"]
    assert confirmar(client, run, preview).status_code == 303
    smtp.send_message.assert_called_once()
    final = svc.repository.obter_execucao(run)
    out = load_workbook(final["envio_result_path"])
    try:
        assert [out["BASE"][f"L{row}"].value for row in (2, 3, 4, 5, 6, 7, 8)] == (
            ["OK", "OK", None, "OK", None, None, None]
        )
    finally:
        out.close()
