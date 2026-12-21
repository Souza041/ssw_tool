"""Regression coverage for SSW pairing and centralized identity permissions."""
import hashlib
import json
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.local_agent.repository import LocalAgentRepository, utc_now, utc_text
from modules.local_agent.config import OP380_AUTHORIZE, OP380_TASK, OP380_WRITE


def enrolled(repo, user="alice", machine="pc"):
    token = secrets.token_urlsafe(48)
    ref = repo.request_enrollment(usuario=user, machine_name=machine, token=token, source="test")
    repo.decide_enrollment(ref, approve=True, actor="ssw-admin")
    result = repo.collect_enrollment(ref, token=token, tasks=frozenset({"system.ping"}))
    return result, token, ref


def test_declared_identity_cannot_bypass_admin_decision(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    token = secrets.token_urlsafe(48)
    ref = repo.request_enrollment(usuario="alice", machine_name="pc", token=token, source="test")
    assert repo.collect_enrollment(ref, token=token, tasks=frozenset({"system.ping"}))["state"] == "PENDING"
    assert repo.bound_agents(dominio="rod", usuario="alice") == []
    with pytest.raises(LookupError):
        repo.collect_enrollment(ref, token=secrets.token_urlsafe(48), tasks=frozenset({"system.ping"}))
    repo.decide_enrollment(ref, approve=False, actor="ssw-admin")
    assert repo.collect_enrollment(ref, token=token, tasks=frozenset({"system.ping"}))["state"] == "REJECTED"


def test_multiple_approved_computers_share_grants_and_revocation(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    first, first_token, _ = enrolled(repo, machine="pc-one")
    second, second_token, _ = enrolled(repo, machine="pc-two")
    assert first["agent_id"] != second["agent_id"]
    assert len(repo.bound_agents(dominio="rod", usuario="alice")) == 2
    assert repo.bound_agent(dominio="rod", usuario="alice") is None
    ceiling = frozenset({"system.ping", "ssw.op001.nfd"})
    assert repo.change_identity_permission(identity_key="rod/alice", actor="admin",
                                           task="ssw.op001.nfd", grant=True, ceiling=ceiling)
    for device, token in ((first, first_token), (second, second_token)):
        assert repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token) == ceiling
    assert repo.revoke_agent(first["agent_id"])
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first_token) is None
    assert repo.authenticate_dynamic_agent(agent_id=second["agent_id"], token=second_token) == ceiling


def test_financial_write_is_never_auto_granted_by_operational_profile(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    device, token, _ = enrolled(repo)
    ceiling = frozenset({"system.ping", OP380_TASK, OP380_AUTHORIZE, OP380_WRITE})
    # Um escopo reservado em credenciais legadas não é uma concessão auditada.
    with repo._transaction(immediate=True) as db:
        stale = json.dumps(["system.ping", OP380_WRITE])
        db.execute("UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id=?",
                   (stale, device["agent_id"]))
        db.execute("UPDATE local_agent_identity_permissions SET tasks_json=? WHERE identity_key=?",
                   (stale, "rod/alice"))
    repo.sync_operational_profile(device["agent_id"], ceiling)
    grants = repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token)
    assert {OP380_TASK, OP380_AUTHORIZE} <= grants
    assert OP380_WRITE not in grants
    assert repo.change_identity_permission(identity_key="rod/alice", actor="admin",
                                           task=OP380_WRITE, grant=True, ceiling=ceiling)
    repo.sync_operational_profile(device["agent_id"], ceiling)
    assert OP380_WRITE in repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token)
    assert repo.change_identity_permission(identity_key="rod/alice", actor="admin",
                                           task=OP380_WRITE, grant=False, ceiling=ceiling)
    repo.sync_operational_profile(device["agent_id"], ceiling)
    assert OP380_WRITE not in repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token)


def test_pairing_code_adds_device_without_expanding_existing_policy(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    first, first_token, _ = enrolled(repo)
    code = repo.create_pairing(identity_key="rod/alice", created_by="admin", ttl_seconds=600,
                               tasks=frozenset({"system.ping", "ssw.op001.nfd"}))
    second = repo.redeem_pairing(code=code, machine_name="pc-two")
    assert second["tasks"] == ["system.ping"]
    assert len(repo.bound_agents(dominio="rod", usuario="alice")) == 2
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first_token) == frozenset({"system.ping"})
    with pytest.raises(LookupError):
        repo.redeem_pairing(code=code, machine_name="replay")


