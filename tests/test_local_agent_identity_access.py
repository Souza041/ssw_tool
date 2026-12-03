import base64
import hashlib
import secrets

import pytest

from modules.local_agent.repository import LocalAgentRepository


PASSWORD = "Synthetic-Nexus-Password-123!"


def authorize(repo, identity="rod/alice", password=PASSWORD):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    request_id = repo.start_nexus_login(challenge=challenge,
        callback_url="http://127.0.0.1:24567/callback", machine_name="test-pc", source="127.0.0.1")
    callback, code = repo.authorize_nexus_login(request_id=request_id, identity_key=identity,
                                                password=password, source="127.0.0.1")
    assert callback == "http://127.0.0.1:24567/callback"
    return request_id, code, verifier


def test_two_sessions_share_identity_permissions_and_replay_is_rejected(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task="system.ping",
                                    grant=True, ceiling=frozenset({"system.ping"}))
    devices = []
    for _ in range(2):
        request_id, code, verifier = authorize(repo)
        with pytest.raises(PermissionError):
            repo.consume_nexus_login(request_id=request_id, code=code, verifier="x" * 64)
        device = repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
        devices.append(device)
        with pytest.raises(PermissionError):
            repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
    assert devices[0]["agent_id"] != devices[1]["agent_id"]
    assert len(repo.bound_agents(dominio="rod", usuario="alice")) == 2
    assert repo.bound_agent(dominio="rod", usuario="alice") is None
    assert all(repo.authenticate_dynamic_agent(agent_id=d["agent_id"], token=d["token"])
               == frozenset({"system.ping"}) for d in devices)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task="system.ping",
                                    grant=False, ceiling=frozenset({"system.ping"}))
    assert all(repo.authenticate_dynamic_agent(agent_id=d["agent_id"], token=d["token"])
               == frozenset() for d in devices)


def test_identity_permissions_work_when_legacy_pairing_is_disabled(monkeypatch):
    from types import SimpleNamespace
    from modules.local_agent.delegation import individual_permission_ceiling

    settings = SimpleNamespace(pairing_enabled=False, allowed_tasks=frozenset({"system.ping"}),
                               paired_tasks=frozenset({"system.ping"}))
    monkeypatch.setenv("NEXUS_AGENT_IDENTITY_ENABLED", "true")
    assert individual_permission_ceiling(settings) == frozenset({"system.ping"})
    monkeypatch.setenv("NEXUS_AGENT_IDENTITY_ENABLED", "false")
    assert individual_permission_ceiling(settings) == frozenset()


def test_private_server_environment_accepts_identity_flag(tmp_path, monkeypatch):
    import os
    from modules.local_agent.private_env import load_private_environment

    env_file = tmp_path / "local-agent.env"
    env_file.write_text("NEXUS_AGENT_IDENTITY_ENABLED=true\n", encoding="utf-8")
    env_file.chmod(0o600)
    monkeypatch.setenv("NEXUS_AGENT_IDENTITY_ENABLED", "false")
    load_private_environment(env_file)
    assert os.environ["NEXUS_AGENT_IDENTITY_ENABLED"] == "true"


def test_forged_identity_and_disabled_account_cannot_register(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    with pytest.raises(PermissionError):
        authorize(repo, identity="rod/bob")
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM local_agent_login_audit WHERE succeeded=0").fetchone()[0] == 1
    request_id, code, verifier = authorize(repo)
    device = repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
    assert repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    assert repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=device["token"]) is None
    assert repo.bound_agents(dominio="rod", usuario="alice") == []


@pytest.mark.parametrize("callback", ["https://evil.example/callback", "http://localhost:24567/callback",
                                      "http://127.0.0.1:24567/other", "http://127.0.0.1:24567/callback?x=1"])
def test_login_rejects_external_callbacks(tmp_path, callback):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    with pytest.raises(ValueError):
        repo.start_nexus_login(challenge="a" * 43, callback_url=callback,
                               machine_name="pc", source="127.0.0.1")


