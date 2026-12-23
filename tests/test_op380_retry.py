"""OP380 de ponta a ponta: rota, fila, agente e protocolo reais. Só o SSW é simulado."""

from contextlib import contextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import socket
from threading import Thread
import time
from types import SimpleNamespace

import pytest
import requests
import uvicorn
from fastapi import Request

from modules.local_agent.config import ExecutorSettings, INDIVIDUAL_AGENT_VERSION, OP380_WRITE
from modules.local_agent.executor import AgentClient, HandlerRegistry, LocalAgentExecutor
from modules.local_agent.op930_workspace import OP930Workspace
from modules.local_agent.repository import LocalAgentRepository, utc_now, utc_text
from modules.local_agent.ssw_tasks import register_ssw_handlers
from modules.op380_repository import BudgetRuns, rejection_issue
from operations.op380 import TASK, UNCREATED_BUDGET, UNITS
from scripts import homologar_op380 as lab
from ssw import browser_transport
from ssw.browser_transport import SSWBrowserAuthenticationError, SSWUncertainResultError
from tests.test_diagnosticar_op380 import uncreated
from tests.test_op380 import BTR_SHEETS, domain_workbook, grid, prepared, workbook, xml
from web import op380
from web.session_store import RemoteAuthenticatedClient, criar_sessao


BTR_UNITS = ["GRU", "MDZ", "MTZ"]
BTR_FILE = domain_workbook(*BTR_SHEETS)


class FakeSSW:
    """Responde ao protocolo de consulta. Qualquer gravação interrompe o teste."""

    def __init__(self, opened):
        self.observed_unit, self.unit, self.consulted, self.requests = opened, None, [], 0
        self.failure, self.year, self.shown, self.uncreated, self.change = None, "27", None, set(), None

    def acquire_operation(self, _task):
        return SimpleNamespace(release=lambda: None)

    def post(self, url, data, timeout):
        assert "SRENV" not in str(data)
        self.requests += 1
        if self.failure:
            raise self.failure
        path = url.rsplit("/", 1)[1]
        if path == "menu01":
            self.unit, body = data["f2"], b""
        elif data.get("act") == "ENV":
            self.consulted.append(data["unid_busca"])
            branch = str(10 + UNITS.index(self.unit))
            body = xml({**grid(), "branch": branch, "budget": "9" + branch}, self.shown or self.unit)
            body = body.replace(b'name="ano" value="27"', f'name="ano" value="{self.year}"'.encode())
            if self.unit in self.uncreated:
                body = uncreated(body).replace(f'value="9{branch}"'.encode(), b'value="0"')
            body = self.change(body) if self.change else body
        else:
            body = (f'<input name="unid_busca" value="{self.unit}"><input name="ano_busca" value="26">'
                    '<input name="unidadeunid_busca" value="UNIDADE"><input name="ano_replica" value="26">').encode()
        return SimpleNamespace(content=body, raise_for_status=lambda: None)


