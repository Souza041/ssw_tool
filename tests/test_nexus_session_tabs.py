"""Uma sessão Nexus remota deve sobreviver a outra aba ou outro worker."""

import sqlite3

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


def test_existing_sqlite_migrates_sessions_and_event_time_without_losing_agents(tmp_path):
    path = tmp_path / "existing.sqlite3"
    repo = LocalAgentRepository(path)
    code = repo.create_pairing(identity_key="rod/alice", tasks=frozenset({"system.ping"}),
                               created_by="test", ttl_seconds=120)
    agent = repo.redeem_pairing(code=code, machine_name="alice-pc")
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE nexus_web_remote_sessions")
        db.execute("ALTER TABLE local_agent_logs DROP COLUMN event_at")
    from modules.local_agent import repository as repository_module
    repository_module._initialized_databases.pop(path.absolute(), None)  # Reinício do backend.
    upgraded = LocalAgentRepository(path)
    assert upgraded.authenticate_dynamic_agent(agent_id=agent["agent_id"], token=agent["token"])
    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(local_agent_logs)")}
    assert "event_at" in columns
    from modules.local_agent.routes import LogEntry
    assert LogEntry(message="agente antigo").event_at is None
    upgraded.save_web_remote_session("session-a", dominio="ROD", usuario="alice",
                                     unidade="CWB", agent_id=agent["agent_id"],
                                     session_binding="a" * 48, ttl_seconds=3600)
    assert upgraded.load_web_remote_session("session-a")["usuario"] == "alice"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE nexus_web_remote_sessions SET expires_at=?", ("2000-01-01T00:00:00+00:00",))
    assert upgraded.load_web_remote_session("session-a") is None


def test_remote_sessions_are_isolated_and_expire_after_backend_restart(tmp_path, monkeypatch):
    path = tmp_path / "sessions.sqlite3"
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_DB", str(path))
    repo = LocalAgentRepository(path)
    agents = {}
    for user in ("alice", "bob"):
        code = repo.create_pairing(identity_key=f"rod/{user}", tasks=frozenset({"system.ping"}),
                                   created_by="test", ttl_seconds=120)
        agents[user] = repo.redeem_pairing(code=code, machine_name=f"{user}-pc")
    ids = {}
    for user in agents:
        ids[user] = session_store.criar_sessao(session_store.RemoteAuthenticatedClient(
            "ROD", user, "CWB", user * 12, agents[user]["agent_id"],
        ))
    session_store.CLIENTS.clear()
    session_store.SESSOES_CRIADAS_EM.clear()

    def request(user):
        return Request({"type": "http", "method": "GET", "path": "/", "headers": [],
                        "query_string": b"", "session": {"ssw_session_id": ids[user]}})

    alice, bob = request("alice"), request("bob")
    assert session_store.obter_client(alice).usuario == "alice"
    assert session_store.obter_client(bob).usuario == "bob"
    session_store.remover_sessao(alice)
    assert session_store.obter_client(bob).usuario == "bob"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE nexus_web_remote_sessions SET expires_at=?", ("2000-01-01T00:00:00+00:00",))
    assert session_store.obter_client(bob) is None
