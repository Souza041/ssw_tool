import hashlib
import io
import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
import pandas as pd
import pytest
import requests
from starlette.middleware.sessions import SessionMiddleware

from modules.documentos_lg import op435, service as lg_service
from modules.local_agent import routes as agent_routes, ssw_tasks
from modules.local_agent.config import (
    GCE_MAX_REPORT_BYTES, GCE_QUERY_TASK, INDIVIDUAL_AGENT_VERSION, MANUAL_SSW_ROUTES, MANUAL_SSW_TASKS,
    load_server_settings,
)
from modules.local_agent.delegation import individual_permission_ceiling, initial_individual_grants
from modules.local_agent.executor import AgentClient, HandlerRegistry, LocalAgentExecutor, register_builtin_handlers
from modules.local_agent.repository import LocalAgentRepository, utc_now
from modules.local_agent.vps_guard import direct_ssw_post_blocked
from modules.metricas import routes as metrics_routes
from operations.debitos import batch as debits
from operations.incidentes import workflow as incidents
from operations.op535 import workflow as tax
from ssw import browser_transport
from ssw.client import SSWClient
from web import documentos_lg, jobs, routes, session_store


class AgentHTTP:
    def __init__(self, http):
        self.http = http

    def post(self, url, *, timeout, **options):
        return self.http.post(url, **options)

    def put(self, url, *, data, timeout, allow_redirects, **options):
        return self.http.put(url, content=data, follow_redirects=allow_redirects, **options)

    def get(self, url, *, timeout, allow_redirects, **options):
        return self.http.get(url, follow_redirects=allow_redirects, **options)


@pytest.fixture
def nexus(tmp_path, monkeypatch, request):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "agent-profile"))
    agent_version = getattr(request, "param", INDIVIDUAL_AGENT_VERSION)
    db = tmp_path / "queue.sqlite"
    repo = LocalAgentRepository(db, max_payload_bytes=4 * 1024 * 1024)
    tasks = ",".join(sorted(MANUAL_SSW_TASKS | {"system.ping", GCE_QUERY_TASK}))
    environments = {
        "NEXUS_LOCAL_AGENT_DB": str(db),
        "NEXUS_LOCAL_AGENT_ENABLED": "true",
        "NEXUS_LOCAL_AGENT_PAIRING_ENABLED": "true",
        "NEXUS_LOCAL_AGENT_TOKENS_JSON": json.dumps({"windows-central": "c" * 48}),
        "NEXUS_LOCAL_AGENT_AGENT_TASKS_JSON": json.dumps({"windows-central": ["system.ping"]}),
        "NEXUS_LOCAL_AGENT_ALLOWED_TASKS": tasks,
        "NEXUS_LOCAL_AGENT_PAIRED_TASKS": tasks,
        "NEXUS_LOCAL_AGENT_MAX_PAYLOAD_BYTES": str(4 * 1024 * 1024),
        "NEXUS_SSW_DELEGATION_ENABLED": "true",
        "NEXUS_SSW_DELEGATED_TASKS": ",".join(sorted(MANUAL_SSW_TASKS | {GCE_QUERY_TASK})),
        "NEXUS_SSW_REMOTE_AUTH_BINDINGS_JSON": "{}",
        "NEXUS_SSW_DEBITOS_ENABLED": "true",
    }
    for key, value in environments.items():
        monkeypatch.setenv(key, value)
    ceiling = individual_permission_ceiling(load_server_settings())
    assert initial_individual_grants(load_server_settings()) == {"system.ping"}
    agents = []
    for user in ("alice", "bob"):
        pair = repo.create_pairing(
            identity_key=f"rod/{user}", tasks=frozenset({"system.ping"}), created_by="test", ttl_seconds=120,
        )
        agents.append(repo.redeem_pairing(code=pair, machine_name=user))
    for task in MANUAL_SSW_TASKS:
        repo.change_permission(
            agent_id=agents[0]["agent_id"], identity_key="rod/alice", actor="test", task=task, grant=True, ceiling=ceiling,
        )

    binding = "a" * 48
    released = []
    transport = SimpleNamespace(
        valid=True, observed_unit="CWB",
        acquire_operation=lambda task: SimpleNamespace(release=lambda: released.append(task)),
        close=lambda: pytest.fail("sessão fechada"),
        shutdown=lambda: pytest.fail("Chromium encerrado"),
    )
    monkeypatch.setattr(browser_transport, "_registry", {browser_transport.BrowserIdentity.checked("ROD", "alice", binding): transport})
    state = {"session_binding": binding, "state": "authenticated", "observed_unit": "CWB"}
    monkeypatch.setattr(browser_transport, "browser_session_snapshot", lambda: [state])
    monkeypatch.setattr(SSWClient, "login", lambda *_: pytest.fail("novo login"))
    monkeypatch.setattr(SSWClient, "open_menu", lambda *_: pytest.fail("nova abertura de menu"))
    sessions = {}
    for user, agent in zip(("alice", "bob"), agents, strict=True):
        client = session_store.RemoteAuthenticatedClient("ROD", user, "CWB", binding if user == "alice" else "b" * 48, agent["agent_id"])
        sessions[user] = session_store.criar_sessao(client)

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="tests-only")
    for router in (routes.router, agent_routes.router, documentos_lg.router, metrics_routes.router):
        app.include_router(router)

    @app.middleware("http")
    async def guard(request, call_next):
        if direct_ssw_post_blocked(request.method, request.url.path):
            return PlainTextResponse("bloqueada", status_code=503)
        return await call_next(request)

    @app.get("/synthetic-login/{user}")
    def login(request: Request, user: str):
        request.session.clear()
        request.session.update(ssw_session_id=sessions[user], debitos_csrf="test", metricas_csrf="test", documentos_lg_csrf="test")

    monkeypatch.setattr(jobs, "JOBS", {})
    monkeypatch.setattr(routes, "JOBS", jobs.JOBS)
    monkeypatch.setattr(documentos_lg, "JOBS", jobs.JOBS)
    monkeypatch.setattr(documentos_lg, "RUNS", {})
    monkeypatch.setattr(jobs.automation_metrics, "started", lambda *_: None)
    registry = HandlerRegistry()
    register_builtin_handlers(registry)
    ssw_tasks.register_ssw_handlers(registry, supported_tasks=MANUAL_SSW_TASKS)
    with TestClient(app) as http:
        def agent_client(agent):
            return AgentClient(SimpleNamespace(
                server_url="http://testserver", agent_id=agent["agent_id"], token=agent["token"], request_timeout_seconds=2,
            ), session=AgentHTTP(http), agent_version=agent_version)

        alice, bob = [agent_client(agent) for agent in agents]
        executor = LocalAgentExecutor(alice, registry)
        assert not executor.run_once()
        assert not executor.run_once()
        http.get("/synthetic-login/alice")

        pending = []

        def run_job(job, operation, *args, **kwargs):
            pending.append((job, operation, args, kwargs))

        def finish_job():
            job, operation, args, kwargs = pending.pop()
            offer = bob._post("/api/local-agent/v1/claim", {
                "capabilities": ["system.ping", *MANUAL_SSW_TASKS], "agent_version": agent_version,
            })
            assert offer["job"] is None
            assert executor.run_once()
            operation(job, *args, **kwargs)
            job.status = "done"

        for module in (jobs, documentos_lg, metrics_routes):
            monkeypatch.setattr(module, "executar_job", run_job)
        yield SimpleNamespace(repo=repo, http=http, alice=alice, bob=bob, executor=executor,
                              registry=registry, transport=transport, binding=binding, released=released,
                              state=state, ceiling=ceiling, finish_job=finish_job)
    for job in jobs.JOBS.values():
        if job.private_results:
            job.private_results.cleanup()
    for session in sessions.values():
        session_store.CLIENTS.pop(session, None)
        session_store.SESSOES_CRIADAS_EM.pop(session, None)