class Stack:
    def __init__(self, address, app, monkeypatch):
        self.address, self.repo = address, LocalAgentRepository(lab.DATABASE)
        self.sessions, self.agents, self.logins, self.current = {}, {}, 0, None
        monkeypatch.setattr(browser_transport, "require_browser_session", self.require)
        monkeypatch.setattr(browser_transport, "browser_session_snapshot", lambda: [
            {"session_binding": key[2], "state": "authenticated", "operation": "", "observed_unit": ssw.observed_unit}
            for key, ssw in self.sessions.items() if key[:2] == self.current])
        self.web = requests.Session()
        self.web.trust_env = False

        @app.get("/sessao-teste")
        def session(request: Request, domain: str, user: str, typed: str, binding: str, agent: str):
            request.session.clear()
            request.session["ssw_session_id"] = criar_sessao(
                RemoteAuthenticatedClient(domain, user, typed, binding, agent))
            return {"login": "simulado"}

    def require(self, *, domain, user, session_binding):
        ssw = self.sessions.get((domain, user, session_binding))
        if ssw is None:
            raise SSWBrowserAuthenticationError("Sessão SSW expirada. Faça login novamente no Nexus.")
        return ssw

    def login(self, domain, typed, opened, user="ana", report=True):
        """Novo login humano: descarta a sessão anterior e cria outro vínculo no agente da identidade."""
        self.logins += 1
        key = (domain, user)
        if key not in self.agents:
            token = f"sintetico-{domain}-{user}-".ljust(64, "0")
            ref = self.repo.request_enrollment(usuario=user, machine_name="local", token=token, source="teste",
                                               dominio=domain)
            self.repo.decide_enrollment(ref, approve=True, actor="fixture")
            agent = self.repo.collect_enrollment(ref, token=token, tasks=lab.TASKS)["agent_id"]
            registry, session = HandlerRegistry(), requests.Session()
            session.trust_env = False
            register_ssw_handlers(registry, supported_tasks={TASK})
            self.agents[key] = agent, LocalAgentExecutor(AgentClient(
                ExecutorSettings(self.address, agent, token, 1, 5, True, True), session,
                agent_version=INDIVIDUAL_AGENT_VERSION), registry)
        for old in [item for item in self.sessions if item[:2] == key]:
            del self.sessions[old]
        binding = f"vinculo-{self.logins}-".ljust(48, "x")
        ssw = self.sessions[(*key, binding)] = FakeSSW(opened)
        self.current = key
        assert self.web.get(self.address + "/sessao-teste", params=dict(
            domain=domain, user=user, typed=typed, binding=binding, agent=self.agents[key][0])).ok
        if report:
            self.work(domain, user)
        return ssw, binding

    def work(self, domain, user="ana"):
        self.current = (domain, user)
        count = 0
        while self.agents[self.current][1].run_once():
            count += 1
        return count

    def csrf(self, path="/op380"):
        return re.search(r'name="csrf" value="([^"]+)"', self.web.get(self.address + path).text)[1]

    def upload(self, raw, units):
        response = self.web.post(self.address + "/op380/importar", data={
            "csrf": self.csrf(), "year": 2027, "units": units, "action": "import",
        }, files={"workbook": ("orcamento.xlsx", raw)}, allow_redirects=False)
        assert response.status_code == 303, response.text
        return response.headers["location"].rsplit("/", 1)[1]

    def retry(self, run):
        return self.web.post(self.address + "/op380/simular", data={"csrf": self.csrf(), "run": run},
                             headers={"Accept": "application/json"})

    def units(self, run):
        body = self.web.get(f"{self.address}/op380/{run}/status", params={"details": "true"}).json()
        return {unit["unit"]: unit for unit in body["units"]}

    def jobs(self, task=TASK):
        return [self.repo.get_job(job["id"]) for job in reversed(self.repo.list_jobs()) if job["task"] == task]


@contextmanager
def running(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "DATA", tmp_path)
    monkeypatch.setattr(lab, "DATABASE", tmp_path / "isolado.sqlite3")
    monkeypatch.setattr(lab, "CONFIG", tmp_path / "agente.json")
    monkeypatch.setattr(OP930Workspace, "pending", lambda *args, **kwargs: [])
    before = dict(os.environ)
    lab.configure()
    changed = {key: value for key, value in os.environ.items() if before.get(key) != value}
    os.environ.clear()
    os.environ.update(before)
    for key, value in {**changed, "NEXUS_SSW_ALLOWED_DOMAINS": "ROD,BTR"}.items():
        monkeypatch.setenv(key, value)
    app = lab.app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        stack = Stack(f"http://127.0.0.1:{sock.getsockname()[1]}", app, monkeypatch)
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            yield stack
        finally:
            server.should_exit = True
            thread.join(10)


@pytest.fixture
def stack(tmp_path, monkeypatch):
    with running(tmp_path, monkeypatch) as value:
        yield value


def fail_first_attempt(stack):
    """Reproduz o caso real: login em BTR, três consultas recusadas e um novo login depois."""
    ssw, binding = stack.login("BTR", "CWB", "MTZ")
    ssw.failure = SSWBrowserAuthenticationError("Sessao expirada ou CAPTCHA solicitado.")
    run = stack.upload(BTR_FILE, BTR_UNITS)
    assert stack.work("BTR") == 3
    assert [job["status"] for job in stack.jobs()] == ["FAILED"] * 3
    return run, binding


