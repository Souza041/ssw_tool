"""Fluxo completo de autenticação remota: portal -> broker -> API do agente -> executor Windows.

Cobre o primeiro acesso de um dispositivo provisório e um dispositivo já pareado,
exercitando as rotas reais de claim/complete, a prova HMAC e o vínculo pós-login.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.local_agent.remote_auth import WindowsRemoteAuthExecutor, response_proof
from modules.local_agent.repository import LocalAgentRepository

CEILING = frozenset({"system.ping", "ssw.op001.nfd", "ssw.session.close"})


class _HttpAgentClient:
    """Cliente mínimo equivalente ao AgentClient, falando com a API real via TestClient."""

    def __init__(self, http: TestClient, agent_id: str, token: str) -> None:
        self.http, self.agent_id, self.token = http, agent_id, token
        self.headers = {"Authorization": "Bearer " + token, "X-Nexus-Agent-Id": agent_id}
        self.completions: list[dict] = []

    def remote_auth_claim(self):
        response = self.http.post("/api/local-agent/v1/remote-auth/claim", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def remote_auth_complete(self, *, request_id, lease_token, challenge, identity_fingerprint, accepted):
        proof = response_proof(self.token, request_id=request_id, challenge=challenge,
                               identity=identity_fingerprint, agent_id=self.agent_id, accepted=accepted)
        response = self.http.post("/api/local-agent/v1/remote-auth/complete", headers=self.headers, json={
            "request_id": request_id, "lease_token": lease_token, "accepted": accepted,
            "identity_fingerprint": identity_fingerprint, "proof": proof,
        })
        self.completions.append({"accepted": accepted, "status": response.status_code})
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def flow(tmp_path, monkeypatch):
    from modules.local_agent import config, delegation, remote_auth
    from modules.local_agent import routes as agent_routes
    from web import routes as web_routes

    remote_auth.broker.reset()
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    settings = SimpleNamespace(
        database_path=repo.database_path, max_payload_bytes=262144, max_result_bytes=262144,
        max_log_bytes=4096, agent_offline_seconds=60, remote_auth_request_ttl_seconds=30,
        remote_auth_per_minute=5, remote_auth_max_pending=50, remote_auth_timeout_seconds=10,
        remote_auth_enabled=True, pairing_enabled=True, tokens={}, remote_auth_bindings={},
        remote_auth_agent_id="", allowed_tasks=CEILING, paired_tasks=CEILING, lease_seconds=60,
    )
    monkeypatch.setattr(config, "load_server_settings", lambda: settings)
    monkeypatch.setattr(delegation, "individual_permission_ceiling", lambda _: CEILING)
    monkeypatch.setattr(agent_routes, "_settings", lambda: settings)
    monkeypatch.setattr(agent_routes, "_repository", lambda _: repo)
    monkeypatch.setattr(web_routes, "_remote_auth_enabled", lambda: True)
    monkeypatch.setattr(web_routes, "remover_sessao", lambda _: None)
    monkeypatch.setattr(web_routes, "criar_sessao", lambda _: "web-session")
    monkeypatch.setattr(web_routes, "usuario_pode_observar", lambda _: False)
    opened: list[dict] = []

    class FakeSSWClient:
        def __init__(self, **kwargs):
            opened.append(kwargs)
            self.kwargs = kwargs

        def login(self):
            return None

        def open_menu(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr("ssw.client.SSWClient", FakeSSWClient)
    app = FastAPI()
    app.include_router(agent_routes.router)
    yield SimpleNamespace(repo=repo, http=TestClient(app), web=web_routes, opened=opened)
    remote_auth.broker.reset()


def _login(flow, agent, *, agent_id_field: str, dominio: str = "ROD", usuario: str = "alice"):
    """Executa o login do portal enquanto o executor do agente atende a solicitação."""
    request = SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": "b" * 48},
                              url=SimpleNamespace(path="/login"))
    outcome: dict = {}

    def portal():
        outcome["response"] = flow.web.login_run(
            request, dominio=dominio, usuario=usuario, unidade="CWB", agent_id=agent_id_field,
            login_csrf="csrf", cpf="", senha="")

    thread = threading.Thread(target=portal)
    thread.start()
    executor = WindowsRemoteAuthExecutor(agent)
    deadline = time.monotonic() + 10
    while thread.is_alive() and time.monotonic() < deadline:
        if not executor.run_once():
            time.sleep(0.02)
    thread.join(5)
    assert not thread.is_alive()
    response = outcome["response"]
    error = getattr(response, "context", {}).get("error") if response.status_code != 303 else None
    return request, response, error


def test_first_access_of_provisional_device_opens_chromium_and_binds(flow):
    key = flow.repo.rotate_registration_key(actor="rod/admin")
    device = flow.repo.register_device(key=key, machine_name="new-pc", source="office")
    agent = _HttpAgentClient(flow.http, device["agent_id"], device["token"])
    # O executor do agente registra presença pelo claim provisório antes do login.
    assert agent.remote_auth_claim() == {"request": None}

    request, response, error = _login(flow, agent, agent_id_field=device["agent_id"])

    assert error is None and response.status_code == 303
    assert flow.opened and flow.opened[0]["auth_mode"] == "browser"
    assert agent.completions == [{"accepted": True, "status": 200}]
    assert flow.repo.bound_agents(dominio="rod", usuario="alice") == [device["agent_id"]]
    assert flow.repo.authenticate_dynamic_agent(agent_id=device["agent_id"], token=device["token"]) == CEILING


def test_already_paired_device_opens_chromium_without_new_binding(flow):
    key = flow.repo.rotate_registration_key(actor="rod/admin")
    device = flow.repo.register_device(key=key, machine_name="paired-pc", source="office")
    assert flow.repo.bind_provisional_agent(agent_id=device["agent_id"], token_identity="rod/alice",
                                            ceiling=CEILING)
    agent = _HttpAgentClient(flow.http, device["agent_id"], device["token"])
    assert agent.remote_auth_claim() == {"request": None}
    # Dispositivo pareado registra presença pelo poll de jobs, como o executor real.
    polled = flow.http.post("/api/local-agent/v1/claim", headers=agent.headers,
                            json={"capabilities": sorted(CEILING), "agent_version": "0.2.21"})
    assert polled.status_code in {200, 204}, polled.text

    for agent_id_field in (device["agent_id"], ""):
        flow.opened.clear()
        agent.completions.clear()
        request, response, error = _login(flow, agent, agent_id_field=agent_id_field)
        assert error is None and response.status_code == 303
        assert len(flow.opened) == 1
        assert agent.completions == [{"accepted": True, "status": 200}]
    assert flow.repo.bound_agents(dominio="rod", usuario="alice") == [device["agent_id"]]