def test_legacy_migration_intersects_divergent_grants_without_changing_tokens(tmp_path):
    import json
    from modules.local_agent.repository import utc_now, utc_text
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    code = repo.create_pairing(identity_key="rod/alice",
        tasks=frozenset({"system.ping", "ssw.op001.nfd"}), created_by="admin", ttl_seconds=600)
    first = repo.redeem_pairing(code=code, machine_name="old-pc")
    token_hash = hashlib.sha256(first["token"].encode()).hexdigest()
    legacy_job = repo.enqueue(task="system.ping", payload={}, target_agent_id=first["agent_id"],
                              paired_ceiling=frozenset({"system.ping", "ssw.op001.nfd"}))
    with repo._transaction(immediate=True) as db:
        db.execute("""
            INSERT INTO local_agent_credentials (agent_id,token_hash,tasks_json,machine_name,created_at)
            VALUES (?,?,?,?,?)
        """, ("second-pc", hashlib.sha256(b"second-token").hexdigest(),
              '["system.ping"]', "second", utc_text(utc_now())))
        db.execute("""
            INSERT INTO local_agent_identity_agents (identity_key,agent_id,created_at)
            VALUES (?,?,?)
        """, ("rod/alice", "second-pc", utc_text(utc_now())))
        db.execute("DELETE FROM local_agent_identity_permissions WHERE identity_key='rod/alice'")
        repo._migrate_identity_permissions(db)
        repo._migrate_identity_permissions(db)
        grants = json.loads(db.execute("""
            SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key='rod/alice'
        """).fetchone()[0])
        preserved_hash = db.execute("""
            SELECT token_hash FROM local_agent_credentials WHERE agent_id=?
        """, (first["agent_id"],)).fetchone()[0]
        conflicts = db.execute("SELECT COUNT(*) FROM local_agent_permission_migration_conflicts").fetchone()[0]
    assert grants == ["system.ping"]
    assert preserved_hash == token_hash
    assert conflicts == 1
    assert repo.get_job(legacy_job)["id"] == legacy_job
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first["token"]) == frozenset({"system.ping"})


def test_disabled_account_blocks_new_claim_but_existing_lease_can_finish(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task="system.ping",
                                    grant=True, ceiling=frozenset({"system.ping"}))
    request_id, code, verifier = authorize(repo)
    device = repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
    job_id = repo.enqueue(task="system.ping", payload={}, target_agent_id=device["agent_id"],
                          paired_ceiling=frozenset({"system.ping"}))
    claimed = repo.poll(agent_id=device["agent_id"], capabilities={"system.ping"},
                        lease_seconds=120, paired_ceiling=frozenset({"system.ping"}))
    lease = claimed["job"]["lease_token"]
    assert claimed["job"]["id"] == job_id
    repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    assert not repo.agent_access_active(device["agent_id"])
    assert repo.authenticate_existing_lease(agent_id=device["agent_id"], token=device["token"],
                                             job_id=job_id, lease_token=lease)
    with pytest.raises(RuntimeError, match="tarefa"):
        repo.logout_dynamic_agent(device["agent_id"])
    repo.heartbeat(job_id=job_id, agent_id=device["agent_id"], lease_token=lease, lease_seconds=120)
    assert repo.complete(job_id=job_id, agent_id=device["agent_id"], lease_token=lease,
                         succeeded=True, result={}) == "SUCCEEDED"
    assert repo.logout_dynamic_agent(device["agent_id"])


def test_disabled_agent_route_accepts_only_its_existing_lease(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from modules.local_agent import routes

    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task="system.ping",
                                    grant=True, ceiling=frozenset({"system.ping"}))
    request_id, code, verifier = authorize(repo)
    device = repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
    job_id = repo.enqueue(task="system.ping", payload={}, target_agent_id=device["agent_id"],
                          paired_ceiling=frozenset({"system.ping"}))
    lease = repo.poll(agent_id=device["agent_id"], capabilities={"system.ping"},
                      lease_seconds=120, paired_ceiling=frozenset({"system.ping"}))["job"]["lease_token"]
    monkeypatch.setattr(routes, "_settings", lambda: SimpleNamespace(tokens={}))
    monkeypatch.setattr(routes, "_repository", lambda _: repo)
    repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    _, _, agent_id, tasks = routes._lease_agent_context(
        device["agent_id"], f"Bearer {device['token']}", job_id, lease)
    assert agent_id == device["agent_id"] and tasks == frozenset()
    with pytest.raises(HTTPException) as rejected:
        routes._lease_agent_context(device["agent_id"], f"Bearer {device['token']}", job_id, "wrong")
    assert rejected.value.status_code == 403