REPORT_INPUT = {"data_inicial": "211126", "data_final": "271126"}
FORM_DATA = {
    "/debitos": {"modo": "completo", "csrf_token": "test"},
    "/op103": {**REPORT_INPUT, "tipo_consulta": "destinataria"},
    "/op150": {**REPORT_INPUT, "unidade": "MTZ"},
    "/op455": {"periodos": "211126;271126", "timeout": 321},
    "/op488": {"cod_evento": "5501", "evento": "TESTE", "mes_comp": "1126", "timeout": 321},
    "/op535": {"timeout": 321},
    "/op101-comprovantes": {"data_ini": "211126", "data_fin": "271126"},
    "/incidentes-op930": {**REPORT_INPUT, "timeout": 321},
    "/documentos-lg/executar": {
        "modo": "op435", "unidade": "CWB", "data_final": "2026-11-27", "csrf_token": "test",
    },
    "/api/metricas/refresh": {},
}


@pytest.mark.parametrize(("path", "complete_lg"), [
    *((path, False) for path in FORM_DATA), ("/documentos-lg/executar", True), ("/incidentes-op930", True),
])
def test_manual_route_through_real_lease_and_binary_upload(nexus, monkeypatch, path, complete_lg):
    task = MANUAL_SSW_ROUTES[path]
    events = []
    workbook_bytes = None
    if path in {"/debitos", "/op101-comprovantes"}:
        workbook_input = io.BytesIO()
        pd.DataFrame({"NF": [123]}).to_excel(workbook_input, index=False)
        workbook_bytes = workbook_input.getvalue()

    def report(self, *, output_dir, **kwargs):
        assert self.client.session is nexus.transport
        events.append(kwargs)
        dest = output_dir / "report.sswweb"
        if path == "/op455":
            with dest.open("wb") as stream:
                stream.truncate(46_689_234)
        else:
            dest.write_bytes(b"synthetic report")
        return dest

    for dotted in (
        "op103.report.OP103Report.gerar_e_baixar_devolucao", "op150.report.OP150Report.gerar_e_baixar",
        "op455.report.OP455Report.gerar_e_baixar_por_datas", "op455.report.OP455Report.gerar_e_baixar",
        "op488.report.OP488Report.gerar_e_baixar", "op535.report.OP535Report.gerar_e_baixar",
    ):
        monkeypatch.setattr("operations." + dotted, report)

    def workbook(*, input_file, output_file, job, **kwargs):
        assert input_file.read_bytes() == workbook_bytes
        assert kwargs.get("client", getattr(kwargs.get("op101"), "client", None)).session is nexus.transport
        jobs.set_progress(job, 1, 2)
        events.append(kwargs)
        output_file.write_bytes(b"processed workbook")
        return output_file

    monkeypatch.setattr(debits, "processar_planilha_debitos", workbook)
    monkeypatch.setattr("operations.op101.batch_comprovantes.processar_planilha_comprovantes", workbook)

    def collect_incidents(client, *, output_dir, publicar, **kwargs):
        assert client.session is nexus.transport
        events.append(kwargs)
        if complete_lg:
            kwargs["job"].op930_partial = True
        audit, volume = output_dir / "auditoria.xlsx", output_dir / "volume.xlsx"
        audit.write_bytes(b"audit")
        volume.write_bytes(b"volume")
        publicar(audit, volume)
        return audit

    def publish_incidents(**kwargs):
        assert kwargs["arquivo_auditoria"].read_bytes() == b"audit"
        assert kwargs["arquivo_volume"].read_bytes() == b"volume"
        events.append("publish")

    monkeypatch.setattr(incidents, "executar_incidentes_op930", collect_incidents)
    monkeypatch.setattr(incidents, "publicar_incidentes", publish_incidents)
    monkeypatch.setenv("LOCALAPPDATA", str(nexus.repo.database_path.parent))

    def collect_lg(job, client, config, root, *, import_report):
        assert client.session is nexus.transport and config["data_final"] == date(2026, 11, 27)
        reports = ["OP435", "OP455", "OP930"] if complete_lg else ["OP435"]
        assert config["modo"] == ("completo" if complete_lg else "op435")
        for kind in reports:
            dest = root / f"{kind.lower()}.csv"
            dest.write_bytes(kind.encode())
            job.result_files.append({"name": dest.name, "periodo": kind})
            import_report(job, kind, dest, date(2026, 11, 21), date(2026, 11, 27))
        events.append("collect LG")

    def import_lg(_job, kind, path, start, end):
        assert path.suffix == ".csv" and path.read_bytes() == kind.encode()
        events.append(f"import {kind}")

    monkeypatch.setattr(lg_service, "executar", collect_lg)
    monkeypatch.setattr(lg_service, "importar_com_log", import_lg)

    def process_tax(source, root, _job):
        assert source.read_bytes() == b"synthetic report"
        dest = root / "tributario.xlsx"
        dest.write_bytes(b"tax result")
        events.append("tax")
        return dest

    def save_metrics(_service, **kwargs):
        assert kwargs["arquivo_coletado"].suffix == ".sswweb"
        assert kwargs["arquivo_coletado"].read_bytes() == b"synthetic report"
        events.append("snapshot")
        return {"success": True}

    monkeypatch.setattr(tax, "processar_relatorio_op535", process_tax)
    monkeypatch.setattr(metrics_routes.MetricasService, "atualizar_op455", save_metrics)
    files = (
        {"arquivo_excel": ("teste.xlsx", workbook_bytes)} if workbook_bytes is not None else None
    )
    http = nexus.http
    data = FORM_DATA[path].copy()
    if path == "/documentos-lg/executar" and complete_lg:
        data.update(modo="completo", inicio455="2026-11-21", fim455="2026-11-27",
                    inicio930="2026-11-21", fim930="2026-11-27")
    response = http.post(path, data=data, files=files, headers={"X-CSRF-Token": "test"}, follow_redirects=False)
    assert response.status_code == (202 if path == "/api/metricas/refresh" else 303), response.text
    nexus.finish_job()
    assert events
    if path in {"/op103", "/op150", "/op455", "/op488"}:
        expected = FORM_DATA[path]
        for key in ("data_inicial", "data_final", "tipo_consulta", "cod_evento", "unidade"):
            if key in expected:
                assert events[0][key] == expected[key]
        if "timeout" in expected:
            assert events[0]["timeout_seconds"] == expected["timeout"]
    partial_incidents = path == "/incidentes-op930" and complete_lg
    if path in {"/op535", "/incidentes-op930", "/documentos-lg/executar", "/api/metricas/refresh"} and not partial_incidents:
        assert events[-1] == {
            "/op535": "tax", "/incidentes-op930": "publish",
            "/documentos-lg/executar": "import OP930" if complete_lg else "import OP435",
            "/api/metricas/refresh": "snapshot",
        }[path]
    job = next(iter(jobs.JOBS.values()))
    if partial_incidents:
        assert "publish" not in events
        assert len(job.result_files) == 2
        assert "Relatório parcial" in job.error
    remote = nexus.repo.get_job(nexus.repo.list_jobs()[0]["id"])
    assert remote["status"] == "SUCCEEDED" and remote["attempts"] == 1
    assert remote["task"] == task and remote["target_agent_id"] == nexus.alice.settings.agent_id
    assert remote["result"]["artifact"]["bytes"] > 0 and remote["payload"] == {}
    assert nexus.released == [task] and nexus.transport.valid
    if job.result_files:
        download = job.result_files[0]["url"]
        downloaded = http.get(download).content
        assert downloaded
        if path == "/op455":
            assert len(downloaded) == 46_689_234
        http.get("/synthetic-login/bob")
        assert http.get(download).status_code == 404
        assert http.get(f"/jobs/{job.id}/stream").status_code == 404
    else:
        assert path == "/api/metricas/refresh"