@pytest.mark.parametrize("viewed", [True, False])
@pytest.mark.parametrize("action", ["retry", "reimport"])
def test_failed_query_gets_new_jobs_bound_to_the_new_session(stack, action, viewed):
    run, old_binding = fail_first_attempt(stack)
    old = {job["id"] for job in stack.jobs()}
    if viewed:
        assert {unit["state"] for unit in stack.units(run).values()} == {"ERRO_CONSULTA"}
    ssw, binding = stack.login("BTR", "MTZ", "MTZ")
    if action == "retry":
        response = stack.retry(run)
        assert response.status_code == 202 and response.json() == {"errors": {}}
    else:
        assert stack.upload(BTR_FILE, BTR_UNITS) == run  # Mesma importação, com consultas novas.
    fresh = [job for job in stack.jobs() if job["id"] not in old]
    assert len(fresh) == 3 and binding != old_binding
    for job in fresh:
        # A unidade da sessão (MTZ) e a filial orçada seguem em campos separados.
        assert (job["payload"]["dominio"], job["payload"]["unidade"]) == ("BTR", "MTZ")
        assert job["payload"]["session_binding"] == binding
    assert sorted(job["payload"]["unidade_relatorio"] for job in fresh) == BTR_UNITS
    assert stack.work("BTR") == 3
    units = stack.units(run)
    assert sorted(ssw.consulted) == BTR_UNITS
    assert {unit["state"] for unit in units.values()} == {"SIMULADA"}
    assert {name: unit["branch"] for name, unit in units.items()} == {
        name: str(10 + UNITS.index(name)) for name in BTR_UNITS}
    assert {stack.repo.get_job(job)["status"] for job in old} == {"FAILED"}
    # Com a consulta concluída, reimportar não repete nada.
    assert stack.upload(BTR_FILE, BTR_UNITS) == run
    assert len(stack.jobs()) == 6 and stack.work("BTR") == 0


def test_btr_session_opened_in_mtz_queries_all_units_with_the_suggested_cwb_login(stack):
    ssw, _ = stack.login("BTR", "CWB", "MTZ")
    run = stack.upload(BTR_FILE, BTR_UNITS)
    assert stack.work("BTR") == 3
    assert {unit["state"] for unit in stack.units(run).values()} == {"SIMULADA"}
    assert sorted(ssw.consulted) == BTR_UNITS


def test_rod_seven_units_keep_working_from_the_cwb_session(stack):
    ssw, _ = stack.login("ROD", "CWB", "CWB")
    run = stack.upload(workbook(), list(UNITS))
    assert {job["payload"]["unidade"] for job in stack.jobs()} == {"CWB"}
    assert stack.work("ROD") == 7
    units = stack.units(run)
    assert set(units) == {"MTZ", "CWB", "JOI", "GRU", "POA", "FRT", "MDZ"}
    assert {unit["state"] for unit in units.values()} == {"SIMULADA"}
    assert len(ssw.consulted) == 7


def test_rod_and_btr_never_share_runs_jobs_or_sessions(stack):
    run, _ = fail_first_attempt(stack)
    rod, rod_binding = stack.login("ROD", "CWB", "CWB")
    assert stack.retry(run).status_code == 404
    other = stack.upload(BTR_FILE, ["MDZ"])
    assert other != run
    job = stack.jobs()[-1]
    assert stack.work("BTR") == 0  # O agente da BTR não recebe a tarefa da ROD.
    assert stack.work("ROD") == 1 and rod.consulted == ["MDZ"]
    assert (job["payload"]["dominio"], job["payload"]["session_binding"]) == ("ROD", rod_binding)
    assert job["target_agent_id"] == stack.agents[("ROD", "ana")][0] != stack.agents[("BTR", "ana")][0]
    stack.login("BTR", "MTZ", "MTZ")
    assert stack.web.get(f"{stack.address}/op380/{other}").status_code == 404
    assert {unit["state"] for unit in stack.units(run).values()} == {"ERRO_CONSULTA"}


def only_error(stack, run, unit="GRU"):
    found = stack.units(run)[unit]
    assert found["state"] == "ERRO_CONSULTA" and len(found["errors"]) == 1
    text = found["errors"][0]
    assert "session_expired" not in text and "SSWBrowser" not in text
    return text


