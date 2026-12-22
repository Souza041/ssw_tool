"""Vários perfis SSW no mesmo computador: migração, troca, isolamento e recuperação pela VPS."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests

from modules.local_agent import activity_history, lifecycle, profiles, windows_app
from modules.local_agent.config import OP380_AUTHORIZE, OP380_WRITE
from modules.local_agent.repository import LocalAgentRepository
from modules.local_agent.op930_workspace import OP930Workspace
from modules.local_agent.windows_credentials import load_config, protect_token, save_config, unprotect_token
from ssw import browser_transport
from tests.test_local_agent_remote_auth_flow import CEILING, flow  # noqa: F401
from tests.test_local_agent_shutdown import browser  # noqa: F401

pytestmark = pytest.mark.skipif(os.name != "nt", reason="O agente com perfis e DPAPI é exclusivo do Windows")
ROOT = Path(__file__).resolve().parents[1]
OP930 = "ssw.manual.incidentes_op930"


class HttpSession:
    """requests.Session mínimo sobre a API real do Nexus."""
    trust_env, proxies, verify, cert = False, {}, True, None

    def __init__(self, http):
        self.http = http

    def _send(self, method, url, *, headers=None, json=None, timeout=None):
        reply = self.http.request(method, "/" + url.split("/", 3)[3], headers=headers, json=json)
        response = requests.Response()
        response.status_code, response._content = reply.status_code, reply.content
        return response

    def get(self, url, **options):
        return self._send("GET", url, **options)

    def post(self, url, **options):
        return self._send("POST", url, **options)

    def close(self):
        pass

    __enter__ = lambda self: self

    def __exit__(self, *_):
        return None


@pytest.fixture
def pc(flow, browser, tmp_path, monkeypatch):  # noqa: F811
    """Computador com o agente real, a API real do Nexus e um Chromium simulado."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(profiles, "_active_directory", None)
    for name in [key for key in os.environ if key.startswith(("NEXUS_LOCAL_AGENT_", "NEXUS_SSW_"))]:
        monkeypatch.delenv(name)
    environment = dict(os.environ)
    monkeypatch.setenv("NEXUS_SSW_ALLOWED_DOMAINS", "ROD,BTR")
    monkeypatch.setattr("modules.local_agent.routes.individual_permission_ceiling", lambda _: CEILING)
    monkeypatch.setattr(windows_app, "_proxy_session", lambda *_: HttpSession(flow.http))
    monkeypatch.setattr(windows_app, "OFFICIAL_SERVER", "https://testserver")
    monkeypatch.setattr(windows_app, "_prepare_individual_proxy", lambda **_: True)
    monkeypatch.setattr(browser_transport._BrowserWorker, "_confirm_authenticated_identity",
                        lambda self, *_: setattr(self, "observed_unit", "CWB"))
    monkeypatch.setattr(browser_transport._BrowserWorker, "_minimize_window", staticmethod(lambda *_: True))
    monkeypatch.setattr(browser_transport._BrowserWorker, "_probe", lambda *_: True)
    browser.login.set()

    class Client:
        def __init__(self, **options):
            self.options = options

        def login(self):
            browser_transport.authenticated_browser_transport(
                domain=self.options["dominio"], user=self.options["usuario"], unit=self.options["unidade"],
                session_binding=self.options["session_binding"], base_url="https://tms.ssw.inf.br")

        def open_menu(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("ssw.client.SSWClient", Client)
    root = tmp_path / "local" / "Nexus" / "Agent"
    key = flow.repo.rotate_registration_key(actor="rod/admin")
    started = []

    def device(identity=None):
        item = flow.repo.register_device(key=key, machine_name="pc", source=uuid4().hex)
        if identity:
            assert flow.repo.bind_provisional_agent(agent_id=item["agent_id"], token_identity=identity, ceiling=CEILING)
        return item

    def config(item, **extra):
        return {"server_url": "https://testserver", "agent_id": item["agent_id"],
                "token_dpapi": protect_token(item["token"]), "tasks": [], **extra}

    def legacy(identity="rod/alice"):
        item = device(identity)
        save_config(root / "config.json", config(item, identity=identity))
        return item

    def add(identity=None):
        item, profile = device(identity), profiles.new_profile()
        extra = {"identity": identity} if identity else {"registration_pending": True}
        save_config(profile.config_path, config(item, **extra))
        return SimpleNamespace(**item, id=profile.id, directory=profile.directory)

    def start(runtime):
        runtime.poll_seconds = 0.02
        worker = threading.Thread(target=runtime.run, daemon=True)
        worker.start()
        started.append((runtime, worker))
        return worker

    def login(dominio, usuario="alice", agent_id="", binding="b"):
        request = SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": binding * 48},
                                  url=SimpleNamespace(path="/login"))
        response = flow.web.login_run(request, dominio=dominio, usuario=usuario, unidade="CWB",
                                      agent_id=agent_id, login_csrf="csrf", cpf="", senha="")
        return None if response.status_code == 303 else response.context["error"]

    yield SimpleNamespace(repo=flow.repo, http=flow.http, root=root, device=device, legacy=legacy, add=add,
                          start=start, login=login, config=config, browser=browser)
    for runtime, worker in started:
        runtime.stop_event.set()
        worker.join(5)
    windows_app._configure_logging(tmp_path)  # Libera os logs dos perfis.
    os.environ.clear()
    os.environ.update(environment)