@pytest.mark.parametrize("nexus", ["0.2.10"], indirect=True)
def test_backend_accepts_op930_result_with_0210_contract(nexus, monkeypatch):
    """A 0.2.10 não enviava o indicador op930_partial."""
    assert nexus.alice.agent_version == "0.2.10"
    scope = []

    def legacy_collect(task, _client, _params, root, job):
        assert task == MANUAL_SSW_ROUTES["/incidentes-op930"]
        for name, body in (("auditoria.xlsx", b"legacy-audit"), ("volume.xlsx", b"legacy-volume")):
            dest = root / name
            dest.write_bytes(body)
            job.result_files.append({"path": dest, "periodo": "OP930"})
        return {}

    def publish(**kwargs):
        scope.append((kwargs["arquivo_auditoria"].read_bytes(), kwargs["arquivo_volume"].read_bytes()))

    monkeypatch.setattr(ssw_tasks, "_collect_manual_ssw", legacy_collect)
    monkeypatch.setattr(incidents, "publicar_incidentes", publish)
    response = nexus.http.post("/incidentes-op930", data={**REPORT_INPUT, "timeout": 321}, follow_redirects=False)
    assert response.status_code == 303
    nexus.finish_job()
    assert scope == [(b"legacy-audit", b"legacy-volume")]
    remote = nexus.repo.get_job(nexus.repo.list_jobs()[0]["id"])
    assert remote["status"] == "SUCCEEDED"
    assert remote["attempts"] == 1 and "op930_partial" not in remote["result"]
    assert nexus.transport.valid


