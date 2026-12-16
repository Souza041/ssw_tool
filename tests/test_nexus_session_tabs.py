"""Uma sessão Nexus remota deve sobreviver a outra aba ou outro worker."""

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from modules.local_agent.repository import LocalAgentRepository
from web import session_store


def test_remote_session_survives_new_tab_and_process_cache_loss(tmp_path, monkeypatch):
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

    with TestClient(app) as browser:
        assert browser.get("/synthetic-login").status_code == 200
        cookie = browser.cookies.get("session")
        assert browser.get("/protected").json() == {"user": "alice"}
        session_store.CLIENTS.clear()
        session_store.SESSOES_CRIADAS_EM.clear()
        assert browser.get("/protected").json() == {"user": "alice"}
        assert browser.get("/logout").status_code == 200
        assert browser.get("/protected", cookies={"session": cookie}).json() == {"user": None}


def test_remote_session_revocation_is_shared_across_workers(tmp_path, monkeypatch):
    path = tmp_path / "agent.sqlite3"
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_DB", str(path))
    repo = LocalAgentRepository(path)
    code = repo.create_pairing(identity_key="rod/alice", tasks=frozenset({"system.ping"}),
                               created_by="test", ttl_seconds=120)
    agent = repo.redeem_pairing(code=code, machine_name="alice-pc")
    client = session_store.RemoteAuthenticatedClient("ROD", "alice", "CWB", "b" * 48,
                                                     agent["agent_id"])
    session_id = session_store.criar_sessao(client)
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [],
                       "query_string": b"", "session": {"ssw_session_id": session_id}})
    assert session_store.obter_client(request) is not None
    assert repo.revoke_agent(agent["agent_id"])
    assert session_store.obter_client(request) is None
    assert not repo.load_web_remote_session(session_id)
