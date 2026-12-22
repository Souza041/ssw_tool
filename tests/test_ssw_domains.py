"""Allowlist de domínios SSW e isolamento ROD/BTR."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from modules.local_agent import delegation, routes as agent_routes
from modules.local_agent.config import (
    CENTRAL_DOMAIN_TASKS, DOMAIN_AWARE_AGENT_TASKS, MANUAL_SSW_ROUTES, OP380_AUTHORIZE, OP380_WRITE,
)
from modules.local_agent.repository import LocalAgentRepository
from modules.op380_repository import BudgetRuns
from operations.op380 import expected_after_save, import_workbook
from ssw.domains import account_name, allowed_domains, client_domain, domain_allowed
from tests.test_local_agent_remote_auth_flow import CEILING, _HttpAgentClient, _login, flow  # noqa: F401
from tests.test_manual_ssw import FORM_DATA, nexus  # noqa: F401
from tests.test_op380 import grid, workbook
from web import admin_access, jobs, op380, session_store

BOTH = "ROD,BTR"
TASKS = frozenset({"system.ping", OP380_AUTHORIZE, OP380_WRITE})


@pytest.fixture(autouse=True)
def both_domains(monkeypatch):
    monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", BOTH)


def _agent(repo, identity, tasks=TASKS):
    code = repo.create_pairing(identity_key=identity, tasks=tasks, created_by="test", ttl_seconds=60)
    return repo.redeem_pairing(code=code, machine_name="pc")


# --- allowlist -------------------------------------------------------------------------------

def test_allowlist_defaults_to_rod_and_rejects_invalid(monkeypatch):
    assert allowed_domains() == ("ROD", "BTR") and domain_allowed(" btr ")
    for value in ("", "  "):
        monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", value)
        assert allowed_domains() == ("ROD",)
    monkeypatch.delenv("NEXUS_SSW_ALLOWED_DOMAINS")
    assert allowed_domains() == ("ROD",) and not domain_allowed("BTR") and not domain_allowed("")
    for value in (",", "ROD,B TR", "ROD,*"):
        monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", value)
        with pytest.raises(RuntimeError):
            allowed_domains()


def test_login_form_offers_only_allowed_domains(monkeypatch):
    from web.templates_assets import Jinja2Templates

    page = Jinja2Templates(directory="web/templates").env.get_template("login.html")
    request = SimpleNamespace(session={}, url=SimpleNamespace(path="/login"))
    html = page.render(request=request, browser_auth=True, domains=allowed_domains(), selected_domain="BTR")
    assert re.findall(r'<option value="(\w+)"( selected)?', html) == [("ROD", ""), ("BTR", " selected")]
    assert '<select id="dominio" name="dominio"' in html


# --- autenticação e pareamento ---------------------------------------------------------------

def test_same_username_authenticates_and_binds_separately_in_each_domain(flow):
    key = flow.repo.rotate_registration_key(actor="rod/admin")
    devices = {}
    for domain in ("ROD", "BTR"):
        device = flow.repo.register_device(key=key, machine_name=domain, source=domain)
        agent = _HttpAgentClient(flow.http, device["agent_id"], device["token"])
        agent.remote_auth_claim()
        request, response, error = _login(flow, agent, agent_id_field=device["agent_id"], dominio=domain.lower())
        assert error is None and response.status_code == 303
        assert request.session["ssw_dominio"] == domain
        assert flow.opened[-1]["dominio"] == domain
        devices[domain] = agent
    assert flow.repo.bound_agents(dominio="ROD", usuario="alice") == [devices["ROD"].agent_id]
    assert flow.repo.bound_agents(dominio="BTR", usuario="alice") == [devices["BTR"].agent_id]
    assert flow.repo.agent_domain(devices["BTR"].agent_id) == "BTR"

    # O agente de uma identidade não atende o homônimo do outro domínio.
    flow.opened.clear()
    _, response, error = _login(flow, devices["ROD"], agent_id_field=devices["ROD"].agent_id, dominio="BTR")
    assert "não pertence a esta identidade" in error and flow.opened == []


@pytest.mark.parametrize("remote", [True, False])
def test_login_rejects_domain_outside_allowlist_before_any_side_effect(flow, monkeypatch, remote):
    monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", "ROD")
    monkeypatch.setattr(flow.web, "_remote_auth_enabled", lambda: remote)
    monkeypatch.setattr(flow.web, "SSWClient", lambda **_: pytest.fail("login enviado ao SSW"))
    request = SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": "b" * 48},
                              url=SimpleNamespace(path="/login"))
    response = flow.web.login_run(request, dominio="BTR", usuario="alice", unidade="CWB", agent_id="",
                                  login_csrf="csrf", cpf="00000000000", senha="x")
    assert response.context["error"] == "Domínio SSW não autorizado neste Nexus."


def test_removing_a_domain_blocks_its_agents_without_touching_rod(tmp_path, monkeypatch):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    rod, btr = _agent(repo, "rod/ana"), _agent(repo, "btr/ana")
    assert repo.agent_access_active(rod["agent_id"]) and repo.agent_access_active(btr["agent_id"])
    monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", "ROD")
    assert repo.agent_access_active(rod["agent_id"])
    assert repo.authenticate_dynamic_agent(agent_id=btr["agent_id"], token=btr["token"]) is None
    assert repo.bound_agents(dominio="BTR", usuario="ana") == []
    with pytest.raises(ValueError):
        repo.create_pairing(identity_key="btr/ana", tasks=TASKS, created_by="t", ttl_seconds=60)
    with pytest.raises(ValueError):
        repo.request_enrollment(dominio="BTR", usuario="ana", machine_name="pc", token="t" * 64, source="t")
    monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", BOTH)
    assert repo.agent_access_active(btr["agent_id"])


# --- permissões e auditoria ------------------------------------------------------------------

def test_financial_grant_block_and_audit_do_not_cross_domains(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    rod, btr = _agent(repo, "rod/ana"), _agent(repo, "btr/ana")
    permissions = lambda agent: repo.permission_state(agent["agent_id"], TASKS)["permissions"]
    assert repo.change_identity_permission(identity_key="btr/ana", actor="rod/adm", task=OP380_WRITE,
                                           grant=True, ceiling=TASKS)
    assert OP380_WRITE in permissions(btr) and OP380_WRITE not in permissions(rod)
    assert {row["identity_key"] for row in repo.permission_audit()} == {"btr/ana"}
    assert repo.change_identity_permission(identity_key="btr/ana", actor="rod/adm", task=OP380_WRITE,
                                           grant=False, ceiling=frozenset())
    assert OP380_WRITE not in permissions(btr)
    repo.set_nexus_account_disabled(identity_key="btr/ana", disabled=True)
    assert not repo.agent_access_active(btr["agent_id"]) and repo.agent_access_active(rod["agent_id"])


def test_homonym_does_not_inherit_admin_or_user_allowlists(monkeypatch):
    rod, btr = SimpleNamespace(dominio="ROD", usuario="Ana"), SimpleNamespace(dominio="BTR", usuario="Ana")
    current = {}
    monkeypatch.setattr(admin_access, "obter_client", lambda _: current["client"])

    def admin(client):
        current["client"] = client
        return admin_access.is_admin(None)

    monkeypatch.setenv("NEXUS_ADMIN_USERS", "ana")
    assert admin(rod) and not admin(btr)
    monkeypatch.setenv("NEXUS_ADMIN_USERS", "btr/ana")
    assert admin(btr) and not admin(rod)
    assert (account_name(rod), account_name(btr)) == ("Ana", "BTR/Ana")

    from modules.ocorrencia_73.observabilidade import usuario_pode_observar
    monkeypatch.setenv("OC73_OBSERVABILIDADE_USUARIOS", "ANA")
    assert usuario_pode_observar(account_name(rod)) and not usuario_pode_observar(account_name(btr))


def test_access_center_grants_and_revokes_financial_permission(nexus, monkeypatch):
    monkeypatch.setattr(agent_routes, "is_admin", lambda _: True)
    ceiling = nexus.ceiling | {OP380_AUTHORIZE, OP380_WRITE}
    monkeypatch.setattr(agent_routes, "individual_permission_ceiling", lambda _: ceiling)
    form = re.compile(r'<form class="am-account-form" action="/admin/agent-access/permissions".*?</form>', re.S)

    def control(identity, task):
        page = nexus.http.get("/admin/agent-manager").text
        block = next(item for item in form.findall(page)
                     if f'value="{identity}"' in item and f'value="{task}"' in item)
        fields = dict(re.findall(r'name="(csrf|identity|task)" value="([^"]+)"', block))
        return {**fields, "action": re.search(r'name="action" value="(\w+)"', block)[1]}, block

    for expected, granted in (("grant", True), ("remove", False), ("grant", True)):
        data, _ = control("rod/bob", OP380_WRITE)
        assert data["action"] == expected
        assert nexus.http.post("/admin/agent-access/permissions", data=data, follow_redirects=False).status_code == 303
        overview = {row["identity_key"]: row["permissions"] for row in nexus.repo.identity_access_overview()}
        assert (OP380_WRITE in overview["rod/bob"]) is granted
    assert nexus.http.post("/admin/agent-access/permissions",
                           data={**data, "csrf": "falso"}).status_code == 403
    # Fora das allowlists do servidor não há como conceder, só revogar.
    monkeypatch.setattr(agent_routes, "individual_permission_ceiling", lambda _: frozenset({"system.ping"}))
    data, block = control("rod/bob", OP380_WRITE)
    assert data["action"] == "remove" and " disabled>" not in block
    data, block = control("rod/bob", OP380_AUTHORIZE)
    assert data["action"] == "grant" and " disabled>" in block


# --- sessões e jobs --------------------------------------------------------------------------

def _btr_session(nexus, *, version="0.2.22"):
    """Abre a sessão web da homônima de BTR, com agente próprio."""
    agent = _agent(nexus.repo, "btr/alice", frozenset({"system.ping"}))
    for task in nexus.ceiling:
        nexus.repo.change_identity_permission(identity_key="btr/alice", actor="t", task=task, grant=True,
                                              ceiling=nexus.ceiling)
    binding = "c" * 48
    nexus.repo.poll(agent_id=agent["agent_id"], capabilities=nexus.ceiling, lease_seconds=60,
                    paired_ceiling=nexus.ceiling, agent_version=version,
                    sessions=[{"session_binding": binding, "state": "authenticated", "observed_unit": "CWB"}])
    client = session_store.RemoteAuthenticatedClient("BTR", "alice", "CWB", binding, agent["agent_id"])
    session = session_store.criar_sessao(client)

    def login(request: Request):
        request.session.clear()
        request.session["ssw_session_id"] = session

    nexus.http.app.get("/btr-login")(login)
    assert nexus.http.get("/btr-login").status_code == 200
    return client


@pytest.mark.parametrize("path", sorted(FORM_DATA))
def test_btr_job_policy_by_automation_and_agent_version(nexus, monkeypatch, path):
    client = _btr_session(nexus)
    task = MANUAL_SSW_ROUTES[path]
    monkeypatch.setattr(delegation, "validate_ssw_payload", lambda _task, payload: payload)

    def enqueue():
        return delegation.enqueue_ssw_task(task, client.identity_payload(), idempotency_key=None,
                                           concurrency_key="x", target_agent_id=client.agent_id)

    if task in CENTRAL_DOMAIN_TASKS:
        with pytest.raises(RuntimeError, match="base central da ROD"):
            enqueue()
        return
    if task in DOMAIN_AWARE_AGENT_TASKS:
        with pytest.raises(RuntimeError, match="0.2.23"):
            enqueue()
        assert nexus.repo.list_jobs() == []
        nexus.repo.poll(agent_id=client.agent_id, capabilities=nexus.ceiling, lease_seconds=60,
                        paired_ceiling=nexus.ceiling, agent_version="0.2.23",
                        sessions=[{"session_binding": client.session_binding, "state": "authenticated",
                                   "observed_unit": "CWB"}])
    job = nexus.repo.get_job(enqueue())
    assert job["target_agent_id"] == client.agent_id and job["payload"]["dominio"] == "BTR"
    # Nenhum agente ROD recebe o job, mesmo o do usuário homônimo.
    assert nexus.alice.claim(["system.ping", task])["job"] is None


def test_op380_mdz_requires_the_agent_that_knows_the_unit(nexus):
    from modules.local_agent.config import OP380_TASK

    def session(version):
        nexus.repo.poll(agent_id=nexus.alice.settings.agent_id, capabilities=nexus.ceiling, lease_seconds=60,
                        paired_ceiling=nexus.ceiling, agent_version=version,
                        sessions=[{"session_binding": nexus.binding, "state": "authenticated", "observed_unit": "CWB"}])

    def enqueue(unit):
        return delegation.enqueue_ssw_task(
            OP380_TASK, {"dominio": "ROD", "usuario": "alice", "unidade": "CWB", "session_binding": nexus.binding,
                         "unidade_relatorio": unit, "ano": "2027"},
            idempotency_key=None, concurrency_key=unit, target_agent_id=nexus.alice.settings.agent_id)

    session("0.2.23")
    with pytest.raises(RuntimeError, match="MDZ exige o Nexus Local Agent 0.2.24"):
        enqueue("MDZ")
    assert nexus.repo.get_job(enqueue("CWB"))["status"] == "QUEUED"
    session("0.2.24")
    assert nexus.repo.get_job(enqueue("MDZ"))["payload"]["unidade_relatorio"] == "MDZ"


def test_btr_session_cannot_use_rod_agent_nor_see_rod_job(nexus):
    rod_agent = nexus.alice.settings.agent_id
    created = nexus.http.post("/op103", data=FORM_DATA["/op103"], follow_redirects=False)
    assert created.status_code == 303 and nexus.http.get(created.headers["location"]).status_code == 200
    job = next(iter(jobs.JOBS.values()))
    remote_id = job.remote_id
    _btr_session(nexus)
    assert nexus.http.get(created.headers["location"]).status_code == 404
    assert nexus.http.get(f"/jobs/remotos/{remote_id}").status_code == 404
    with pytest.raises(RuntimeError, match="vinculado"):
        delegation.enqueue_ssw_task(
            MANUAL_SSW_ROUTES["/op535"],
            {"dominio": "BTR", "usuario": "alice", "unidade": "CWB", "session_binding": nexus.binding, "timeout": 321},
            idempotency_key=None, concurrency_key="x", target_agent_id=rod_agent)


def test_central_modules_refuse_btr_sessions(monkeypatch):
    current = {"client": SimpleNamespace(dominio="ROD")}
    monkeypatch.setattr(admin_access, "obter_client", lambda _: current["client"])
    app = FastAPI()
    app.get("/x", dependencies=[Depends(admin_access.exigir_dominio_central)])(lambda: {"ok": True})
    with TestClient(app) as http:
        assert http.get("/x").status_code == 200
        current["client"] = SimpleNamespace(dominio="BTR")
        assert http.get("/x").status_code == 403
        current["client"] = None  # Sem sessão, a própria rota decide.
        assert http.get("/x").status_code == 200
    source = open("web/main.py", encoding="utf-8").read()
    for router in ("metricas", "incidentes", "incidentes_consulta", "documentos", "lg_pod", "ocorrencia_73",
                   "whirlpool", "documentos_lg"):
        assert f"app.include_router({router}_router, dependencies=central)" in source


def test_btr_op930_is_download_only_and_central_imports_are_refused(tmp_path, monkeypatch):
    from operations.incidentes import workflow

    monkeypatch.setattr(workflow, "publicar_incidentes", lambda **_: pytest.fail("publicado na base da ROD"))
    files = [{"name": "audit.xlsx"}, {"name": "volume.xlsx"}]
    job = jobs.Job("btr")
    assert jobs._finish_manual_result(job, "ssw.manual.incidentes_op930", {}, tmp_path, files, domain="BTR") == files
    assert (job.outcome, job.publication_status) == ("complete_download_only", "not_published")
    for task in ("ssw.manual.metricas_op455", "ssw.manual.documentos_lg"):
        with pytest.raises(RuntimeError, match="recusado"):
            jobs._finish_manual_result(job, task, {}, tmp_path, files, domain="BTR")


def test_agent_domain_survives_payload_erasure_and_revocation(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.sqlite3")
    agents = {domain: _agent(repo, f"{domain}/ana")["agent_id"] for domain in ("rod", "btr")}
    repo.revoke_agent(agents["btr"])
    assert repo.agent_domain(agents["rod"]) == "ROD" and repo.agent_domain(agents["btr"]) == "BTR"
    assert repo.agent_domain("desconhecido") == ""


# --- OP380 -----------------------------------------------------------------------------------

def test_op380_reservations_confirmations_and_history_are_per_domain(tmp_path):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    runs = BudgetRuns(repo)
    file_hash, units = import_workbook(workbook(), 2027)
    ready = {}
    for domain in ("ROD", "BTR"):
        owner = f"{domain.lower()}/ana"
        run = runs.create(owner, domain, 2027, file_hash, {"CWB": units["CWB"]})
        runs.queue(run, "CWB", owner, f"agent-{domain}", lambda year, key: "read")
        runs.sync(runs.get(run, owner), lambda _: {"status": "SUCCEEDED", "result": {"op380_grid": grid()}})
        step = runs.get(run, owner)["units"][0]
        runs.authorize(run, "CWB", owner, step["preview"])
        ready[domain] = owner, run, step
    keys = []

    def write(domain):
        owner, run, step = ready[domain]
        return runs.queue_write(run, "CWB", owner, f"agent-{domain}", step["preview"],
                                lambda payload, key: keys.append(key) or f"write-{domain}")

    # Mesma planilha, unidade, exercício e SEQ de orçamento: cada domínio tem a própria reserva.
    assert write("ROD") == "write-ROD" and write("BTR") == "write-BTR"
    assert len(set(keys)) == 2
    with repo._connect() as db:
        held = lambda: [row[0] for row in db.execute("SELECT company FROM op380_reservations ORDER BY company")]
        assert held() == ["BTR", "ROD"]
        owner, run, step = ready["ROD"]
        actual = expected_after_save(step["snapshot"]["before"], step["snapshot"]["expected"])
        runs.sync_writes(runs.get(run, owner), lambda _: {
            "status": "SUCCEEDED", "result": {"op380_write_state": "CONFIRMADA", "op380_grid": actual}})
        assert held() == ["BTR"]
        assert [row[0] for row in db.execute("SELECT company FROM op380_confirmed")] == ["ROD"]
    assert runs.get(ready["BTR"][1], "btr/ana")["units"][0]["state"] == "AGUARDANDO_GRAVACAO"
    assert runs.overlaps(runs.get(ready["BTR"][1], "btr/ana")) == []
    assert [row["id"] for row in runs.list("btr/ana")] == [ready["BTR"][1]]
    for owner, domain in (("btr/ana", "ROD"), ("rod/ana", "BTR")):
        with pytest.raises(LookupError):
            runs.get(ready[domain][1], owner)
    assert {row["owner"] for row in _audit(repo, ready["BTR"][1])} == {"btr/ana"}


def _audit(repo, run):
    with repo._connect() as db:
        return [dict(row) for row in db.execute("SELECT owner FROM op380_audit WHERE run=?", (run,))]


def test_op380_access_is_bound_to_the_domain_identity(tmp_path, monkeypatch):
    repo = LocalAgentRepository(tmp_path / "agent.db")
    ceiling = TASKS | {op380.TASK}
    rod, btr = _agent(repo, "rod/ana", ceiling), _agent(repo, "btr/ana", ceiling)
    monkeypatch.setattr(op380, "load_server_settings", lambda: SimpleNamespace(
        database_path=repo.database_path, enabled=True, tokens={}))
    monkeypatch.setattr(op380, "individual_permission_ceiling", lambda _: ceiling)
    request = SimpleNamespace(session={"ssw_session_id": "s"}, state=SimpleNamespace())

    def access(domain, agent):
        client = session_store.RemoteAuthenticatedClient(domain, "ana", "CWB", "s" * 48, agent["agent_id"])
        monkeypatch.setattr(op380, "obter_client", lambda _: client)
        return op380.access(request)[1]

    assert access("ROD", rod) == "rod/ana" and access("BTR", btr) == "btr/ana"
    for domain, agent in (("BTR", rod), ("ROD", btr)):
        with pytest.raises(HTTPException) as denied:
            access(domain, agent)
        assert denied.value.status_code == 403


# --- automações ------------------------------------------------------------------------------

@pytest.mark.parametrize("client, expected", [
    (SimpleNamespace(dominio="ROD"), "ROD"), (SimpleNamespace(dominio="btr"), "BTR"),
    (SimpleNamespace(dominio=""), "ROD"), (SimpleNamespace(), "ROD"),
])
def test_shared_automation_sends_session_domain(client, expected):
    from operations.op103.report import OP103Report

    sent = []
    client.post = lambda _path, data: sent.append(data) or SimpleNamespace(text="")
    OP103Report(client).gerar_relatorio_devolucao("ORI_DEV", "010126", "310126", "CWB", "CWB", "CWB")
    assert sent[0]["f2"] == expected == client_domain(client)


@pytest.mark.parametrize("domain, name", [("ROD", "RODOBRAS TRANSP RODOVIARIOS"), ("BTR", "BTR FILIAL")])
def test_op475_sends_company_name_of_the_session_domain(domain, name):
    from operations.debitos.op475 import OP475Despesas

    class Stop(Exception):
        pass

    def post(_path, data):
        assert {data["unidade11"], data["unidade16"], data["unidade26"]} == {name}
        assert data["unidade3"] == "FILIAL"
        raise Stop

    operation = OP475Despesas(SimpleNamespace(dominio=domain, unidade="CWB", post=post))
    operation.consultar_filial = lambda unit: "BTR FILIAL" if domain == "BTR" else pytest.fail("consulta extra em ROD")
    with pytest.raises(Stop):
        operation._iniciar_inclusao(cnpj="1", evento="1", descricao_evento="E", unidade_lancamento="CWB",
                                    nome_unidade_lancamento="FILIAL")
