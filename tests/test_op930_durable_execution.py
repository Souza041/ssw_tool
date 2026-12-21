"""Regression coverage for OP930 lease fencing and durable local state."""

from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pandas as pd

from modules.local_agent.op930_workspace import OP930Workspace
from modules.local_agent.repository import LocalAgentRepository
from modules.local_agent.executor import AgentProtocolError, ExecutionContext, HandlerRegistry, LocalAgentExecutor, _OP930Lease


TASK = "ssw.manual.incidentes_op930"
AGENT = "windows-test"
BINDING = "a" * 48
START = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def _leased_job(tmp_path, version="0.2.20"):
    repo = LocalAgentRepository(tmp_path / "queue.sqlite3")
    job_id = repo.enqueue(
        task=TASK, payload={"session_binding": BINDING, "dominio": "ROD", "usuario": "alice",
                            "unidade": "CWB", "data_inicial": "2026-12-01", "data_final": "2026-12-18"},
        target_agent_id=AGENT, max_attempts=1, concurrency_key="ssw.session:test", now=START,
    )
    offer = repo.poll(agent_id=AGENT, capabilities={TASK}, lease_seconds=120,
                      agent_version=version,
                      now=START, idle_refresh_seconds=0)
    return repo, job_id, offer["job"]["lease_token"]


@pytest.mark.parametrize("outage_seconds", [30, 180, 600])
def test_op930_outage_keeps_same_job_and_rotates_fencing_token(tmp_path, outage_seconds):
    repo, job_id, token = _leased_job(tmp_path)
    later = START + timedelta(seconds=outage_seconds)
    assert repo.poll(agent_id=AGENT, capabilities={TASK}, lease_seconds=120,
                     agent_version="0.2.20",
                     now=later, idle_refresh_seconds=0)["job"] is None
    state = repo.get_job(job_id)
    assert state["status"] == "LEASED" and state["agent_id"] == AGENT
    with pytest.raises(RuntimeError, match="operação pendente"):
        repo.enqueue(task=TASK, payload={"session_binding": BINDING}, target_agent_id=AGENT,
                     max_attempts=1, concurrency_key="ssw.session:test", now=later)
    resumed = repo.reconcile_op930(job_id=job_id, agent_id=AGENT, lease_token=token,
                                    session_binding=BINDING, lease_seconds=120, now=later)
    assert resumed["lease_token"] != token
    assert repo.heartbeat(job_id=job_id, agent_id=AGENT, lease_token=resumed["lease_token"],
                          lease_seconds=120, now=later)["cancellation_requested"] is False
    with pytest.raises(LookupError):
        repo.heartbeat(job_id=job_id, agent_id=AGENT, lease_token=token,
                       lease_seconds=120, now=later)
    with pytest.raises(LookupError):
        repo.check_manual_artifact_lease(job_id=job_id, agent_id=AGENT, lease_token=token)
    with pytest.raises(LookupError):
        repo.complete(job_id=job_id, agent_id=AGENT, lease_token=token,
                      succeeded=True, result={"files": []}, now=later)


def test_reconcile_rejects_wrong_identity_cancellation_and_cap(tmp_path):
    repo, job_id, token = _leased_job(tmp_path)
    later = START + timedelta(minutes=3)
    with pytest.raises(LookupError):
        repo.reconcile_op930(job_id=job_id, agent_id=AGENT, lease_token=token,
                             session_binding="b" * 48, lease_seconds=120, now=later)
    assert repo.request_cancel(job_id, now=later) == "CANCELLED"
    with pytest.raises(LookupError):
        repo.reconcile_op930(job_id=job_id, agent_id=AGENT, lease_token=token,
                             session_binding=BINDING, lease_seconds=120, now=later)
    assert repo.get_job(job_id)["status"] == "CANCELLED"

    repo2, job2, token2 = _leased_job(tmp_path / "second")
    with pytest.raises(LookupError):
        repo2.reconcile_op930(job_id=job2, agent_id=AGENT, lease_token=token2,
                              session_binding=BINDING, lease_seconds=120,
                              now=START + timedelta(hours=12))


