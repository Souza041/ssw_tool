import sqlite3
import threading
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from modules.local_agent import executor, repository
from operations.incidentes.checkpoint import OP101Checkpoint
from operations.incidentes.enrich import enriquecer_base_com_op101
from operations.incidentes.op101_history import OP101History
from ssw.browser_transport import SSWBrowserAuthenticationError


def test_real_sqlite_configuration_recovers_exclusive_wal_lock(tmp_path, monkeypatch):
    repo = repository.LocalAgentRepository(tmp_path / "queue.sqlite")
    original = repo._configured_connection
    failed_setup = threading.Event()

    def configured():
        try:
            return original()
        except sqlite3.OperationalError:
            failed_setup.set()
            raise

    monkeypatch.setattr(repo, "_configured_connection", configured)
    writer = sqlite3.connect(repo.database_path, isolation_level=None)
    writer.execute("PRAGMA locking_mode=EXCLUSIVE")
    writer.execute("BEGIN EXCLUSIVE")
    results, errors = [], []

    def read():
        try:
            with repo._connect() as db:
                results.extend(db.execute(f"PRAGMA {p}").fetchone()[0]
                               for p in ("journal_mode", "synchronous", "foreign_keys"))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=read)
    thread.start()
    try:
        assert failed_setup.wait(2)
    finally:
        writer.close()
        thread.join(6)
    assert errors == []
    assert results == ["wal", 2, 1]


def test_real_sqlite_retries_begin_but_never_transaction_body(tmp_path, monkeypatch):
    repo = repository.LocalAgentRepository(tmp_path / "queue.sqlite")
    acquired = threading.Event()
    release = threading.Event()
    saw_retry = threading.Event()
    real_sleep = repository.time.sleep
    with repo._connect() as db:
        db.execute("CREATE TABLE test_write (id INTEGER PRIMARY KEY)")
        db.commit()

    def writer():
        with sqlite3.connect(repo.database_path) as db:
            db.execute("INSERT INTO test_write VALUES (1)")
            acquired.set()
            release.wait(4)

    def during_retry(seconds):
        saw_retry.set()
        release.set()
        real_sleep(seconds)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert acquired.wait(2)
        monkeypatch.setattr(repository.time, "sleep", during_retry)
        with pytest.raises(sqlite3.IntegrityError):
            with repo._transaction(immediate=True) as db:
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
                db.execute("INSERT INTO test_write VALUES (2)")
                db.execute("INSERT INTO test_write VALUES (1)")
        assert saw_retry.is_set()
        with repo._connect() as db:
            assert [row[0] for row in db.execute("SELECT id FROM test_write")] == [1]
    finally:
        release.set()
        thread.join(5)


def test_real_sqlite_does_not_repeat_failed_commit(tmp_path):
    repo = repository.LocalAgentRepository(tmp_path / "queue.sqlite")
    with repo._connect() as db:
        db.executescript("""CREATE TABLE parent (id INTEGER PRIMARY KEY);
            CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED);""")
    calls = []
    with pytest.raises(sqlite3.IntegrityError):
        with repo._transaction(immediate=True) as db:
            db.execute("INSERT INTO child VALUES (1)")
            calls.append("body")
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM child").fetchone()[0] == 0
    assert calls == ["body"]


def test_claim_diagnostics_do_not_log_secrets(caplog):
    response = requests.Response()
    response.status_code = 500
    response.url = "https://example.invalid/private?token=hidden-secret"
    session = SimpleNamespace(post=lambda *_a, **_kw: response)
    client = executor.AgentClient(SimpleNamespace(server_url="https://example.invalid",
                                                  token="private-token", agent_id="test", request_timeout_seconds=15),
                                  session)
    with pytest.raises(executor.AgentProtocolError) as error:
        client.remote_auth_claim()
    executor.log_failure("poll", error.value)
    assert "endpoint=/api/local-agent/v1/remote-auth/claim" in caplog.text
    assert "status=500" in caplog.text and "causa=HTTPError" in caplog.text
    assert "hidden-secret" not in caplog.text and "private-token" not in caplog.text