def test_manual_route_offline_expired_revoked_no_capability_and_gate(nexus, monkeypatch):
    http = nexus.http
    task = MANUAL_SSW_ROUTES["/op103"]
    assert http.post("/api/metricas/refresh").status_code == 403
    monkeypatch.setenv("NEXUS_SSW_DEBITOS_ENABLED", "false")
    assert http.post("/debitos").status_code == 503
    client = nexus.alice
    nexus.state["state"] = "reauthentication_required"
    client.claim(["system.ping", *MANUAL_SSW_TASKS])
    assert "expirada" in http.post("/op103", data=REPORT_INPUT).json()["detail"]
    nexus.state["state"] = "authenticated"
    client.claim(["system.ping"])
    assert "versão" in http.post("/op103", data=REPORT_INPUT).json()["detail"]
    client.claim(["system.ping", *MANUAL_SSW_TASKS])
    nexus.repo.change_permission(
        agent_id=client.settings.agent_id, identity_key="rod/alice", actor="test",
        task=task, grant=False, ceiling=nexus.ceiling,
    )
    assert "allowlist" in http.post("/op103", data=REPORT_INPUT).json()["detail"]
    with nexus.repo._transaction(immediate=True) as db:
        db.execute("UPDATE local_agent_agents SET last_seen_at=?", ((utc_now() - timedelta(hours=1)).isoformat(),))
        db.commit()
    assert "offline" in http.post("/op103", data=REPORT_INPUT).json()["detail"]
    assert nexus.repo.list_jobs() == []


