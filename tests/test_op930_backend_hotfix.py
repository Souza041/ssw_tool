from datetime import datetime, timezone
from types import SimpleNamespace
import json
from pathlib import Path
import re

import pytest

from modules.local_agent import repository as repository_module
from web import jobs


def test_op930_monitor_can_pass_two_hours_without_cancelling(monkeypatch):
    calls = []
    sequence = [
        {"id": "remote", "task": "ssw.manual.incidentes_op930", "target_agent_id": "agent-a",
         "status": "LEASED", "logs": [], "progress_current": 3911, "progress_total": 4916,
         "lease_expires_at": "2099-01-01T00:00:00+00:00", "started_at": "2026-12-18T08:00:00+00:00"},
        {"id": "remote", "task": "ssw.manual.incidentes_op930", "target_agent_id": "agent-a",
         "status": "SUCCEEDED", "logs": [], "progress_current": 4916, "progress_total": 4916,
         "started_at": "2026-12-18T08:00:00+00:00", "finished_at": "2026-12-18T10:15:00+00:00"},
    ]

    class Repo:
        _op930_ceiling = staticmethod(lambda: 43200)

        def __init__(self, *_):
            pass

        def get_job(self, *_args, **_kwargs):
            return sequence.pop(0)

        def request_cancel(self, *_args):
            calls.append("cancel")

    monkeypatch.setattr(repository_module, "LocalAgentRepository", Repo)
    monkeypatch.setattr(repository_module, "utc_now", lambda: datetime(2026, 12, 18, 10, 15, tzinfo=timezone.utc))
    monkeypatch.setattr(jobs, "_receive_manual_result", lambda *_args, **_kwargs: ["arquivo"])
    monkeypatch.setattr(jobs, "load_server_settings", lambda: SimpleNamespace(database_path="unused"), raising=False)
    monkeypatch.setattr("modules.local_agent.config.load_server_settings",
                        lambda: SimpleNamespace(database_path="unused"))
    ticks = iter([0, 1, 7201, 7202, 7203])
    monkeypatch.setattr(jobs.time, "monotonic", lambda: next(ticks, 7204))
    monkeypatch.setattr(jobs.time, "sleep", lambda *_: None)
    job = jobs.Job("web", module="OP930")
    assert jobs.await_manual_ssw(job, "ssw.manual.incidentes_op930", "remote", "agent-a") == ["arquivo"]
    assert job.progress == 4916 and job.total == 4916
    assert calls == []


def test_other_manual_monitor_detaches_without_cancelling(monkeypatch):
    calls = []

    class Repo:
        def __init__(self, *_):
            pass

        def get_job(self, *_args, **_kwargs):
            return {"id": "remote", "task": "ssw.manual.op455", "target_agent_id": "agent-a",
                    "status": "LEASED", "logs": [], "progress_current": 1, "progress_total": 2,
                    "lease_expires_at": "2099-01-01T00:00:00+00:00"}

        def request_cancel(self, *_args):
            calls.append("cancel")

    monkeypatch.setattr(repository_module, "LocalAgentRepository", Repo)
    monkeypatch.setattr("modules.local_agent.config.load_server_settings",
                        lambda: SimpleNamespace(database_path="unused"))
    ticks = iter([0, 1, 7201])
    monkeypatch.setattr(jobs.time, "monotonic", lambda: next(ticks, 7202))
    monkeypatch.setattr(jobs.time, "sleep", lambda *_: None)
    with pytest.raises(jobs.MonitoringDetached):
        jobs.await_manual_ssw(jobs.Job("web"), "ssw.manual.op455", "remote", "agent-a")
    assert calls == []


def test_manual_queue_timeout_still_cancels_unclaimed_job(monkeypatch):
    from modules.local_agent import config
    calls = []

    class Repo:
        def __init__(self, *_):
            pass

        def get_job(self, *_args, **_kwargs):
            return {"id": "remote", "task": "ssw.manual.incidentes_op930", "target_agent_id": "agent-a",
                    "status": "QUEUED", "logs": [], "progress_current": 0, "progress_total": 0}

        def request_cancel(self, job_id):
            calls.append(job_id)

    monkeypatch.setattr(repository_module, "LocalAgentRepository", Repo)
    monkeypatch.setattr(config, "load_server_settings", lambda: SimpleNamespace(database_path="unused"))
    monkeypatch.setattr(config, "MANUAL_SSW_QUEUE_SECONDS", 120)
    ticks = iter([0, 121, 122])
    monkeypatch.setattr(jobs.time, "monotonic", lambda: next(ticks, 123))
    with pytest.raises(RuntimeError, match="não iniciou"):
        jobs.await_manual_ssw(jobs.Job("web"), "ssw.manual.incidentes_op930", "remote", "agent-a")
    assert calls == ["remote"]