def test_unit_mismatch_is_named_and_never_reported_as_expired(stack, monkeypatch):
    ssw, _ = stack.login("BTR", "CWB", "MTZ")
    # Tarefa criada pelo backend anterior, com a unidade digitada no login.
    monkeypatch.setattr(op380, "session_identity", lambda client, repo: client.identity_payload())
    run = stack.upload(BTR_FILE, ["GRU"])
    assert stack.work("BTR") == 1 and ssw.requests == 0
    assert stack.jobs()[0]["payload"] == {"unidade": "CWB"}  # Vínculo e usuário continuam apagados.
    text = only_error(stack, run)
    assert "abriu em MTZ" in text and "CWB" in text and "expir" not in text


def test_closed_session_is_an_identity_refusal_before_ssw(stack):
    stack.login("BTR", "MTZ", "MTZ")
    run = stack.upload(BTR_FILE, ["GRU"])
    stack.sessions.clear()
    assert stack.work("BTR") == 1
    text = only_error(stack, run)
    assert "antes de acessar o SSW" in text and "login" in text


@pytest.mark.parametrize("change,expected", [
    (dict(failure=SSWBrowserAuthenticationError("Sessao expirada ou CAPTCHA solicitado.")), "pediu nova autenticação"),
    (dict(failure=SSWUncertainResultError("x", reason="request_timeout")), "não respondeu no prazo"),
    (dict(failure=SSWUncertainResultError("x", reason="proxy_auth_required")), "proxy"),
    (dict(failure=SSWUncertainResultError("x", reason="connection_interrupted")), "conexão"),
    (dict(year="28"), "outro exercício (28)"),
    (dict(change=lambda body: body.replace(b"10,00", b"10.0")), "campo fora do formato (linha 1, JAN: 99.9)"),
    (dict(shown="MTZ"), "não confirmou a unidade"),
])
def test_each_failure_reports_its_own_cause(stack, change, expected):
    ssw, _ = stack.login("BTR", "MTZ", "MTZ")
    for name, value in change.items():
        setattr(ssw, name, value)
    run = stack.upload(BTR_FILE, ["GRU"])
    assert stack.work("BTR") == 1
    text = only_error(stack, run)
    assert expected in text
    if "conexão" not in expected:
        assert "conexão" not in text


@pytest.mark.parametrize("swept", [False, True])
def test_lost_lease_and_unclaimed_job_have_distinct_messages(stack, swept):
    stack.login("BTR", "MTZ", "MTZ")
    run = stack.upload(BTR_FILE, ["GRU", "MDZ"])
    jobs = {job["payload"]["unidade_relatorio"]: job["id"] for job in stack.jobs()}
    past = utc_text(utc_now() - timedelta(hours=1))
    with stack.repo._transaction(immediate=True) as db:
        db.execute("UPDATE local_agent_jobs SET status='LEASED',attempts=1,lease_expires_at=? WHERE id=?", (past, jobs["GRU"]))
        db.execute("UPDATE local_agent_jobs SET created_at=? WHERE id=?", (past, jobs["MDZ"]))
    if swept:  # A limpeza da fila encerra os jobs antes de a tela consultar o estado.
        stack.work("BTR")
        assert {job["status"] for job in stack.jobs()} == {"FAILED", "CANCELLED"}
    assert "deixou de responder" in only_error(stack, run)
    assert "não buscou a tarefa" in only_error(stack, run, "MDZ")