def test_manual_binary_large_cross_access_digest_and_missing(nexus):
    task = MANUAL_SSW_ROUTES["/op455"]
    alice = nexus.alice.settings.agent_id
    repo, http = nexus.repo, nexus.http
    job_id = repo.enqueue(task=task, payload={}, target_agent_id=alice, max_attempts=1)
    job = repo.claim(agent_id=alice, capabilities={task}, lease_seconds=120)
    data = bytes(46_689_234)
    digest = hashlib.sha256(data).hexdigest()
    headers = {"X-Nexus-Lease": job["lease_token"], "X-Nexus-SHA256": digest}
    url = f"/api/local-agent/v1/gce-reports/{job_id}"
    assert http.put(f"{url}/resultado", headers={**nexus.alice.headers, **headers}, content=b"").status_code == 422
    assert http.put(f"{url}/resultado", headers={**nexus.alice.headers, **headers}, content=b"bad").status_code == 422
    bob_digest = {"X-Nexus-SHA256": hashlib.sha256(b"bad").hexdigest()}
    assert http.put(f"{url}/resultado", headers={**nexus.bob.headers, **headers, **bob_digest}, content=b"bad").status_code == 409
    assert http.put(f"{url}/op455", headers={**nexus.alice.headers, **headers, **bob_digest}, content=b"bad").status_code == 409
    assert http.put(f"{url}/resultado", headers={**nexus.alice.headers, **headers, "Content-Length": str(GCE_MAX_REPORT_BYTES + 1)}).status_code == 413
    nexus.alice.upload_gce_report(job_id, job["lease_token"], "resultado", data)
    assert repo.complete(job_id=job_id, agent_id=alice, lease_token=job["lease_token"], succeeded=True) == "SUCCEEDED"
    with pytest.raises(LookupError):
        repo.take_gce_reports(job_id=job_id, agent_id=alice)
    with pytest.raises(LookupError):
        repo.take_gce_reports(job_id=job_id, agent_id=nexus.bob.settings.agent_id, task=task)
    assert repo.take_gce_reports(job_id=job_id, agent_id=alice, task=task)["resultado"] == (digest, data)

    missing = repo.enqueue(task=task, payload={}, target_agent_id=alice, max_attempts=1)
    leased = repo.claim(agent_id=alice, capabilities={task}, lease_seconds=120)
    assert repo.complete(job_id=missing, agent_id=alice, lease_token=leased["lease_token"], succeeded=True) == "FAILED"


def test_connection_failure_does_not_repeat_the_operation(nexus, monkeypatch):
    task = MANUAL_SSW_ROUTES["/op103"]
    calls = []

    def report(self, *, output_dir, **kwargs):
        assert self.client.session is nexus.transport
        calls.append(kwargs)
        dest = output_dir / "relatorio.sswweb"
        dest.write_bytes(b"report")
        return dest

    def offline(*args, **kwargs):
        raise requests.ConnectionError("synthetic network failure")

    monkeypatch.setattr("operations.op103.report.OP103Report.gerar_e_baixar_devolucao", report)
    monkeypatch.setattr(nexus.alice.session, "put", offline)
    assert nexus.http.post("/op103", data=REPORT_INPUT, follow_redirects=False).status_code == 303
    with pytest.raises(RuntimeError, match="falhou"):
        nexus.finish_job()
    assert nexus.released == [task]
    assert not nexus.executor.run_once()
    assert len(calls) == 1
    job = nexus.repo.list_jobs()[0]
    assert job["status"] == "FAILED" and job["attempts"] == 1
    with pytest.raises(LookupError):
        nexus.repo.take_gce_reports(job_id=job["id"], agent_id=nexus.alice.settings.agent_id, task=task)


def test_incomplete_archive_with_valid_digest_is_never_exposed(nexus):
    from zipfile import BadZipFile

    task = MANUAL_SSW_ROUTES["/op103"]
    repo, agent = nexus.repo, nexus.alice
    agent_id = agent.settings.agent_id
    job_id = repo.enqueue(task=task, payload={}, target_agent_id=agent_id, max_attempts=1)
    job = repo.claim(agent_id=agent_id, capabilities={task}, lease_seconds=120)
    agent.upload_gce_report(job_id, job["lease_token"], "resultado", b"PK\x03\x04")
    agent.complete(job_id, job["lease_token"], succeeded=True, result={
        "files": [{"name": "op103.sswweb", "periodo": "período"}],
    })
    presentation = jobs.Job("private")
    with pytest.raises(BadZipFile):
        jobs.await_manual_ssw(presentation, task, job_id, agent_id)
    assert presentation.result_files == [] and presentation.private_results is None


def test_op435_uses_buffered_chromium_response_without_closing_it(tmp_path, monkeypatch):
    response = requests.Response()
    response.status_code = 200
    response._content = b"synthetic op435"
    session = object.__new__(browser_transport.BrowserSessionTransport)
    session.headers = {}
    monkeypatch.setattr(session, "get", lambda *a, **k: response)
    monkeypatch.setattr(response, "close", lambda: pytest.fail("resposta Chromium fechada como stream"))
    monkeypatch.setattr(op435.Extrator, "post", lambda *_: "")
    monkeypatch.setattr(op435, "comando", lambda _: "ssw0103?sequencia=435")
    monkeypatch.setattr(op435, "Inputs", lambda _: SimpleNamespace(values={**op435.FILTROS, "t_data_ref_fim": ""}))
    monkeypatch.setattr(op435, "download_params", lambda _: {})
    monkeypatch.setattr(op435, "validar_arquivo", lambda _: None)
    output = op435.Extrator(session=session).extrair("CWB", date(2026, 11, 27), tmp_path)
    assert output.read_bytes() == b"synthetic op435"