def wait(condition, seconds=10):
    limit = time.monotonic() + seconds
    while not condition() and time.monotonic() < limit:
        time.sleep(0.02)
    assert condition()


def open_current(pc):
    runtime = windows_app.open_profile(profiles.current())
    return runtime, pc.start(runtime)


# --- migração --------------------------------------------------------------------------------

def test_existing_pairing_becomes_a_profile_without_touching_any_file(pc):
    rod = pc.legacy()
    (pc.root / "op930-checkpoints").mkdir()
    (pc.root / "op930-checkpoints" / "estado").write_text("rod")
    (pc.root / "activity.json").write_text(json.dumps([{"at": "a", "task": "t", "state": "completed"}]))
    (pc.root / "desktop.json").write_text("{}")
    before = {path: path.read_bytes() for path in pc.root.rglob("*") if path.is_file()}

    profile = profiles.current()
    assert (profile.id, profile.identity, profile.agent_id) == ("principal", "rod/alice", rod["agent_id"])
    runtime, _ = open_current(pc)
    wait(lambda: runtime.status == "Conectado")
    assert runtime._server_active_jobs() == 0
    assert runtime.client.settings.token == rod["token"]
    assert [row["task"] for row in runtime.history] == ["t"]
    assert profiles.profile_directory() == pc.root
    assert {path: path.read_bytes() for path in before} == before


def test_adding_btr_keeps_rod_and_both_survive_restart(pc):
    rod = pc.legacy()
    original = (pc.root / "config.json").read_bytes()
    runtime, worker = open_current(pc)
    wait(lambda: runtime.status == "Conectado")
    assert pc.login("ROD") is None

    btr = pc.add()
    changed = windows_app.change_profile(runtime, worker, btr.id)
    assert changed.runtime and not changed.message and not changed.quit
    pc.start(changed.runtime)
    wait(lambda: pc.repo.agent_online(btr.agent_id, offline_seconds=60))
    assert pc.login("BTR", agent_id=btr.agent_id) is None
    wait(lambda: changed.runtime.identity == "btr/alice" and not changed.runtime.pending_registration)

    # Reinício: o perfil em uso é lembrado e os dois pareamentos continuam válidos.
    assert profiles.current().id == btr.id and profiles.current().identity == "btr/alice"
    assert [item.identity for item in profiles.list_profiles()] == ["rod/alice", "btr/alice"]
    assert (pc.root / "config.json").read_bytes() == original
    for item, identity in ((rod, "rod/alice"), (vars(btr), "btr/alice")):
        assert pc.repo.permission_state(item["agent_id"], CEILING)["identity_key"] == identity
    tokens = [unprotect_token(load_config(item.config_path)["token_dpapi"]) for item in profiles.list_profiles()]
    assert tokens == [rod["token"], btr.token]


# --- isolamento ------------------------------------------------------------------------------