def test_uncreated_budget_can_be_confirmed_except_with_a_missing_event(stack):
    """Caso real: MTZ criada; MDZ sem número; GRU sem número e com o evento 5506 fora da grade."""
    ssw, _ = stack.login("BTR", "MTZ", "MTZ")
    ssw.uncreated = {"GRU", "MDZ"}
    ssw.change = lambda body: body.replace(b"<f0>5701", b"<f0>5700") if ssw.unit == "GRU" else body
    run = stack.upload(BTR_FILE, BTR_UNITS)
    assert stack.work("BTR") == 3
    units = stack.units(run)
    assert {name: unit["state"] for name, unit in units.items()} == {
        "GRU": "DIVERGENCIAS", "MDZ": "SIMULADA", "MTZ": "SIMULADA"}
    assert units["GRU"]["errors"] == ["Evento 5701 ausente no SSW com acréscimo previsto."]
    assert units["MDZ"]["notice"] == UNCREATED_BUDGET and units["MTZ"]["notice"] is None

    # O orçamento da MDZ passa a existir: a prévia sem número é relida, sem autorizar nada e sem repetir a MTZ.
    ssw.uncreated = {"GRU"}
    assert stack.retry(run).json() == {"errors": {}}
    assert stack.work("BTR") == 2 and ssw.consulted.count("MTZ") == 1
    old, units = units["MDZ"]["preview"], stack.units(run)
    assert units["MDZ"]["notice"] is None and units["MDZ"]["preview"] != old
    assert stack.retry(run).json() == {"errors": {}}  # Com número, só a GRU bloqueada volta a ser consultada.
    assert stack.work("BTR") == 1
    units = stack.units(run)

    def confirm(unit):
        return stack.web.post(f"{stack.address}/op380/{run}/autorizar", data={
            "csrf": stack.csrf(), "unit": unit, "preview": units[unit]["preview"]},
            headers={"Accept": "application/json"}).status_code
    assert (confirm("GRU"), confirm("MDZ")) == (409, 200)
    with pytest.raises(ValueError, match="prévia íntegra"):
        BudgetRuns(stack.repo).queue_write(run, "GRU", "btr/ana", stack.agents[("BTR", "ana")][0],
                                           units["GRU"]["preview"], lambda *_: pytest.fail("Gravação da GRU"))


def first_write_run(runs, owner, value, unit="MDZ", before=None, agent="agent"):
    records = {"5701": ["Evento", value, *(["0.00"] * 11)]}
    run = runs.create(owner, "BTR", 2027, "h", {unit: {"records": records, "errors": []}})
    runs.queue(run, unit, owner, agent, lambda year, key: f"read-{run}")
    before = before or {**grid(), "budget": "0", "rows": [[*r[:2], *([",00"] * 12), r[14]] for r in grid()["rows"]]}
    runs.sync(runs.get(run, owner), lambda _: {"status": "SUCCEEDED", "result": {"op380_grid": before}})
    step = runs.get(run, owner)["units"][0]
    runs.authorize(run, unit, owner, step["preview"])
    return run, step


def created(step, budget="752"):
    rows = [row if any(v != ",00" for v in row[2:14]) else [*row[:2], *([""] * 12), row[14]]
            for row in step["snapshot"]["expected"]["rows"]]
    return {**step["snapshot"]["expected"], "budget": budget, "rows": rows}


def test_first_write_confirms_new_number_and_blocks_the_same_import(tmp_path):
    runs = BudgetRuns(LocalAgentRepository(tmp_path / "agent.db"))
    run, step = first_write_run(runs, "btr/ana", "0.01")
    with pytest.raises(ValueError, match="0.2.26"):  # Antes de qualquer reserva.
        runs.queue_write(run, "MDZ", "btr/ana", "agent", step["preview"], lambda *_: pytest.fail("Enviado"),
                         agent_version="0.2.25")
    runs.queue_write(run, "MDZ", "btr/ana", "agent", step["preview"], lambda payload, key: "w", agent_version="0.2.26")
    runs.sync_writes(runs.get(run, "btr/ana"), lambda _: {"status": "SUCCEEDED", "result": {
        "op380_write_state": "CONFIRMADA", "op380_grid": created(step)}})
    record = runs.get(run, "btr/ana")
    assert record["units"][0]["state"] == "CONFIRMADA"
    shown = op380.dashboard(record)[0]
    assert shown["budget"] == "752" and shown["notice"] is None
    # Os mesmos valores são recusados tanto no número 0 quanto no número criado.
    for before in (None, created(step)):
        other, again = first_write_run(runs, f"btr/outro{before is None}", "0.01", before=before)
        with pytest.raises(ValueError, match="já foi confirmada"):
            runs.queue_write(other, "MDZ", f"btr/outro{before is None}", "agent", again["preview"],
                             lambda *_: pytest.fail("Duplicada"))