def test_legacy_migration_intersects_grants_and_keeps_tokens_and_jobs(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    code = repo.create_pairing(identity_key="rod/alice", created_by="admin", ttl_seconds=600,
                               tasks=frozenset({"system.ping", "ssw.op001.nfd"}))
    first = repo.redeem_pairing(code=code, machine_name="old-pc")
    job = repo.enqueue(task="system.ping", payload={}, target_agent_id=first["agent_id"],
                       paired_ceiling=frozenset({"system.ping", "ssw.op001.nfd"}))
    with repo._transaction(immediate=True) as db:
        db.execute("INSERT INTO local_agent_credentials (agent_id,token_hash,tasks_json,machine_name,created_at) VALUES (?,?,?,?,?)",
                   ("second-pc", hashlib.sha256(b"second-token").hexdigest(), '["system.ping"]', "second", utc_text(utc_now())))
        db.execute("INSERT INTO local_agent_identity_agents (identity_key,agent_id,created_at) VALUES (?,?,?)",
                   ("rod/alice", "second-pc", utc_text(utc_now())))
        db.execute("DELETE FROM local_agent_identity_permissions WHERE identity_key='rod/alice'")
        repo._migrate_identity_permissions(db)
        repo._migrate_identity_permissions(db)
        policy = db.execute("SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key='rod/alice'").fetchone()[0]
        conflicts = db.execute("SELECT COUNT(*) FROM local_agent_permission_migration_conflicts").fetchone()[0]
    assert json.loads(policy) == ["system.ping"]
    assert conflicts == 1
    assert repo.get_job(job)["id"] == job
    assert repo.authenticate_dynamic_agent(agent_id=first["agent_id"], token=first["token"]) == frozenset({"system.ping"})


def test_explicit_target_does_not_duplicate_job(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    first, _, _ = enrolled(repo, machine="pc-one")
    second, _, _ = enrolled(repo, machine="pc-two")
    job = repo.enqueue(task="system.ping", payload={}, target_agent_id=second["agent_id"],
                       paired_ceiling=frozenset({"system.ping"}))
    assert repo.poll(agent_id=first["agent_id"], capabilities={"system.ping"}, lease_seconds=120,
                     paired_ceiling=frozenset({"system.ping"}))["job"] is None
    assert repo.poll(agent_id=second["agent_id"], capabilities={"system.ping"}, lease_seconds=120,
                     paired_ceiling=frozenset({"system.ping"}))["job"]["id"] == job


def test_existing_lease_can_complete_after_revocation(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    device, token, _ = enrolled(repo)
    job = repo.enqueue(task="system.ping", payload={}, target_agent_id=device["agent_id"],
                       paired_ceiling=frozenset({"system.ping"}))
    lease = repo.poll(agent_id=device["agent_id"], capabilities={"system.ping"}, lease_seconds=120,
                      paired_ceiling=frozenset({"system.ping"}))["job"]["lease_token"]
    repo.revoke_agent(device["agent_id"])
    assert repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token) is None
    assert repo.authenticate_existing_lease(agent_id=device["agent_id"], token=token,
                                            job_id=job, lease_token=lease)
    assert repo.complete(job_id=job, agent_id=device["agent_id"], lease_token=lease,
                         succeeded=True, result={}) == "SUCCEEDED"


def test_second_password_login_endpoints_are_absent():
    from modules.local_agent import routes
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    assert client.get("/agent-login").status_code == 404
    assert client.post("/api/local-agent/v1/login/start", json={}).status_code == 404
    assert client.post("/api/local-agent/v1/login/exchange", json={}).status_code == 404


def test_private_production_config_loads_synthetic_pairing(tmp_path, monkeypatch):
    from modules.local_agent.private_env import load_private_environment
    from modules.local_agent.config import load_server_settings
    env = tmp_path / "local-agent.env"
    db = tmp_path / "agent.sqlite3"
    env.write_text(f"NEXUS_LOCAL_AGENT_ENABLED=true\nNEXUS_LOCAL_AGENT_PAIRING_ENABLED=true\n"
                   f"NEXUS_LOCAL_AGENT_DB={db}\nNEXUS_LOCAL_AGENT_TOKENS_JSON={{}}\n"
                   "NEXUS_LOCAL_AGENT_AGENT_TASKS_JSON={}\n"
                   "NEXUS_LOCAL_AGENT_PAIRED_TASKS=system.ping\n"
                   "NEXUS_SSW_REMOTE_AUTH_ENABLED=true\n", encoding="utf-8")
    env.chmod(0o600)
    for key in ("NEXUS_LOCAL_AGENT_ENABLED", "NEXUS_LOCAL_AGENT_PAIRING_ENABLED",
                "NEXUS_LOCAL_AGENT_DB", "NEXUS_LOCAL_AGENT_TOKENS_JSON",
                "NEXUS_LOCAL_AGENT_AGENT_TASKS_JSON", "NEXUS_LOCAL_AGENT_PAIRED_TASKS",
                "NEXUS_SSW_REMOTE_AUTH_ENABLED",
                "NEXUS_AGENT_IDENTITY_ENABLED"):
        monkeypatch.setenv(key, "false")
    load_private_environment(env)
    settings = load_server_settings()
    assert settings.database_path == db
    assert settings.pairing_enabled and settings.remote_auth_enabled


def test_unaudited_financial_scope_is_ineffective_even_before_profile_sync(tmp_path):
    """Credenciais com o escopo financeiro sem grant auditado não gravam, mesmo sem sincronização."""
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    device, token, _ = enrolled(repo)
    ceiling = frozenset({"system.ping", OP380_TASK, OP380_AUTHORIZE, OP380_WRITE})
    stale = json.dumps(sorted(ceiling))
    with repo._transaction(immediate=True) as db:
        db.execute("UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id=?", (stale, device["agent_id"]))
        db.execute("UPDATE local_agent_identity_permissions SET tasks_json=? WHERE identity_key=?",
                   (stale, "rod/alice"))
    state = repo.permission_state(device["agent_id"], ceiling)
    assert {OP380_TASK, OP380_AUTHORIZE} <= state["permissions"]
    assert OP380_WRITE not in state["permissions"]
    assert OP380_WRITE not in repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=token)
    with pytest.raises(RuntimeError, match="permissão"):
        repo.enqueue(task=OP380_WRITE, payload={}, max_attempts=1, target_agent_id=device["agent_id"],
                     paired_ceiling=ceiling)
    assert repo.change_identity_permission(identity_key="rod/alice", actor="admin",
                                           task=OP380_WRITE, grant=True, ceiling=ceiling)
    assert OP380_WRITE in repo.permission_state(device["agent_id"], ceiling)["permissions"]
    assert repo.change_identity_permission(identity_key="rod/alice", actor="admin",
                                           task=OP380_WRITE, grant=False, ceiling=ceiling)
    assert OP380_WRITE not in repo.permission_state(device["agent_id"], ceiling)["permissions"]


def test_access_center_lists_only_effective_financial_permission(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    device, _, _ = enrolled(repo)
    ceiling = frozenset({"system.ping", OP380_TASK, OP380_WRITE})
    stale = json.dumps(sorted(ceiling))
    with repo._transaction(immediate=True) as db:
        db.execute("UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id=?", (stale, device["agent_id"]))
        db.execute("UPDATE local_agent_identity_permissions SET tasks_json=? WHERE identity_key=?",
                   (stale, "rod/alice"))

    def shown():
        user = next(u for u in repo.identity_access_overview() if u["identity_key"] == "rod/alice")
        agent = next(a for a in repo.enrollment_overview()[1] if a["agent_id"] == device["agent_id"])
        return OP380_WRITE in user["permissions"], OP380_WRITE in json.loads(agent["tasks_json"])

    assert shown() == (False, False)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task=OP380_WRITE,
                                    grant=True, ceiling=ceiling)
    assert shown() == (True, True)
    repo.change_identity_permission(identity_key="rod/alice", actor="admin", task=OP380_WRITE,
                                    grant=False, ceiling=ceiling)
    assert shown() == (False, False)
