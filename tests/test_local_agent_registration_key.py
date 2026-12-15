"""Cadastro automático: chave comprova autorização do dispositivo; SSW vincula usuário."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from types import SimpleNamespace

from modules.local_agent.repository import BootstrapRateLimitError, LocalAgentRepository


def test_registration_is_provisional_until_ssw_identity_is_confirmed(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    key = repo.rotate_registration_key(actor="rod/admin")
    with repo._connect() as db:
        assert key not in str(db.execute("SELECT * FROM local_agent_registration_key").fetchone())
    device = repo.register_device(key=key, machine_name="home-pc", source="home")
    agent_id, token = device["agent_id"], device["token"]
    assert repo.provisional_agent(agent_id=agent_id, token=token)
    assert repo.authenticate_dynamic_agent(agent_id=agent_id, token=token) is None
    assert repo.bound_agents(dominio="rod", usuario="alice") == []
    with pytest.raises(PermissionError):
        repo.bind_provisional_agent(agent_id=agent_id, token_identity="externo/alice",
                                    ceiling=frozenset({"system.ping"}))
    assert repo.bind_provisional_agent(agent_id=agent_id, token_identity="rod/alice",
                                       ceiling=frozenset({"system.ping", "ssw.op001.nfd"}))
    assert not repo.provisional_agent(agent_id=agent_id, token=token)
    assert repo.authenticate_dynamic_agent(agent_id=agent_id, token=token) == frozenset(
        {"system.ping", "ssw.op001.nfd"})
    assert repo.bound_agents(dominio="rod", usuario="alice") == [agent_id]


def test_rotation_preserves_devices_and_existing_restrictions(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    old_key = repo.rotate_registration_key(actor="admin")
    first = repo.register_device(key=old_key, machine_name="pc-one", source="office")
    repo.bind_provisional_agent(agent_id=first["agent_id"], token_identity="rod/alice",
                                ceiling=frozenset({"system.ping"}))
    new_key = repo.rotate_registration_key(actor="admin")
    with pytest.raises(PermissionError):
        repo.register_device(key=old_key, machine_name="pc-two", source="office")
    second = repo.register_device(key=new_key, machine_name="pc-two", source="other")
    repo.bind_provisional_agent(agent_id=second["agent_id"], token_identity="rod/alice",
                                ceiling=frozenset({"system.ping", "ssw.op001.nfd"}))
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first["token"]) == frozenset({"system.ping"})
    assert repo.authenticate_dynamic_agent(agent_id=second["agent_id"], token=second["token"]) == frozenset({"system.ping"})
    assert repo.revoke_agent(first["agent_id"])
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first["token"]) is None
    assert repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    assert repo.authenticate_dynamic_agent(agent_id=second["agent_id"], token=second["token"]) is None
    third = repo.register_device(key=new_key, machine_name="pc-three", source="other")
    with pytest.raises(PermissionError):
        repo.bind_provisional_agent(agent_id=third["agent_id"], token_identity="rod/alice",
                                    ceiling=frozenset({"system.ping"}))


def test_wrong_key_is_counted_and_rate_limited(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    repo.rotate_registration_key(actor="admin")
    for _ in range(5):
        with pytest.raises(PermissionError):
            repo.register_device(key="x" * 48, machine_name="pc", source="abusive")
    with pytest.raises(BootstrapRateLimitError):
        repo.register_device(key="y" * 48, machine_name="pc", source="abusive")
    with repo._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM local_agent_registration_attempts WHERE source='abusive'").fetchone()[0] == 5


def test_registration_api_cannot_claim_operations_before_ssw_binding(tmp_path, monkeypatch):
    from modules.local_agent import routes

    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    key = repo.rotate_registration_key(actor="admin")
    settings = SimpleNamespace(pairing_enabled=True, remote_auth_enabled=True, tokens={},
                               remote_auth_bindings={}, remote_auth_agent_id="",
                               allowed_tasks=frozenset({"system.ping"}),
                               paired_tasks=frozenset({"system.ping"}))
    monkeypatch.setattr(routes, "_settings", lambda: settings)
    monkeypatch.setattr(routes, "_repository", lambda _: repo)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    issued = client.post("/api/local-agent/v1/register-device",
                         json={"key": key, "machine_name": "home-pc"})
    assert issued.status_code == 201 and issued.headers["cache-control"] == "no-store"
    device = issued.json()
    assert key not in issued.text and "key" not in device
    headers = {"Authorization": "Bearer " + device["token"], "X-Nexus-Agent-Id": device["agent_id"]}
    assert client.post("/api/local-agent/v1/claim", headers=headers,
                       json={"capabilities": ["system.ping"]}).status_code == 401
    assert client.post("/api/local-agent/v1/remote-auth/claim", headers=headers).status_code == 200
    assert repo.agent_online(device["agent_id"], offline_seconds=30)
    assert client.post("/api/local-agent/v1/register-device",
                       json={"key": "x" * 48, "machine_name": "attacker"}).status_code == 401
    assert client.post("/api/local-agent/v1/enrollment",
                       json={"usuario": "alice", "machine_name": "old", "token": "t" * 64}).status_code == 410


def test_portal_login_binds_only_confirmed_rod_identity(tmp_path, monkeypatch):
    from modules.local_agent import config, delegation, remote_auth
    from web import routes as web_routes

    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    key = repo.rotate_registration_key(actor="admin")
    device = repo.register_device(key=key, machine_name="home-pc", source="home")
    repo.touch_provisional_agent(device["agent_id"])
    settings = SimpleNamespace(database_path=repo.database_path, max_payload_bytes=65536,
                               max_result_bytes=65536, max_log_bytes=4096,
                               agent_offline_seconds=30, remote_auth_request_ttl_seconds=960,
                               remote_auth_per_minute=5, remote_auth_max_pending=50,
                               remote_auth_timeout_seconds=960)
    monkeypatch.setattr(config, "load_server_settings", lambda: settings)
    monkeypatch.setattr(delegation, "individual_permission_ceiling",
                        lambda _: frozenset({"system.ping", "ssw.op001.nfd"}))
    monkeypatch.setattr(web_routes, "_remote_auth_enabled", lambda: True)
    monkeypatch.setattr(web_routes, "remover_sessao", lambda _: None)
    monkeypatch.setattr(web_routes, "criar_sessao", lambda _: "web-session")
    monkeypatch.setattr(web_routes, "usuario_pode_observar", lambda _: False)
    monkeypatch.setattr(remote_auth.broker, "create", lambda *_args, **_kw: "request")
    monkeypatch.setattr(remote_auth.broker, "wait_and_consume", lambda *_args, **kw:
                        remote_auth.RemoteAuthResult(True, "ROD", "alice", "CWB", kw["session_binding"],
                                                     device["agent_id"]))

    request = SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": "b" * 48},
                              url=SimpleNamespace(path="/login"))
    result = web_routes.login_run(request, dominio="ROD", usuario="alice", unidade="CWB",
                                  agent_id=device["agent_id"], login_csrf="csrf", cpf="", senha="")
    assert result.status_code == 303, getattr(result, "context", {}).get("error")
    assert request.session["ssw_session_id"] == "web-session"
    assert repo.bound_agents(dominio="rod", usuario="alice") == [device["agent_id"]]
    assert repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=device["token"]) == frozenset(
        {"system.ping", "ssw.op001.nfd"})

    external = repo.register_device(key=key, machine_name="other-pc", source="other")
    repo.touch_provisional_agent(external["agent_id"])
    denied = web_routes.login_run(SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": "c" * 48},
                                                  url=SimpleNamespace(path="/login")),
                                  dominio="OTHER", usuario="alice", unidade="CWB",
                                  agent_id=external["agent_id"], login_csrf="csrf", cpf="", senha="")
    assert denied.status_code != 303
    assert repo.provisional_agent(agent_id=external["agent_id"], token=external["token"])