@pytest.mark.parametrize("result", [
    {"status": "FAILED"},  # O agente parou depois do envio: resultado desconhecido.
    {"status": "SUCCEEDED", "result": {"op380_write_state": "CONFERIR"}},
    {"status": "SUCCEEDED", "result": {"op380_write_state": "NAO_CONFIRMADA"}},
])
def test_lost_first_write_blocks_the_unit_even_under_the_new_number(tmp_path, result):
    runs = BudgetRuns(LocalAgentRepository(tmp_path / "agent.db"))
    run, step = first_write_run(runs, "btr/ana", "0.01")
    runs.queue_write(run, "MDZ", "btr/ana", "agent", step["preview"], lambda payload, key: "w")
    runs.sync_writes(runs.get(run, "btr/ana"), lambda _: result)
    assert runs.get(run, "btr/ana")["units"][0]["state"] in {"CONFERIR", "NAO_CONFIRMADA"}
    # O SSW pode ter criado o orçamento 752: nem os mesmos valores nem outros podem ser enviados.
    for owner, value in (("btr/mesmo", "0.01"), ("btr/outro", "5.00")):
        other, again = first_write_run(runs, owner, value, before=created(step))
        with pytest.raises(ValueError, match="pendente de conferência"):
            runs.queue_write(other, "MDZ", owner, "agent", again["preview"], lambda *_: pytest.fail("Duplicada"))
    # Outra unidade e outro domínio continuam livres.
    free, ready = first_write_run(runs, "btr/ana", "0.01", unit="GRU")
    assert runs.queue_write(free, "GRU", "btr/ana", "agent", ready["preview"], lambda payload, key: "w2") == "w2"


def test_confirmed_state_from_agent_is_rechecked_by_the_backend(tmp_path):
    runs = BudgetRuns(LocalAgentRepository(tmp_path / "agent.db"))
    run, step = first_write_run(runs, "btr/ana", "0.01")
    runs.queue_write(run, "MDZ", "btr/ana", "agent", step["preview"], lambda payload, key: "w")
    wrong = created(step)
    wrong["rows"][0][2] = "0,02"
    runs.sync_writes(runs.get(run, "btr/ana"), lambda _: {"status": "SUCCEEDED", "result": {
        "op380_write_state": "CONFIRMADA", "op380_grid": wrong}})
    assert runs.get(run, "btr/ana")["units"][0]["state"] == "DIVERGENTE"


def test_agent_0224_result_without_reason_does_not_blame_the_session():
    text = rejection_issue({"op380_error": "grade_invalida"})
    assert "0.2.25" in text and "A sessão está válida" in text
    assert "op380" not in rejection_issue({"op380_error": "grade_invalida", "op380_reason": "<b>x"})


def test_refused_dispatch_shows_the_reason_and_recovers(stack):
    stack.login("BTR", "MTZ", "MTZ", report=False)  # O agente ainda não informou esta sessão.
    run = stack.upload(BTR_FILE, ["GRU"])
    assert stack.jobs() == []
    assert "não se conectou" in only_error(stack, run)
    stack.work("BTR")
    assert stack.retry(run).json() == {"errors": {}}
    assert stack.work("BTR") == 1
    assert stack.units(run)["GRU"]["state"] == "SIMULADA"


def test_gap_between_import_and_queue_never_reattaches_a_failed_job(tmp_path):
    repo, options = LocalAgentRepository(tmp_path / "agent.db"), {"max_attempts": 1}
    runs = BudgetRuns(repo)
    run = runs.create("btr/ana", "BTR", 2027, "h", {"GRU": {"records": {}, "errors": []}})

    def enqueue(agent):
        return lambda year, key: repo.enqueue(task=TASK, payload={}, idempotency_key=key, target_agent_id=agent, **options)

    def drop_link():
        with repo._transaction(immediate=True) as db:
            db.execute("UPDATE op380_units SET job=NULL WHERE run=?", (run,))

    def job():
        return runs.get(run, "btr/ana")["units"][0]["job"]

    runs.queue(run, "GRU", "btr/ana", "agent-a", enqueue("agent-a"))
    first = job()
    drop_link()
    runs.queue(run, "GRU", "btr/ana", "agent-a", enqueue("agent-a"))
    assert job() == first  # Ainda na fila: retoma a mesma tarefa, sem duplicar.
    drop_link()
    with pytest.raises(ValueError, match="agente original"):
        runs.queue(run, "GRU", "btr/ana", "agent-b", enqueue("agent-b"))
    leased = repo.claim(agent_id="agent-a", capabilities={TASK}, lease_seconds=60)
    repo.complete(agent_id="agent-a", job_id=first, lease_token=leased["lease_token"], succeeded=False,
                  error_message="falhou")
    runs.queue(run, "GRU", "btr/ana", "agent-b", enqueue("agent-b"))
    assert job() != first and repo.get_job(job())["target_agent_id"] == "agent-b"