def test_log_outbox_replays_once_after_lost_ack(tmp_path):
    repo, job_id, token = _leased_job(tmp_path)
    workspace = OP930Workspace(job_id, base=tmp_path / "workspaces")
    payload = {"dominio": "ROD", "usuario": "alice", "unidade": "CWB",
               "session_binding": BINDING, "data_inicial": "2026-12-01", "data_final": "2026-12-18"}
    workspace.initialize(payload, token, AGENT)
    workspace.add_log("INFO", "Etapa XML verificada")
    replay = OP930Workspace(job_id, base=tmp_path / "workspaces")
    entries = replay.pending_logs()
    assert len(entries) == 1 and replay.lease_token() == token and replay.payload() == payload
    for _ in range(2):
        assert repo.append_logs(job_id=job_id, agent_id=AGENT, lease_token=token,
                                entries=entries, now=START) == 1
    assert len(repo.get_job(job_id)["logs"]) == 1
    replay.acknowledge_logs([entries[0]["event_id"]])
    assert replay.pending_logs() == []


def test_workspace_skips_only_verified_artifacts(tmp_path):
    workspace = OP930Workspace(str(uuid4()), base=tmp_path)
    raw = workspace.root / "op930" / "bruto" / "um.xlsx"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(b"original")
    workspace.record_artifact("raw:grupo:cnpj", raw, count=7)
    assert workspace.artifact("raw:grupo:cnpj") == (raw.resolve(), 7)
    raw.write_bytes(b"alterado")
    assert workspace.artifact("raw:grupo:cnpj") is None
    outside = tmp_path / "fora.xlsx"
    outside.write_bytes(b"conteudo")
    with pytest.raises(ValueError):
        workspace.record_artifact("outside", outside)


def test_workspace_fences_concurrent_local_worker(tmp_path):
    workspace = OP930Workspace(str(uuid4()), base=tmp_path)
    with workspace.exclusive():
        with pytest.raises(BlockingIOError):
            with OP930Workspace(workspace.job_id, base=tmp_path).exclusive():
                pytest.fail("segundo worker iniciou")
    with workspace.exclusive():
        pass


def test_backend_restart_reconciles_same_job_without_requeue(tmp_path):
    repo, job_id, token = _leased_job(tmp_path)
    del repo
    reopened = LocalAgentRepository(tmp_path / "queue.sqlite3")
    later = START + timedelta(minutes=10)
    assert reopened.poll(agent_id=AGENT, capabilities={TASK}, lease_seconds=120,
                         agent_version="0.2.20", now=later)["job"] is None
    resumed = reopened.reconcile_op930(job_id=job_id, agent_id=AGENT, lease_token=token,
                                        session_binding=BINDING, lease_seconds=120, now=later)
    assert resumed["lease_token"] != token


def test_older_agent_keeps_previous_expired_lease_behavior(tmp_path):
    repo, job_id, _ = _leased_job(tmp_path, version="0.2.19")
    repo.poll(agent_id=AGENT, capabilities={TASK}, lease_seconds=120,
              agent_version="0.2.19", now=START + timedelta(minutes=3))
    assert repo.get_job(job_id)["status"] == "FAILED"


def test_monitor_can_expire_abandoned_op930_at_twelve_hours(tmp_path):
    repo, job_id, _ = _leased_job(tmp_path)
    assert repo.expire_op930_if_due(job_id, now=START + timedelta(hours=11)) is False
    assert repo.expire_op930_if_due(job_id, now=START + timedelta(hours=12, seconds=1)) is True
    assert repo.get_job(job_id)["status"] == "FAILED"