def test_manual_queue_rejects_concurrent_submit_and_expires_unclaimed(nexus):
    task = MANUAL_SSW_ROUTES["/op103"]
    alice = nexus.alice.settings.agent_id
    repo = nexus.repo
    old = utc_now() - timedelta(minutes=3)
    expired = repo.enqueue(task=task, payload={}, target_agent_id=alice, max_attempts=1, now=old)
    assert repo.claim(agent_id=alice, capabilities={task}, lease_seconds=120) is None
    assert repo.get_job(expired)["status"] == "CANCELLED"
    nexus.alice.claim(["system.ping", *MANUAL_SSW_TASKS])
    assert nexus.http.post("/op103", data=REPORT_INPUT, follow_redirects=False).status_code == 303
    assert "pendente" in nexus.http.post("/op103", data=REPORT_INPUT).json()["detail"]


def test_debitos_keeps_legacy_csv_input_with_transfer_limit(nexus, monkeypatch):
    original = b"NF,Valor\n123,10\n"
    parsed = []

    def process(*, input_file, output_file, **_):
        assert input_file.suffix == ".csv"
        assert input_file.read_bytes() == original
        parsed.append(debits.carregar_planilha(input_file))
        parsed[-1].to_excel(output_file, index=False)
        return output_file

    monkeypatch.setattr(debits, "processar_planilha_debitos", process)
    http = nexus.http
    data = {"modo": "op475", "csrf_token": "test"}
    rejected = http.post("/debitos", data=data, files={"arquivo_excel": ("entrada.csv", bytes(1_048_577))})
    assert rejected.status_code == 422
    assert nexus.repo.list_jobs() == []
    accepted = http.post("/debitos", data=data, files={"arquivo_excel": ("entrada.csv", original)}, follow_redirects=False)
    assert accepted.status_code == 303
    nexus.finish_job()
    assert parsed[0]["NF"].tolist() == [123]


def test_debitos_entra_no_catalogo_sem_conceder_acesso_automatico(nexus, monkeypatch):
    task = MANUAL_SSW_ROUTES["/debitos"]
    flag = "NEXUS_SSW_DEBITOS_ENABLED"
    http = nexus.http
    monkeypatch.setattr(agent_routes, "is_admin", lambda _: True)
    nexus.repo.change_identity_permission(
        identity_key="rod/alice", actor="test", task=task, grant=False, ceiling=nexus.ceiling,
    )
    monkeypatch.setenv(flag, "false")
    blocked = http.get("/admin/agent-manager")
    assert blocked.status_code == 200 and f'value="{task}"' not in blocked.text
    data = FORM_DATA["/debitos"]
    files = {"arquivo_excel": ("entrada.csv", b"NF,Valor\n123,10\n")}
    assert http.post("/debitos", data=data, files=files).status_code == 503

    monkeypatch.setenv(flag, "true")
    available = http.get("/admin/agent-manager")
    assert available.status_code == 200 and 'action="/admin/agent-access/permissions"' not in available.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', available.text)[1]
    assert "allowlist" in http.post("/debitos", data=data, files=files).json()["detail"]
    assert nexus.repo.list_jobs() == []
    grant = http.post("/admin/agent-access/permissions", data={
        "identity": "rod/alice", "task": task, "action": "grant", "csrf": csrf,
    }, follow_redirects=False)
    assert grant.status_code == 303
    assert task in nexus.alice.claim(["system.ping", task])["permissions"]["tasks"]

    http.get("/synthetic-login/bob")
    monkeypatch.setattr(browser_transport, "browser_session_snapshot", lambda: [
        {**nexus.state, "session_binding": "b" * 48},
    ])
    assert task in nexus.bob.claim(["system.ping", task])["permissions"]["tasks"]
    accepted = http.post("/debitos", data=data, files=files, follow_redirects=False)
    assert accepted.status_code == 303
    assert len(nexus.repo.list_jobs()) == 1