def test_browser_login_http_requires_real_account_and_one_use_code(tmp_path, monkeypatch):
    import re
    from urllib.parse import parse_qs, urlsplit
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware
    from modules.local_agent import routes

    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    monkeypatch.setenv("NEXUS_AGENT_IDENTITY_ENABLED", "true")
    monkeypatch.setattr(routes, "_settings", lambda: object())
    monkeypatch.setattr(routes, "_repository", lambda _: repo)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-secret")
    app.include_router(routes.router)
    client = TestClient(app)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    started = client.post("/api/local-agent/v1/login/start", json={
        "challenge": challenge, "callback_url": "http://127.0.0.1:24567/callback", "machine_name": "pc"})
    assert started.status_code == 201
    request_id = started.json()["request_id"]
    page = client.get(started.json()["browser_url"])
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    bad = client.post("/agent-login", data={"request_id": request_id, "identity": "rod/alice",
                "password": "wrong-password", "csrf": csrf}, follow_redirects=False)
    assert bad.status_code == 401
    page = client.get(started.json()["browser_url"])
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    accepted = client.post("/agent-login", data={"request_id": request_id, "identity": "rod/alice",
                "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
    assert accepted.status_code == 303
    callback = urlsplit(accepted.headers["location"])
    assert callback.hostname == "127.0.0.1"
    code = parse_qs(callback.query)["code"][0]
    exchanged = client.post("/api/local-agent/v1/login/exchange", json={
        "request_id": request_id, "code": code, "verifier": verifier})
    assert exchanged.status_code == 201
    assert exchanged.json()["identity"] == "rod/alice"
    assert PASSWORD not in exchanged.text
    replay = client.post("/api/local-agent/v1/login/exchange", json={
        "request_id": request_id, "code": code, "verifier": verifier})
    assert replay.status_code == 401


def test_explicit_target_claims_once_with_two_devices(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task="system.ping",
                                    grant=True, ceiling=frozenset({"system.ping"}))
    devices = []
    for _ in range(2):
        request_id, code, verifier = authorize(repo)
        devices.append(repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier))
    target = devices[1]["agent_id"]
    job_id = repo.enqueue(task="system.ping", payload={}, target_agent_id=target,
                          paired_ceiling=frozenset({"system.ping"}))
    first = repo.poll(agent_id=devices[0]["agent_id"], capabilities={"system.ping"},
                      lease_seconds=120, paired_ceiling=frozenset({"system.ping"}))
    second = repo.poll(agent_id=target, capabilities={"system.ping"},
                       lease_seconds=120, paired_ceiling=frozenset({"system.ping"}))
    assert first["job"] is None
    assert second["job"]["id"] == job_id
    assert repo.poll(agent_id=target, capabilities={"system.ping"},
                     lease_seconds=120, paired_ceiling=frozenset({"system.ping"}))["job"] is None


def test_desktop_config_accepts_nexus_identity_without_plain_password(tmp_path):
    from modules.local_agent.windows_credentials import save_config, load_config
    config = {"server_url": "https://nexus.invalid", "agent_id": "windows-test",
              "token_dpapi": "synthetic-encrypted-token", "tasks": [],
              "identity": "rod/alice", "expires_at": "2030-01-01T00:00:00+00:00"}
    path = tmp_path / "config.json"
    save_config(path, config)
    assert load_config(path) == config
    assert PASSWORD not in path.read_text(encoding="utf-8")


def test_disabled_identity_invalidates_existing_web_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from web import session_store
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.provision_nexus_account(identity_key="rod/alice", password=PASSWORD)
    request_id, code, verifier = authorize(repo)
    device = repo.consume_nexus_login(request_id=request_id, code=code, verifier=verifier)
    monkeypatch.setenv("NEXUS_AGENT_IDENTITY_ENABLED", "true")
    monkeypatch.setenv("NEXUS_LOCAL_AGENT_DB", str(repo.database_path))
    client = session_store.RemoteAuthenticatedClient(
        dominio="ROD", usuario="alice", unidade="CWB",
        session_binding="synthetic-binding", agent_id=device["agent_id"])
    client.close = lambda: None
    session_id = session_store.criar_sessao(client)
    request = SimpleNamespace(session={"ssw_session_id": session_id})
    try:
        assert session_store.obter_client(request) is client
        repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
        assert session_store.obter_client(request) is None
        assert request.session == {}
    finally:
        session_store.CLIENTS.pop(session_id, None)
        session_store.SESSOES_CRIADAS_EM.pop(session_id, None)