def test_transient_log_batch_does_not_abort_op930(caplog, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    job_id = "11111111-1111-1111-1111-111111111111"
    results = []
    log_calls = []

    def logs(*_):
        log_calls.append(True)
        if len(log_calls) == 1:
            raise executor.AgentProtocolError("secret", status=500)

    client = SimpleNamespace(
        claim=lambda _: {"job": {"id": job_id, "payload": {}, "task": executor.OP930_TASK, "lease_token": "private"}},
        settings=SimpleNamespace(agent_id="windows-test"),
        session=SimpleNamespace(close=lambda: None),
        heartbeat=lambda *_: {},
        logs=logs,
        complete=lambda *_a, **kw: results.append(kw) or {"status": "SUCCEEDED"},
    )
    client.independent = lambda: client
    registry = executor.HandlerRegistry()

    def handler(_payload, context):
        for _ in range(25):
            context.log("Consulta")
        return {"op930_partial": True}

    registry.register(executor.OP930_TASK, handler)
    assert executor.LocalAgentExecutor(client, registry).run_once()
    assert results[0]["succeeded"] and results[0]["result"]["op930_partial"]
    assert job_id in caplog.text and "etapa=logs" in caplog.text and "secret" not in caplog.text


def test_heartbeat_continues_after_one_op930_transient_error():
    calls = []
    context = executor.ExecutionContext(lambda *_: None)

    def renew(*_args):
        calls.append(True)
        if len(calls) == 1:
            raise executor.AgentProtocolError("indisponível", status=500)
        heartbeat.stop_event.set()
        return {}

    heartbeat = executor._Heartbeat(SimpleNamespace(heartbeat=renew), "job", "private", context, 90,
                                    tolerate_transient=True)
    heartbeat.interval = 0
    heartbeat.start()
    heartbeat.thread.join(5)
    assert len(calls) == 2 and not context.cancelled()


def test_op930_heartbeat_retries_proxy_connection_within_lease_grace():
    calls = []
    context = executor.ExecutionContext(lambda *_: None)

    def renew(*_args):
        calls.append(True)
        if len(calls) <= 2:
            raise executor.AgentProtocolError("proxy indisponível", category="proxy")
        heartbeat.stop_event.set()
        return {}

    heartbeat = executor._Heartbeat(SimpleNamespace(heartbeat=renew), "job", "private", context, 90,
                                    tolerate_transient=True)
    heartbeat.interval = 0
    heartbeat.stop_event.wait = lambda _: heartbeat.stop_event.is_set()
    heartbeat.start()
    heartbeat.thread.join(5)
    assert len(calls) == 3 and not context.cancelled() and not heartbeat.lost_lease.is_set()
    assert not executor.AgentProtocolError("proxy auth", category="proxy", status=407).transient


@pytest.mark.parametrize("persistence_delay", [1, 3, 5, 10])
def test_op930_heartbeat_survives_delayed_backend_persistence(persistence_delay, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(executor.time, "monotonic", lambda: clock[0])
    context = executor.ExecutionContext(lambda *_: None)
    calls = []

    def renew(*_args):
        calls.append(True)
        clock[0] += persistence_delay
        if len(calls) == 1:
            raise executor.AgentProtocolError("backend busy", status=503)
        heartbeat.stop_event.set()
        return {}

    heartbeat = executor._Heartbeat(SimpleNamespace(heartbeat=renew), "job", "lease", context, 90,
                                    tolerate_transient=True)
    heartbeat.stop_event.wait = lambda delay: (
        clock.__setitem__(0, clock[0] + delay) or heartbeat.stop_event.is_set()
    )
    heartbeat._run()
    assert len(calls) == 2
    assert not context.cancelled()


def test_op930_heartbeat_reports_unconfirmed_lease_after_proxy_grace(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(executor.time, "monotonic", lambda: clock[0])
    context = executor.ExecutionContext(lambda *_: None)

    def failed(*_args):
        clock[0] += 31
        raise executor.AgentProtocolError("private proxy address", category="proxy")

    heartbeat = executor._Heartbeat(SimpleNamespace(heartbeat=failed), "job", "lease", context, 90,
                                    tolerate_transient=True)
    heartbeat.stop_event.wait = lambda delay: clock.__setitem__(0, clock[0] + delay) or False
    heartbeat._run()
    assert heartbeat.lost_lease.is_set() and context.cancelled()
    with pytest.raises(RuntimeError, match="Heartbeat sem confirmação"):
        context.raise_if_cancelled()
    assert "private proxy address" not in context.cancellation_reason


def test_op930_heartbeat_rejects_proxy_auth_407_without_grace():
    context = executor.ExecutionContext(lambda *_: None)

    def rejected(*_args):
        raise executor.AgentProtocolError("proxy credential", category="proxy", status=407)

    heartbeat = executor._Heartbeat(SimpleNamespace(heartbeat=rejected), "job", "lease", context, 90,
                                    tolerate_transient=True)
    heartbeat.stop_event.wait = lambda _: False
    heartbeat._run()
    assert context.cancelled() and heartbeat.lost_lease.is_set()


def test_gce_upload_retries_503_without_reexecuting_handler(monkeypatch):
    responses = []

    def put(*_args, **_kwargs):
        response = requests.Response()
        response.status_code = 503 if len(responses) < 2 else 204
        responses.append(response.status_code)
        return response

    monkeypatch.setattr(executor.time, "sleep", lambda _: None)
    client = executor.AgentClient(
        SimpleNamespace(server_url="https://example.invalid", token="token", agent_id="agent",
                        request_timeout_seconds=15),
        SimpleNamespace(put=put),
    )
    client.upload_gce_report("job", "lease", "resultado", b"report")
    assert responses == [503, 503, 204]


def test_op101_only_retries_failed_read(monkeypatch):
    monkeypatch.setattr("operations.incidentes.op101_history.time.sleep", lambda _: None)
    calls = []

    def get(path, *, params, retries):
        calls.append((path, None, retries))
        return SimpleNamespace(json=lambda: {"sequencial": "9"})

    def post(path, payload, *, retries):
        calls.append((path, payload["act"], retries))
        if payload["act"] == "O" and sum(row[1] == "O" for row in calls) == 1:
            raise requests.Timeout("secreto")
        return SimpleNamespace(text="")

    op101 = OP101History(SimpleNamespace(get=get, post=post))
    assert op101.consultar_historico("AAA123456")["sequencial"] == "9"
    assert [(act, retries) for _, act, retries in calls] == [(None, 1), ("P1", 1), ("O", 1), ("O", 1)]
    assert (op101.http_attempts, op101.http_retries) == (4, 1)


def test_op101_duplicate_occurrences_make_one_http_sequence_per_ctrc():
    calls = []
    logs = []

    def get(path, *, params, retries):
        calls.append(("GET", path, params["dd_chave"]))
        return SimpleNamespace(json=lambda: {"sequencial": "9"})

    def post(path, payload, *, retries):
        calls.append(("POST", path, payload["act"]))
        return SimpleNamespace(text="")

    op101 = OP101History(SimpleNamespace(get=get, post=post))
    rows = pd.DataFrame({"CTRC": ["AAA123456"] * 4 + ["BBB123456"],
                         "_OC_NORMALIZADA": ["11", "52", "11", "54", "11"]})
    result = enriquecer_base_com_op101(rows, op101, log_func=logs.append)
    assert len(result) == 5 and result["STATUS_OP101"].eq("OK").all()
    assert result["_OC_NORMALIZADA"].tolist() == ["11", "52", "11", "54", "11"]
    assert len(calls) == op101.http_attempts == 6
    assert [call[0] for call in calls] == ["GET", "POST", "POST"] * 2
    assert len([line for line in logs if line.startswith("Consultando OP101")]) == 2
    assert result.attrs["op101_metricas"]["cache_hits"] == 3


def test_partial_rows_resume_completed_queries_and_preserve_scope(tmp_path):
    checkpoint = OP101Checkpoint(tmp_path, ("rod", "alice", "MTZ", "inicio", "fim"))
    base = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456", "CCC123456"]})
    seen = []
    progress = []
    rejected = {"BBB123456": ValueError("secreto")}

    def read(*, serie_numero_ctrc, limite):
        seen.append(serie_numero_ctrc)
        if serie_numero_ctrc in rejected:
            raise rejected[serie_numero_ctrc]
        return {"ctrc": serie_numero_ctrc, "ocorrencias": [], "ultima_ocorrencia": None}

    first = enriquecer_base_com_op101(base, SimpleNamespace(consultar_historico=read), checkpoint=checkpoint,
                                     progress=lambda done, total: progress.append((done, total)))
    assert first["STATUS_OP101"].tolist() == ["OK", "ERRO", "OK"]
    assert "secreto" not in first["ERRO_OP101"].tolist()[1] and progress[-1] == (3, 3)
    assert OP101Checkpoint(tmp_path, ("rod", "bob", "MTZ", "inicio", "fim")).load("AAA123456") is None
    rejected.clear()
    seen.clear()
    again = enriquecer_base_com_op101(base, SimpleNamespace(consultar_historico=read), checkpoint=checkpoint)
    assert seen == ["BBB123456"] and again["STATUS_OP101"].tolist() == ["OK"] * 3


@pytest.mark.parametrize("exception,count", [
    (SSWBrowserAuthenticationError("sessão expirada"), 1),
    (requests.Timeout("falha sistêmica"), 6),
])
def test_op101_stops_on_session_loss_or_systemic_error(exception, count):
    frame = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456", "CCC123456", "DDD123456"]})
    calls = []

    def read(**kwargs):
        calls.append(kwargs)
        raise exception

    result = enriquecer_base_com_op101(frame, SimpleNamespace(consultar_historico=read))
    assert len(calls) == count and result.attrs["op101_interrompida"]
    affected = min(count, 3)
    assert result["STATUS_OP101"].tolist() == ["ERRO"] * affected + ["PENDENTE"] * (4 - affected)


def test_cancellation_keeps_previous_checkpoint_and_stops_next_ctrc(tmp_path):
    checkpoint = OP101Checkpoint(tmp_path, ("rod", "alice", "MTZ", "inicio", "fim"))
    context = executor.ExecutionContext(lambda *_: None)
    calls = []

    def read(*, serie_numero_ctrc, limite):
        calls.append(serie_numero_ctrc)
        context.cancel_event.set()
        return {"ctrc": serie_numero_ctrc, "ocorrencias": [], "ultima_ocorrencia": None}

    base = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456"]})
    with pytest.raises(RuntimeError, match="cancelada"):
        enriquecer_base_com_op101(base, SimpleNamespace(consultar_historico=read),
                                 check_cancel=context.raise_if_cancelled, checkpoint=checkpoint)
    assert calls == ["AAA123456"]
    assert checkpoint.load("AAA123456") is not None


def test_workflow_exports_partial_without_hiding_unprocessed_rows(tmp_path, monkeypatch):
    from operations.incidentes import workflow
    from web.jobs import Job

    frame = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456", "CCC123456"]})
    client = object()
    monkeypatch.setattr(workflow, "OP930Report", lambda _: SimpleNamespace(
        gerar_e_baixar_por_cnpj=lambda **_: tmp_path / "fake.xlsx"))
    monkeypatch.setattr(workflow, "extrair_volume_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "tratar_op930", lambda **_: frame.copy())
    monkeypatch.setattr(workflow, "baixar_xmls_cte", lambda **_: pytest.fail("Sessão expirada deve parar as consultas"))
    monkeypatch.setattr(workflow, "publicar_incidentes", lambda **_: pytest.fail("Relatório parcial não pode ser publicado"))
    visits = []

    def read(*, serie_numero_ctrc, limite):
        visits.append(serie_numero_ctrc)
        if len(visits) > 1:
            raise SSWBrowserAuthenticationError("expirada")
        return {"ctrc": serie_numero_ctrc, "ocorrencias": [], "ultima_ocorrencia": None}

    monkeypatch.setattr(workflow, "OP101History", lambda *_, **__: SimpleNamespace(consultar_historico=read))
    job = Job(id="fixture", module="OP930")
    result = workflow.executar_incidentes_op930(client, "011226", "071226", tmp_path,
                                                grupos={"Teste": ["0"]}, job=job)
    assert result.name == "incidentes_op930_parcial.xlsx"
    assert pd.read_excel(result)["STATUS_OP101"].tolist() == ["OK", "ERRO", "PENDENTE"]
    # As três etapas de XML continuam pendentes após a interrupção de OP101.
    assert job.op930_partial and job.progress == 3 and job.total == 8