@pytest.mark.parametrize("mode", ["op506", "completo"])
def test_financial_resume_does_not_repeat_op475_or_completed_op506(tmp_path, monkeypatch, mode):
    source, output = tmp_path / "original.xlsx", tmp_path / "resultado.xlsx"
    pd.DataFrame({
        "Valor": [10, 20], "NF": [1, 2], "UNIDADE": ["CWB"] * 2,
        "Vcto": ["28/11/2026"] * 2, "CNPJ LANC": ["00000000000001"] * 2,
        "LANÇ": ["CWB100", "CWB200"], "CTRC": ["CWB1", "CWB2"], "SKU": ["a", "b"],
        "MOTIVO": ["teste"] * 2, debits.RESULTADO_OP475: ["OK", "OK"], debits.RESULTADO_OP506: ["OK", "ERRO"],
    }).to_excel(source, index=False)
    writes = []

    class Stub506:
        def __init__(self, client):
            pass

        def open(self, unidade):
            assert unidade == "CWB"

        def indenizar(self, **kwargs):
            writes.append(kwargs)
            return {"seq_ctrc": "42", "mensagem": "ok"}

    monkeypatch.setattr(debits.OP475Despesas, "lancar", lambda *a, **k: pytest.fail("OP475 repetida"))
    monkeypatch.setattr(debits, "OP506Indenizacao", Stub506)
    debits.processar_planilha_debitos(client=None, input_file=source, output_file=output, modo=mode)
    assert len(writes) == 1 and writes[0]["lancamento"] == "200"
    assert pd.read_excel(output)[debits.RESULTADO_OP506].tolist() == ["OK", "OK"]


def test_uncertain_financial_write_preserves_first_row_and_stops_without_retry(tmp_path, monkeypatch):
    source, output = tmp_path / "debitos.xlsx", tmp_path / "processada.xlsx"
    pd.DataFrame({
        "Valor": [10, 20, 30], "NF": [1, 2, 3], "UNIDADE": ["CWB"] * 3,
        "Vcto": ["28/11/2026"] * 3, "CNPJ LANC": ["00000000000001"] * 3,
    }).to_excel(source, index=False)
    writes = []

    class Stub475:
        def __init__(self, client):
            pass

        def open(self):
            pass

        def lancar(self, **kwargs):
            writes.append(kwargs["nf"])
            if len(writes) == 2:
                raise browser_transport.SSWUncertainResultError("falha depois do envio")
            return {"lancamento": "100", "serie": 1}

    monkeypatch.setattr(debits, "OP475Despesas", Stub475)
    progress = jobs.Job("test")
    debits.processar_planilha_debitos(client=None, input_file=source, output_file=output, modo="op475", job=progress)
    result = pd.read_excel(output, keep_default_na=False)
    assert writes == ["1", "2"]
    assert result[debits.RESULTADO_OP475].tolist() == ["OK", "INCERTO", ""]
    assert progress.interrupted is True
    with pytest.raises(ValueError, match="Concilie"):
        debits.processar_planilha_debitos(client=None, input_file=output, output_file=source, modo="op475")
    assert writes == ["1", "2"]


def test_op930_resume_uses_original_files_and_rejects_other_user(nexus, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(nexus.repo.database_path.parent))
    seen = []
    audit = pd.DataFrame({"CTRC": ["AAA123456", "AAA123456", "BBB123456"],
                          "VALOR_CARGA": [10.5, 10.5, 200.0]})
    volume = audit.drop_duplicates("CTRC")

    def workflow(_client, *, output_dir, publicar, job, **kwargs):
        seen.append(kwargs)
        source = kwargs.get("resume_audit")
        if source is None:
            job.op930_partial = True
            job.op930_recoverable = True
            audit_path = output_dir / "incidentes_op930_parcial.xlsx"
            volume_path = output_dir / "volume_ctrcs_op930.xlsx"
            audit.to_excel(audit_path, index=False)
            volume.to_excel(volume_path, index=False)
        else:
            assert kwargs["expected_records"] == 3 and kwargs["expected_volume"] == 2
            assert pd.read_excel(source)["VALOR_CARGA"].tolist() == [10.5, 10.5, 200.0]
            assert pd.read_excel(kwargs["resume_volume"])["VALOR_CARGA"].tolist() == [10.5, 200.0]
            audit_path = output_dir / "incidentes_op930_auditoria.xlsx"
            volume_path = output_dir / "volume_ctrcs_op930.xlsx"
            audit.to_excel(audit_path, index=False)
            volume.to_excel(volume_path, index=False)
        publicar(audit_path, volume_path)
        return audit_path

    monkeypatch.setattr(incidents, "executar_incidentes_op930", workflow)
    monkeypatch.setattr(incidents, "publicar_incidentes", lambda **_: None)
    response = nexus.http.post("/incidentes-op930", data={**REPORT_INPUT, "timeout": 300}, follow_redirects=False)
    assert response.status_code == 303
    source_id = response.headers["location"].split("/")[-1]
    nexus.finish_job()
    source = jobs.JOBS[source_id]
    assert jobs.manual_resume_available(source)
    assert source.outcome == "partial"
    assert source.result_dir is not None and source.private_results is None
    jobs.JOBS.clear()  # simula reinício do processo web
    assert nexus.http.get(f"/jobs/{source_id}").status_code == 200
    source = jobs.JOBS[source_id]
    assert jobs.manual_resume_available(source)
    nexus.http.get("/synthetic-login/bob")
    assert nexus.http.post(f"/jobs/{source_id}/retomar", follow_redirects=False).status_code in {404, 409}
    nexus.http.get("/synthetic-login/alice")
    response = nexus.http.post(f"/jobs/{source_id}/retomar", follow_redirects=False)
    assert response.status_code == 303
    resumed_id = response.headers["location"].split("/")[-1]
    assert jobs.JOBS[resumed_id].manual_params["resume_source_id"] == source_id
    assert nexus.http.post(f"/jobs/{source_id}/retomar", follow_redirects=False).status_code == 409
    nexus.finish_job()
    assert jobs.JOBS[resumed_id].publication_status == "published"
    assert len(seen) == 2