def test_switch_closes_every_browser_and_never_reuses_a_session(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    runtime, worker = open_current(pc)
    wait(lambda: runtime.status == "Conectado")
    assert pc.login("ROD") is None
    rod_browser = next(iter(browser_transport._registry.values()))
    assert len(browser_transport.browser_session_snapshot()) == 1

    changed = windows_app.change_profile(runtime, worker, btr.id)
    assert not worker.is_alive() and not rod_browser.valid
    assert pc.browser.events.count("browser") == 1
    assert browser_transport.browser_session_snapshot() == []
    pc.start(changed.runtime)
    wait(lambda: changed.runtime.status == "Conectado")
    # Mesmo vínculo web e mesmo nome de usuário: a sessão de BTR é um Chromium novo.
    assert pc.login("BTR") is None
    [identity] = browser_transport._registry
    assert identity.domain.upper() == "BTR" and browser_transport._registry[identity] is not rod_browser
    back = windows_app.change_profile(changed.runtime, None, "principal").runtime
    assert back.identity == "rod/alice" and browser_transport.browser_session_snapshot() == []


def test_session_binding_is_single_use_and_never_locks_the_other_profile(pc):
    rod, btr = pc.legacy(), pc.add("btr/alice")
    request = SimpleNamespace(session={"login_csrf": "csrf", "remote_auth_binding": "b" * 48},
                              url=SimpleNamespace(path="/login"))
    runtime, worker = open_current(pc)
    wait(lambda: runtime.status == "Conectado")
    from web import routes
    reply = routes.login_run(request, dominio="ROD", usuario="alice", unidade="CWB", agent_id="",
                             login_csrf="csrf", cpf="", senha="")
    assert reply.status_code == 303 and request.session["remote_auth_binding"] != "b" * 48
    assert windows_app.change_profile(runtime, worker, btr.id).runtime
    # Mesmo que um vínculo repetido chegue pelo outro agente, a comunicação dele não falha.
    report = [{"session_binding": "b" * 48, "state": "authenticated", "observed_unit": "CWB"}]
    for agent in (rod["agent_id"], btr.agent_id):
        pc.repo.poll(agent_id=agent, capabilities=CEILING, lease_seconds=60, paired_ceiling=CEILING,
                     agent_version="0.2.24", sessions=report)
    status = lambda agent: pc.repo.session_status(agent_id=agent, session_binding="b" * 48, offline_seconds=60)["state"]
    assert status(btr.agent_id) == "authenticated" and status(rod["agent_id"]) == "connecting"


def test_portal_tells_which_profile_to_open(pc, monkeypatch):
    pc.legacy()
    monkeypatch.setattr(LocalAgentRepository, "agent_online", lambda *_, **__: False)
    assert "selecione o perfil ROD/alice" in pc.login("ROD")


def test_profile_refuses_login_of_another_identity(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    waiting = pc.add()
    runtime = windows_app.open_profile(profiles.find(btr.id))
    assert runtime._refuse_identity("btr/alice") is None
    assert runtime._refuse_identity("rod/alice") == "profile_mismatch"
    pending = windows_app.open_profile(profiles.find(waiting.id))
    assert pending._refuse_identity("rod/alice") == "profile_already_exists"
    assert pending._refuse_identity("btr/novo") is None

    pc.start(pending)
    wait(lambda: pc.repo.agent_online(waiting.agent_id, offline_seconds=60))
    assert "nao confirmou" in pc.login("ROD", agent_id=waiting.agent_id)
    assert browser_transport._registry == {}
    assert pc.repo.provisional_agent_id(waiting.agent_id)


def test_history_checkpoints_and_log_belong_to_one_profile(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    rod = windows_app.open_profile(profiles.find("principal"))
    rod._on_event("completed", "tarefa.rod", None)
    OP930Workspace(str(uuid4()))
    windows_app.logging.getLogger("modules.local_agent.executor").info("linha-rod")

    other = windows_app.open_profile(profiles.find(btr.id))
    windows_app.logging.getLogger("modules.local_agent.executor").info("linha-btr")
    assert other.history == [] and activity_history.history_path().parent == btr.directory
    assert not (btr.directory / "op930-workspaces").exists()
    other._on_event("completed", "tarefa.btr", None)
    logs = [(folder / "agent.log").read_text(encoding="utf-8") for folder in (pc.root, btr.directory)]
    assert "linha-rod" in logs[0] and "linha-btr" not in logs[0]
    assert "linha-btr" in logs[1] and "linha-rod" not in logs[1]
    assert [row["task"] for row in windows_app.open_profile(profiles.find("principal")).history] == ["tarefa.rod"]


def test_paused_op930_resumes_only_in_its_own_profile(pc, monkeypatch):
    pc.legacy()
    btr = pc.add("btr/alice")
    windows_app.open_profile(profiles.find("principal"))
    workspace = OP930Workspace(str(uuid4()))
    workspace.initialize({"session_binding": "a" * 48, "dominio": "ROD"}, "lease", "agente")
    workspace.put("status", "pausado")
    assert len(OP930Workspace.pending()) == 1
    windows_app.open_profile(profiles.find(btr.id))
    assert OP930Workspace.pending() == []
    windows_app.open_profile(profiles.find("principal"))
    assert [item.job_id for item in OP930Workspace.pending()] == [workspace.job_id]


# --- tarefa ativa ----------------------------------------------------------------------------

def test_switch_is_refused_while_a_job_runs_and_the_job_finishes(pc):
    rod = pc.legacy()
    btr = pc.add("btr/alice")
    runtime, worker = open_current(pc)
    running, release = threading.Event(), threading.Event()

    def handler(payload, context):
        running.set()
        assert release.wait(20)
        return {"ok": True}

    runtime.executor.registry._handlers["system.ping"] = handler
    wait(lambda: runtime.client.permission_revision is not None)
    job = pc.repo.enqueue(task="system.ping", payload={}, target_agent_id=rod["agent_id"])
    assert running.wait(10)
    assert runtime._server_active_jobs() == 1
    for options in ({"target": btr.id}, {"unlink": True}):
        refused = windows_app.change_profile(runtime, worker, **options)
        assert refused.runtime is None and "tarefa em andamento" in refused.message and not refused.quit
    assert worker.is_alive() and not runtime.stop_event.is_set() and profiles.current().id == "principal"
    release.set()
    wait(lambda: pc.repo.get_job(job)["status"] == "SUCCEEDED")
    assert windows_app.change_profile(runtime, worker, btr.id).runtime.identity == "btr/alice"


def test_switch_is_refused_while_a_human_login_is_open(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    runtime = windows_app.open_profile(profiles.current())
    with runtime.cycle_lock:
        assert "login SSW" in runtime.stop_if_idle(timeout=0.1)
    assert not runtime.stop_event.is_set()
    assert windows_app.change_profile(runtime, None, btr.id).runtime


def test_paused_job_blocks_the_switch_until_the_server_says_otherwise(pc, monkeypatch):
    pc.legacy()
    runtime = windows_app.open_profile(profiles.current())
    workspace = OP930Workspace(str(uuid4()))
    workspace.initialize({"session_binding": "a" * 48}, "lease", "agente")
    for active, blocked in ((1, True), (None, True), (0, False)):
        monkeypatch.setattr(runtime, "_server_active_jobs", lambda active=active: active)
        assert bool(runtime.stop_if_idle(timeout=1)) is blocked
        assert runtime.stop_event.is_set() is not blocked


def test_server_counts_running_and_paused_jobs(tmp_path):
    from datetime import timedelta
    from tests.test_op930_durable_execution import AGENT, START, _leased_job

    repo, job_id, _ = _leased_job(tmp_path)
    count = lambda **delta: repo.active_job_count(AGENT, now=START + timedelta(**delta))
    assert count(seconds=1) == 1 and count(hours=5) == 1  # Pausada: o lease venceu, a retomada ainda vale.
    assert count(hours=13) == 0 and repo.active_job_count("outro", now=START) == 0
    repo.request_cancel(job_id, now=START + timedelta(hours=1))
    assert count(hours=5) == 0


# --- desvincular e falhas --------------------------------------------------------------------

def test_unlinking_one_profile_preserves_the_other(pc):
    rod = pc.legacy()
    btr = pc.add("btr/alice")
    runtime = windows_app.open_profile(profiles.find(btr.id))
    profiles.select(btr.id)
    changed = windows_app.change_profile(runtime, None, unlink=True)
    assert changed.runtime.identity == "rod/alice" and "preservados" in changed.message and not changed.quit
    assert not pc.repo.agent_access_active(btr.agent_id) and pc.repo.agent_access_active(rod["agent_id"])
    assert [item.id for item in profiles.list_profiles()] == ["principal"]
    [entry] = [row for row in pc.repo.access_audit() if row["action"] == "revoke-agent"]
    assert (entry["identity_key"], entry["agent_id"], entry["actor"]) == ("btr/alice", btr.agent_id, "local-agent")

    last = windows_app.change_profile(changed.runtime, None, unlink=True)
    assert last.quit and last.runtime is None and profiles.list_profiles() == []


def test_unlinking_the_original_pairing_preserves_btr(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    changed = windows_app.change_profile(windows_app.open_profile(profiles.current()), None, unlink=True)
    assert changed.runtime.identity == "btr/alice" and pc.repo.agent_access_active(btr.agent_id)
    assert profiles.current().id == btr.id


def test_failed_unlink_keeps_the_profile_working(pc, monkeypatch):
    rod = pc.legacy()
    runtime = windows_app.open_profile(profiles.current())
    monkeypatch.setattr(windows_app, "_unlink_on_server", lambda _: False)
    changed = windows_app.change_profile(runtime, None, unlink=True)
    assert "mantido" in changed.message and changed.runtime.client.settings.agent_id == rod["agent_id"]
    assert (pc.root / "config.json").is_file()


def test_unusable_target_returns_to_the_previous_profile(pc):
    pc.legacy()
    btr = pc.add("btr/alice")
    save_config(btr.directory / "config.json", {**load_config(btr.directory / "config.json"), "token_dpapi": "AAAA"})
    changed = windows_app.change_profile(windows_app.open_profile(profiles.current()), None, btr.id)
    assert changed.runtime.identity == "rod/alice" and "anterior foi mantido" in changed.message
    assert profiles.current().id == "principal" and profiles.profile_directory() == pc.root
    # No início do Windows, o token ilegível também não impede o uso do outro perfil.
    opened = windows_app._open_first_usable(profiles.find(btr.id), listed=True, defer_network=True)
    assert opened.identity == "rod/alice"


def test_stuck_browser_requires_a_new_process(pc, monkeypatch):
    pc.legacy()
    btr = pc.add("btr/alice")
    runtime = windows_app.open_profile(profiles.current())
    monkeypatch.setattr(lifecycle, "drain", lambda *_: False)
    changed = windows_app.change_profile(runtime, None, btr.id)
    assert changed.quit and changed.runtime is None and profiles.current().id == btr.id


def test_unreadable_or_foreign_folders_are_not_profiles(pc):
    pc.legacy()
    for name in ("..evil", "abc", "0123456789ab"):
        (pc.root / "profiles" / name).mkdir(parents=True)
    assert [item.id for item in profiles.list_profiles()] == ["principal"]
    (pc.root / "profiles" / "0123456789ab" / "config.json").write_text("{")
    profiles.select("0123456789ab")
    assert profiles.current().id == "principal"


def test_command_line_pairing_never_overwrites_an_existing_one(pc, monkeypatch):
    pc.legacy()
    original = (pc.root / "config.json").read_bytes()
    code = pc.repo.issue_recovery_code(identity_key="rod/alice", tasks=CEILING, operator="vps-cli:ti",
                                       reason="computador trocado", ttl_seconds=60)
    monkeypatch.setattr(windows_app, "_single_instance", lambda: None)
    monkeypatch.setattr(lifecycle, "contain_child_processes", lambda: True)
    monkeypatch.setattr(sys, "argv", ["agent", "--once", "--server-url", "https://testserver", "--pair-code", code])
    assert windows_app.main() == 0
    assert (pc.root / "config.json").read_bytes() == original
    assert len(profiles.list_profiles()) == 2 and profiles.current().identity == "rod/alice"


# --- recuperação administrativa --------------------------------------------------------------

def test_recovery_restores_the_same_permissions_without_a_web_session(pc):
    ceiling = CEILING | {OP380_AUTHORIZE, OP380_WRITE}
    rod = pc.legacy()
    pc.repo.change_identity_permission(identity_key="rod/alice", actor="t", task="ssw.op001.nfd",
                                       grant=False, ceiling=ceiling)
    pc.repo.revoke_agent(rod["agent_id"])
    issue = lambda: pc.repo.issue_recovery_code(identity_key="ROD/alice", tasks=ceiling, operator="vps-cli:ti",
                                                reason="perdeu o acesso administrativo", ttl_seconds=60)
    replaced, code = issue(), issue()
    pair = lambda value: pc.http.post("/api/local-agent/v1/pair", json={"code": value, "machine_name": "pc"})
    assert pair(replaced).status_code == 410
    result = pair(code).json()
    assert result["identity"] == "rod/alice"
    state = pc.repo.permission_state(result["agent_id"], ceiling)
    assert state["identity_key"] == "rod/alice"
    assert "ssw.op001.nfd" not in state["permissions"] and OP380_WRITE not in state["permissions"]
    assert pair(code).status_code == 410  # Uso único.
    # Código comum continua recusado quando há chave corporativa.
    common = pc.repo.create_pairing(identity_key="rod/alice", tasks=CEILING, created_by="recovery", ttl_seconds=60)
    assert pair(common).status_code == 410
    actions = [(row["actor"], row["action"]) for row in pc.repo.access_audit() if row["action"].startswith("recovery")]
    assert actions == [("vps-cli:ti", "recovery-redeemed"),
                       *[("vps-cli:ti", "recovery-issued: perdeu o acesso administrativo")] * 2]


def test_recovery_refuses_unknown_blocked_and_foreign_identities(pc):
    pc.legacy()
    issue = lambda identity, reason="motivo registrado": pc.repo.issue_recovery_code(
        identity_key=identity, tasks=CEILING, operator="ti", reason=reason, ttl_seconds=60)
    with pytest.raises(LookupError):
        issue("rod/desconhecido")
    with pytest.raises(ValueError):
        issue("xyz/alice")
    with pytest.raises(ValueError):
        issue("rod/alice", "curto")
    pc.repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    with pytest.raises(PermissionError):
        issue("rod/alice")


def test_recovery_command_is_audited(pc, tmp_path):
    rod = pc.legacy()
    pc.repo.set_nexus_account_disabled(identity_key="rod/alice", disabled=True)
    env_file = tmp_path / "agent.env"
    env_file.write_text("\n".join([
        "NEXUS_LOCAL_AGENT_ENABLED=true", "NEXUS_LOCAL_AGENT_PAIRING_ENABLED=true",
        f"NEXUS_LOCAL_AGENT_DB={pc.repo.database_path.as_posix()}",
        "NEXUS_LOCAL_AGENT_ALLOWED_TASKS=system.ping", "NEXUS_LOCAL_AGENT_PAIRED_TASKS=system.ping"]), encoding="utf-8")

    def cli(*arguments):
        return subprocess.run([sys.executable, str(ROOT / "scripts/nexus_local_agent_admin.py"),
                               "--env-file", str(env_file), *arguments], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8", "SUDO_USER": "tecnico"})

    status = cli("--status", "ROD/alice")
    assert status.returncode == 0, status.stderr
    assert "bloqueada: sim" in status.stdout and rod["agent_id"] in status.stdout
    assert cli("--recover", "ROD/alice").returncode == 2
    refused = cli("--recover", "ROD/alice", "--reason", "conta administrativa sem acesso")
    assert refused.returncode == 2 and "--unblock" in refused.stderr
    done = cli("--recover", "ROD/alice", "--reason", "conta administrativa sem acesso", "--unblock")
    assert done.returncode == 0, done.stderr
    code = re.search(r"[0-9A-F]{12}-[0-9A-F]{12}", done.stdout)[0]
    assert pc.http.post("/api/local-agent/v1/pair", json={"code": code, "machine_name": "pc"}).status_code == 201
    assert cli("--revoke", rod["agent_id"]).returncode == 0
    audit = [(row["actor"], row["action"]) for row in pc.repo.access_audit()][:4]
    assert audit == [("vps-cli:tecnico", "revoke-agent"), ("vps-cli:tecnico", "recovery-redeemed"),
                     ("vps-cli:tecnico", "recovery-issued: conta administrativa sem acesso"),
                     ("vps-cli:tecnico", "enable")]
    assert code not in json.dumps(pc.repo.access_audit())


# --- janela ----------------------------------------------------------------------------------

@pytest.fixture
def window(pc, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from modules.local_agent import desktop

    monkeypatch.setattr(desktop.AgentWindow, "check_release", lambda self: None)
    app = QApplication.instance() or QApplication([])
    messages = []
    monkeypatch.setattr(desktop.AgentWindow, "_inform", lambda self, message: messages.append(message))
    pc.legacy()
    pc.btr = pc.add("btr/alice")
    runtime, worker = open_current(pc)
    item = desktop.AgentWindow(runtime, worker)

    def pump(condition, seconds=15):
        limit = time.monotonic() + seconds
        while not condition() and time.monotonic() < limit:
            app.processEvents()
            time.sleep(0.01)
        assert condition()

    yield SimpleNamespace(ui=item, pump=pump, messages=messages, pc=pc, desktop=desktop, first=runtime)
    item.runtime.stop_event.set()
    item.worker.join(5)
    item.tray.hide()
    item.timer.stop()
    item.release_timer.stop()


def test_window_switches_profiles_and_blocks_during_a_task(window):
    ui = window.ui
    assert [ui.profile_select.itemText(index) for index in range(2)] == ["ROD · alice", "BTR · alice"]
    assert ui.profile_select.currentData() == "principal" and not ui.profile_use.isEnabled()
    ui.profile_select.setCurrentIndex(1)
    assert ui.profile_use.isEnabled() and ui.runtime is window.first  # Só escolher não troca.

    window.first.current_task = "ssw.op001.nfd"
    ui.refresh()
    assert not (ui.profile_use.isEnabled() or ui.profile_select.isEnabled() or ui.profile_add.isEnabled())
    window.first.current_task = None
    ui.refresh()

    ui.use_selected_profile()
    assert ui.switching and not ui.profile_use.isEnabled()
    window.pump(lambda: not ui.switching)
    assert ui.runtime.identity == "btr/alice" and ui.worker.is_alive() and window.first.stop_event.is_set()
    assert ui.session_end.runtime is ui.runtime and ui.session_end.worker is ui.worker
    assert window.pc.btr.agent_id in ui.pairing.text() and ui.profile_select.currentData() == window.pc.btr.id
    ui._show_identity(window.first, "rod/alice")  # Resposta atrasada do perfil anterior.
    assert ui.runtime.identity == "btr/alice" and window.messages == []


def test_quit_during_a_switch_waits_and_then_exits(window):
    ui = window.ui
    ui._change_profile(window.pc.btr.id)
    ui.quit()
    assert ui.quit_requested and not ui.closing
    window.pump(lambda: ui.finished)
    assert not ui.worker.is_alive() and browser_transport.browser_session_snapshot() == []


def test_add_profile_and_unlink_from_the_window(window, monkeypatch):
    ui, pc = window.ui, window.pc

    def register(path, parent=None):
        save_config(path, pc.config(pc.device(), registration_pending=True))

    monkeypatch.setattr(windows_app, "_interactive_pair", register)
    ui.add_profile()
    window.pump(lambda: not ui.switching)
    assert ui.runtime.pending_registration and "aguardando login" in ui.profile_select.currentText()
    assert len(profiles.list_profiles()) == 3
    ui.add_profile()
    assert "aguarda" in window.messages.pop() and len(profiles.list_profiles()) == 3

    boxes = window.desktop.QMessageBox
    monkeypatch.setattr(boxes, "question", lambda *_: boxes.No)
    ui.logout()
    assert not ui.switching
    monkeypatch.setattr(boxes, "question", lambda *_: boxes.Yes)
    ui.logout()
    window.pump(lambda: not ui.switching)
    assert "preservados" in window.messages.pop() and ui.runtime.identity == "rod/alice"
    assert [item.identity for item in profiles.list_profiles()] == ["rod/alice", "btr/alice"]
