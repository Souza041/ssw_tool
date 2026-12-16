"""Sessão remota em abas reais do mesmo perfil Chromium."""

import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import re

import pytest
import uvicorn
from fastapi import FastAPI, Request
from playwright.sync_api import sync_playwright
from starlette.middleware.sessions import SessionMiddleware

from modules.local_agent.repository import LocalAgentRepository
from web import session_store


def test_chromium_tabs_share_remote_session_and_logout(tmp_path, monkeypatch):
    browsers = Path(__file__).resolve().parents[1] / "build" / "playwright-browsers"
    executable = browsers / "chromium-1187" / "chrome-win" / "chrome.exe"
    if not executable.exists():
        pytest.skip("Chromium empacotado indisponível")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    path = tmp_path / "agent.sqlite3"
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_DB", str(path))
    repo = LocalAgentRepository(path)
    code = repo.create_pairing(identity_key="rod/alice", tasks=frozenset({"system.ping"}),
                               created_by="test", ttl_seconds=120)
    agent = repo.redeem_pairing(code=code, machine_name="alice-pc")
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-session-secret")

    @app.get("/synthetic-login")
    def login(request: Request):
        client = session_store.RemoteAuthenticatedClient("ROD", "alice", "CWB", "b" * 48,
                                                         agent["agent_id"])
        request.session["ssw_session_id"] = session_store.criar_sessao(client)
        return {"ok": True}

    @app.get("/protected")
    def protected(request: Request):
        client = session_store.obter_client(request)
        return {"user": client.usuario if client else None}

    @app.get("/logout")
    def logout(request: Request):
        session_store.remover_sessao(request)
        return {"ok": True}

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                context = browser.new_context()
                first = context.new_page()
                first.goto(f"http://127.0.0.1:{port}/synthetic-login")
                second = context.new_page()
                assert second.goto(f"http://127.0.0.1:{port}/protected").json() == {"user": "alice"}
                session_store.CLIENTS.clear()
                session_store.SESSOES_CRIADAS_EM.clear()
                assert first.goto(f"http://127.0.0.1:{port}/protected").json() == {"user": "alice"}
                second.goto(f"http://127.0.0.1:{port}/logout")
                assert first.goto(f"http://127.0.0.1:{port}/protected").json() == {"user": None}
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_chromium_real_gce_page_operator_admin_and_blocked(tmp_path, monkeypatch):
    from modules.documentos import web as documents_web
    from modules.local_agent.config import GCE_QUERY_TASK

    executable = (Path(__file__).resolve().parents[1] / "build" / "playwright-browsers"
                  / "chromium-1187" / "chrome-win" / "chrome.exe")
    if not executable.exists():
        pytest.skip("Chromium empacotado indisponível")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(executable.parents[2]))
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_DB", str(tmp_path / "gce.sqlite3"))
    monkeypatch.setenv("NEXUS_SSW_DELEGATION_ENABLED", "true")
    monkeypatch.setenv("NEXUS_SSW_DELEGATED_TASKS", GCE_QUERY_TASK)
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_ALLOWED_TASKS", f"system.ping,{GCE_QUERY_TASK}")
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_PAIRED_TASKS", f"system.ping,{GCE_QUERY_TASK}")

    class EmptyDashboard(dict):
        def __missing__(self, key):
            return EmptyDashboard()

    dashboard = EmptyDashboard(
        cards=EmptyDashboard(items=[]), automation=EmptyDashboard(), carriers=[], items=[],
        filters=EmptyDashboard(search="", alert_type="", carrier_cnpj="", pending_status="",
                               lifecycle_status="ACTIVE"),
        pagination=EmptyDashboard(total_items=0, start_item=0, end_item=0, per_page=25,
                                  page=1, total_pages=1),
    )
    monkeypatch.setattr(documents_web, "dashboard_snapshot", lambda **_: dashboard)
    monkeypatch.setattr(session_store.RemoteAuthenticatedClient, "session_status",
                        lambda self: {"state": "authenticated"})

    def client_for_request(request):
        role = request.session.get("role")
        if not role:
            return None
        return session_store.RemoteAuthenticatedClient("ROD", role, "CWB", role * 32,
                                                       f"agent-{role}")

    monkeypatch.setattr(documents_web, "obter_client", client_for_request)

    def permission_state(agent_id, _ceiling):
        role = agent_id.removeprefix("agent-")
        permitted = frozenset({GCE_QUERY_TASK}) if role != "blocked" else frozenset()
        return {"identity_key": f"rod/{role}", "permissions": permitted,
                "capabilities": frozenset({GCE_QUERY_TASK}), "version": "0.2.16",
                "synchronized": True}

    repo = SimpleNamespace(sync_operational_profile=lambda *_: None,
                           permission_state=permission_state, gce_pipeline_running=lambda: False)
    monkeypatch.setattr("modules.documentos.remote_ssw.queue_repository", lambda: repo)
    monkeypatch.setattr(documents_web, "acquire_execution_lock",
                        lambda: SimpleNamespace(release=lambda: None))
    monkeypatch.setattr(documents_web, "executar_job", lambda *_args, **_kwargs: None)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-gce-secret")

    @app.get("/synthetic-login/{role}")
    def login(role: str, request: Request):
        request.session["role"] = role
        request.session["ssw_session_id"] = f"synthetic-{role}"
        return {"ok": True}

    app.include_router(documents_web.router)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=str(executable))
            try:
                for role, expected_button, expected_status in (
                    ("operator", True, 202), ("admin", True, 202), ("blocked", False, 403),
                ):
                    context = browser.new_context()
                    page = context.new_page()
                    page.goto(f"http://127.0.0.1:{port}/synthetic-login/{role}")
                    page.goto(f"http://127.0.0.1:{port}/documentos")
                    assert page.locator("#execute-now").count() == int(expected_button)
                    token = re.search(r'const csrfToken = "([^"]+)"', page.content())[1]
                    response = context.request.post(
                        f"http://127.0.0.1:{port}/documentos/executar",
                        headers={"X-CSRF-Token": token},
                    )
                    assert response.status == expected_status
                    context.close()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