def test_op930_heartbeat_twelve_hour_ceiling_and_manual_cancel(nexus):
    from datetime import datetime, timezone
    from modules.local_agent.repository import utc_text

    response = nexus.http.post("/incidentes-op930", data={**REPORT_INPUT, "timeout": 300}, follow_redirects=False)
    assert response.status_code == 303
    web_id = response.headers["location"].split("/")[-1]
    remote_id = jobs.JOBS[web_id].remote_id
    now = utc_now()
    agent_id = nexus.alice.settings.agent_id
    lease_token = "l" * 48
    with nexus.repo._transaction(immediate=True) as db:
        db.execute("""UPDATE local_agent_jobs SET status='LEASED', agent_id=?, lease_token=?,
                     lease_expires_at=?, started_at=? WHERE id=?""",
                   (agent_id, lease_token, utc_text(now + timedelta(seconds=120)),
                    utc_text(now - timedelta(hours=11)), remote_id))
    assert nexus.repo.get_job(remote_id)["status"] == "LEASED"
    state = nexus.repo.heartbeat(job_id=remote_id, agent_id=agent_id,
                                 lease_token=lease_token, lease_seconds=120, now=now)
    assert not state["cancellation_requested"]
    with nexus.repo._transaction(immediate=True) as db:
        db.execute("UPDATE local_agent_jobs SET started_at=? WHERE id=?",
                   (utc_text(now - timedelta(hours=13)), remote_id))
    state = nexus.repo.heartbeat(job_id=remote_id, agent_id=agent_id,
                                 lease_token=lease_token, lease_seconds=120, now=now)
    assert state["cancellation_requested"]
    assert nexus.repo.request_cancel(remote_id) == "CANCELLED"


def test_op930_reconcile_requires_current_device_grant_and_original_session(nexus):
    from modules.local_agent.repository import utc_text

    response = nexus.http.post("/incidentes-op930", data={**REPORT_INPUT, "timeout": 300}, follow_redirects=False)
    assert response.status_code == 303
    remote_id = jobs.JOBS[response.headers["location"].split("/")[-1]].remote_id
    agent_id = nexus.alice.settings.agent_id
    token = "l" * 48
    now = utc_now()
    with nexus.repo._transaction(immediate=True) as db:
        db.execute("""UPDATE local_agent_jobs SET status='LEASED', agent_id=?, lease_token=?,
                     lease_expires_at=?, started_at=? WHERE id=?""",
                   (agent_id, token, utc_text(now - timedelta(seconds=1)),
                    utc_text(now - timedelta(minutes=3)), remote_id))
    headers = {"X-Nexus-Agent-Id": agent_id, "Authorization": "Bearer " + nexus.alice.settings.token}
    body = {"job_id": remote_id, "lease_token": token, "session_binding": "b" * 48}
    assert nexus.http.post("/api/local-agent/v1/op930-reconcile", headers=headers, json=body).status_code == 409
    body["session_binding"] = "a" * 48
    reconciled = nexus.http.post("/api/local-agent/v1/op930-reconcile", headers=headers, json=body)
    assert reconciled.status_code == 200 and reconciled.json()["lease_token"] != token
    body["lease_token"] = reconciled.json()["lease_token"]
    nexus.repo.revoke_agent(agent_id)
    assert nexus.http.post("/api/local-agent/v1/op930-reconcile", headers=headers, json=body).status_code == 403


def test_op930_monitor_reconnects_to_existing_remote_job(nexus):
    response = nexus.http.post("/incidentes-op930", data={**REPORT_INPUT, "timeout": 300}, follow_redirects=False)
    assert response.status_code == 303
    original_web_id = response.headers["location"].split("/")[-1]
    remote_id = jobs.JOBS[original_web_id].remote_id
    jobs.JOBS.clear()  # monitor web reiniciado; fila remota preservada
    response = nexus.http.get(f"/jobs/remotos/{remote_id}", follow_redirects=False)
    assert response.status_code == 303
    new_web_id = response.headers["location"].split("/")[-1]
    assert new_web_id != original_web_id
    assert jobs.JOBS[new_web_id].remote_id == remote_id
    assert nexus.repo.get_job(remote_id)["status"] == "QUEUED"
    nexus.http.get("/synthetic-login/bob")
    assert nexus.http.get(f"/jobs/remotos/{remote_id}", follow_redirects=False).status_code == 404