@pytest.mark.parametrize("outcome,state", [
    ("FAILED", "CONFERIR"), ("NAO_CONFIRMADA", "NAO_CONFIRMADA"), ("DIVERGENTE", "DIVERGENTE"),
])
def test_query_retry_never_reopens_a_financial_write(tmp_path, outcome, state):
    repo, run = prepared(tmp_path)
    runs, owner = BudgetRuns(repo), "rod/operador"
    keys = []

    def enqueue(payload, key):
        keys.append(key)
        return repo.enqueue(task=OP380_WRITE, payload={}, idempotency_key=key, target_agent_id="agent", max_attempts=1)

    client = SimpleNamespace(agent_id="agent", session_binding="z" * 48, identity_payload=dict)

    def assert_blocked():
        assert op380.queue_units(client, owner, runs, runs.get(run, owner)) == {}
        with pytest.raises(ValueError):
            runs.queue(run, "CWB", owner, "agent", lambda *_: pytest.fail("Consulta sobre gravação"))
        with repo._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM local_agent_jobs").fetchone()[0] == len(set(keys))

    step = runs.get(run, owner)["units"][0]
    assert_blocked()  # AUTORIZADA
    job = runs.queue_write(run, "CWB", owner, "agent", step["preview"], enqueue)
    assert runs.queue_write(run, "CWB", owner, "agent", step["preview"], enqueue) == job
    assert_blocked()  # AGUARDANDO_GRAVACAO
    result = {"status": "FAILED"} if outcome == "FAILED" else {
        "status": "SUCCEEDED", "result": {"op380_write_state": outcome, "op380_grid": grid()}}
    runs.sync_writes(runs.get(run, owner), lambda _: result)
    assert runs.get(run, owner)["units"][0]["state"] == state
    assert_blocked()
    with pytest.raises(ValueError):
        runs.queue_write(run, "CWB", owner, "agent", step["preview"], enqueue)
    assert keys == [f"op380-write:{run}:CWB"]


@pytest.mark.skipif(os.getenv("NEXUS_OP380_CHROMIUM_TEST") != "1", reason="Requer Chromium e loopback local.")
def test_button_creates_new_queries_after_a_new_login(stack):
    from playwright.sync_api import sync_playwright

    run, _ = fail_first_attempt(stack)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(stack.address + "/login")
        unit = page.locator("#unidade")
        assert unit.input_value() == "CWB"  # ROD mantém a sugestão.
        page.locator("#dominio").select_option("BTR")
        assert unit.input_value() == ""
        page.locator("#dominio").select_option("ROD")
        assert unit.input_value() == "CWB"
        ssw, _ = stack.login("BTR", "MTZ", "MTZ")
        page.context.add_cookies([{"name": item.name, "value": item.value, "url": stack.address}
                                  for item in stack.web.cookies])
        page.goto(f"{stack.address}/op380/{run}")
        page.locator("#budget-error").get_by_text("GRU, MDZ, MTZ · O SSW pediu nova autenticação", exact=False).wait_for()
        if os.getenv("NEXUS_OP380_SCREENSHOTS"):
            page.screenshot(path=Path(os.environ["NEXUS_OP380_SCREENSHOTS"]) / "op380-falha.png", full_page=True)
        page.get_by_role("button", name="Simular unidades pendentes").click()
        page.get_by_text("3 de 3 unidades em processamento.").wait_for()
        assert page.locator("#budget-error").is_hidden()
        assert stack.work("BTR") == 3 and len(stack.jobs()) == 6
        page.get_by_text("3 de 3 unidades com consulta concluída.").wait_for()
        assert page.locator("#budget-error").is_hidden()
        browser.close()