def test_agent_restart_replays_saved_completion_without_handler(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    job_id = str(uuid4())
    workspace = OP930Workspace(job_id)
    workspace.initialize({"session_binding": BINDING, "dominio": "ROD", "usuario": "alice",
                          "unidade": "CWB", "data_inicial": "2026-12-01", "data_final": "2026-12-18"},
                         "old-token", AGENT)
    workspace.put("completion", json.dumps({"succeeded": True, "result": {"files": []},
                                            "error_message": None}))
    archive = workspace.root / "resultado.zip"
    archive.write_bytes(b"resultado previamente enviado")
    workspace.record_artifact("archive", archive)

    class Client:
        settings = SimpleNamespace(agent_id=AGENT)

        def claim(self, *_):
            pytest.fail("claim repetiria a automação")

        def complete(self, received_id, token, **payload):
            assert received_id == job_id and token == "old-token"
            assert payload["succeeded"]
            return {"status": "SUCCEEDED"}

    assert LocalAgentExecutor(Client(), HandlerRegistry()).run_once()
    assert workspace.get("status") == "concluido"


def test_restart_without_ssw_session_stays_paused_without_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    workspace = OP930Workspace(str(uuid4()))
    workspace.initialize({"session_binding": BINDING, "dominio": "ROD", "usuario": "alice",
                          "unidade": "CWB", "data_inicial": "2026-12-01", "data_final": "2026-12-18"},
                         "token", AGENT)
    monkeypatch.setattr("ssw.browser_transport.browser_session_snapshot", lambda: [])

    class Client:
        settings = SimpleNamespace(agent_id=AGENT)

        def claim(self, *_):
            pytest.fail("claim não pode iniciar outro job")

    assert LocalAgentExecutor(Client(), HandlerRegistry()).run_once() is False
    assert workspace.get("status") == "pausado"


def test_upload_failure_retries_without_reexecuting_handler(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    job_id = str(uuid4())
    calls = {"handler": 0, "upload": 0, "complete": 0}
    payload = {"session_binding": BINDING, "dominio": "ROD", "usuario": "alice",
               "unidade": "CWB", "data_inicial": "2026-12-01", "data_final": "2026-12-18"}

    class Session:
        def close(self):
            pass

    class Client:
        settings = SimpleNamespace(agent_id=AGENT)
        session = Session()

        def claim(self, *_):
            return {"job": {"id": job_id, "task": TASK, "payload": payload,
                            "lease_token": "token"}, "lease_seconds": 120}

        def independent(self):
            return self

        def heartbeat(self, *_):
            return {"cancellation_requested": False}

        def logs(self, *_):
            return None

        def upload_gce_report(self, *_):
            calls["upload"] += 1
            if calls["upload"] == 1:
                raise AgentProtocolError("indisponível", status=503, category="http")

        def complete(self, *_args, **_kwargs):
            calls["complete"] += 1
            return {"status": "SUCCEEDED"}

    registry = HandlerRegistry()

    def handler(_payload, context):
        calls["handler"] += 1
        context.set_progress(1, 1)
        context.log("Etapa verificada")
        context.upload_gce_report("resultado", b"zip")
        return {"ok": True}

    registry.register(TASK, handler)
    assert LocalAgentExecutor(Client(), registry).run_once()
    assert calls == {"handler": 1, "upload": 2, "complete": 1}
    workspace = OP930Workspace(job_id)
    assert workspace.get("status") == "concluido"
    assert workspace.pending_logs() == []


def test_verified_op101_stage_resumes_at_xml_without_losing_financial_values(tmp_path, monkeypatch):
    from operations.incidentes import workflow

    base = pd.DataFrame({"CTRC": ["AAA123456", "AAA123456", "BBB123456"],
                         "VALOR_CARGA": [120.50, 120.50, 999.75]})
    volume = pd.DataFrame({"CTRC": ["AAA123456", "BBB123456"],
                           "VALOR_CARGA": [120.50, 999.75]})
    enriched = base.assign(STATUS_OP101="OK")
    paths = [tmp_path / name for name in ("base.xlsx", "volume.xlsx", "op101.xlsx")]
    for frame, path in zip((base, volume, enriched), paths, strict=True):
        frame.to_excel(path, index=False)
    monkeypatch.setattr(workflow, "OP930Report", lambda *_: pytest.fail("OP930 repetida"))
    monkeypatch.setattr(workflow, "enriquecer_base_com_op101", lambda **_: pytest.fail("OP101 repetida"))
    monkeypatch.setattr(workflow, "preparar_base_analitica", lambda frame: frame)

    class ReachedXML(Exception):
        pass

    def inspect_xml(**kwargs):
        frame = kwargs["df"]
        assert frame["CTRC"].tolist() == base["CTRC"].tolist()
        assert frame["VALOR_CARGA"].tolist() == [120.50, 120.50, 999.75]
        raise ReachedXML

    monkeypatch.setattr(workflow, "baixar_xmls_cte", inspect_xml)
    with pytest.raises(ReachedXML):
        workflow.executar_incidentes_op930(
            object(), "181226", "181226", tmp_path / "out", grupos={"G": ["1"]},
            resume_audit=paths[0], resume_volume=paths[1], resume_enriched=paths[2],
            expected_records=3, expected_volume=2,
        )


def test_heartbeat_pauses_after_uncertainty_then_resumes_on_confirmation(tmp_path):
    workspace = OP930Workspace(str(uuid4()), base=tmp_path)
    workspace.initialize({"session_binding": BINDING}, "token", AGENT)
    calls = []

    class Client:
        session = SimpleNamespace(close=lambda: None)

        def independent(self):
            return self

        def heartbeat(self, *_):
            calls.append("heartbeat")
            if len(calls) == 1:
                raise AgentProtocolError("timeout", category="timeout")
            return {"cancellation_requested": False}

    class Stop:
        count = 0

        def is_set(self):
            return self.count >= 2

        def wait(self, _):
            self.count += 1
            return self.is_set()

    context = ExecutionContext(lambda *_: None)
    lease = _OP930Lease(Client(), workspace, context, 120)
    lease.confirmed_until = time.monotonic() - 1
    lease.stop_event = Stop()
    lease._heartbeat_loop()
    assert calls == ["heartbeat", "heartbeat"]
    assert lease.authorized.is_set() and not context.cancelled()
    assert workspace.get("status") == "executando"


def test_http_407_blocks_op930_without_reconciliation(tmp_path):
    workspace = OP930Workspace(str(uuid4()), base=tmp_path)
    workspace.initialize({"session_binding": BINDING}, "token", AGENT)

    class Client:
        session = SimpleNamespace(close=lambda: None)

        def independent(self):
            return self

        def heartbeat(self, *_):
            raise AgentProtocolError("proxy auth", category="proxy", status=407)

        def reconcile_op930(self, *_):
            pytest.fail("HTTP 407 não é recuperável")

    context = ExecutionContext(lambda *_: None)
    lease = _OP930Lease(Client(), workspace, context, 120)
    lease._heartbeat_loop()
    assert context.cancelled() and not lease.authorized.is_set()
    assert workspace.get("status") == "bloqueado"


@pytest.mark.parametrize("version,durable", [
    ("0.2.19", False), ("0.2.20", True), ("0.2.21", True), ("0.2.100", True), ("0.3.0", True),
    ("1.0.0", True), ("0.10.0", True), ("0.1.99", False), ("0.2.21-rc1", False), ("", False),
])
def test_op930_durable_lease_covers_future_versions(tmp_path, version, durable):
    repo, job_id, _ = _leased_job(tmp_path, version=version)
    later = START + timedelta(seconds=600)
    repo.poll(agent_id=AGENT, capabilities={TASK}, lease_seconds=120, agent_version=version,
              now=later, idle_refresh_seconds=0)
    assert (repo.get_job(job_id)["status"] == "LEASED") is durable