def test_terminal_counter_uses_backend_time_and_stops_with_no_estimate():
    from playwright.sync_api import sync_playwright

    template = (Path(__file__).parents[1] / "web/templates/job_status.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", template, re.S).group(1)
    script = script.replace("{{ job_id }}", "test")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content("""<span id='progress-text'></span><div id='progress-bar'></div>
                <pre id='logbox'></pre><div id='download-area'></div><a id='download-link'></a>
                <p id='stage-text'></p><p id='metrics-text'></p><p id='time-text'></p>
                <form id='resume-form'></form><form id='reconnect-form'></form>""")
            page.evaluate("""() => {
                window.clock = Date.parse('2026-12-18T10:20:00Z');
                Date.now = () => window.clock;
                window.setInterval = callback => { window.tick = callback; };
                window.EventSource = function() { window.source = this; this.close = () => {}; };
            }""")
            page.evaluate("() => {" + script + "}")
            def send(data):
                page.evaluate("data => window.source.onmessage({data: JSON.stringify(data)})", data)
            send({"type": "progress", "progress": 50, "total": 100,
                  "started_at": "2026-12-18T08:00:00Z", "server_now": "2026-12-18T10:20:00Z"})
            send({"type": "log", "message": "Consultando OP101 | registro=50/100 | consulta=50"})
            page.evaluate("window.tick()")
            assert "2m" not in page.locator("#time-text").inner_text()
            send({"type": "done", "progress": 100, "total": 100, "files": [],
                  "started_at": "2026-12-18T08:00:00Z", "finished_at": "2026-12-18T10:30:00Z"})
            before = page.locator("#time-text").inner_text()
            assert "150m 0s" in before
            page.evaluate("window.clock += 3600000; window.tick()")
            assert page.locator("#time-text").inner_text() == before
            assert "Estimativa" not in before
        finally:
            browser.close()


def test_op930_artifacts_persist_with_digest_expiry_and_space_cap(tmp_path, monkeypatch):
    from web import op930_artifacts as store

    monkeypatch.setenv("NEXUS_OP930_RESULT_DIR", str(tmp_path / "private"))
    source = tmp_path / "source"
    source.mkdir()
    (source / "0").write_bytes(b"audit")
    (source / "1").write_bytes(b"volume")
    job = SimpleNamespace(id="e5e660b4-f05f-49fa-9a4d-0e16f9fc7275", remote_id="remote",
                          agent_id="agent-a", manual_identity={"dominio": "ROD", "usuario": "alice", "unidade": "CWB"},
                          manual_params={"data_inicial": "171226", "data_final": "181226", "timeout": 300},
                          started_at="2026-12-18T08:00:00Z", finished_at="2026-12-18T10:00:00Z",
                          progress=100, total=100, recoverable=True)
    path, metadata = store.save(job, source)
    assert store.load(job.id)[1]["digests"] == metadata["digests"]
    assert path.parent == (tmp_path / "private").resolve()
    (path / "0").write_bytes(b"tampered")
    assert store.load(job.id) is None
    (path / "0").write_bytes(b"audit")
    monkeypatch.setattr(store, "_limits", lambda: (72 * 3600, 1))
    another = SimpleNamespace(**{**job.__dict__, "id": "81cc4a73-2f71-41a8-a7a3-867da826d6c5"})
    with pytest.raises(RuntimeError, match="Espaço"):
        store.save(another, source)
    monkeypatch.setattr(store, "_limits", lambda: (72 * 3600, 1024))
    original_time = store.time.time
    monkeypatch.setattr(store.time, "time", lambda: original_time() + 73 * 3600)
    assert store.load(job.id) is None
    store.save(another, source)
    assert not path.exists()
