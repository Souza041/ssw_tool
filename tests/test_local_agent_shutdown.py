"""Encerramento: Chromium do agente, tarefa ativa, fim de sessão do Windows e pacote onedir."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from modules.local_agent import lifecycle
from ssw import browser_transport

ROOT = Path(__file__).resolve().parents[1]
CLOSEAPP, LOGOFF = lifecycle.ENDSESSION_CLOSEAPP, 0x80000000


class FakePage:
    url = "https://tms.ssw.inf.br/bin/ssw0422"

    def goto(self, *_a, **_k):
        return None

    def locator(self, _selector):
        return SimpleNamespace(count=lambda: 0)

    def wait_for_timeout(self, milliseconds):
        time.sleep(milliseconds / 5000)


@pytest.fixture
def browser(monkeypatch):
    """Playwright falso cujo fechamento demora, como o Chromium real."""
    state = SimpleNamespace(events=[], login=threading.Event(), waiting=threading.Event())

    def slow_close():
        time.sleep(0.3)
        state.events.append("browser")

    chromium = SimpleNamespace(
        on=lambda *_: None, close=slow_close,
        new_context=lambda **_: SimpleNamespace(new_page=FakePage, close=lambda: state.events.append("context")))
    manager = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: chromium),
                              stop=lambda: state.events.append("driver"))
    module = SimpleNamespace(sync_playwright=lambda: SimpleNamespace(start=lambda: manager))
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=module))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    monkeypatch.setattr(browser_transport, "_load_playwright_proxy", lambda: None)
    monkeypatch.setattr(browser_transport, "_shutting_down", threading.Event())
    monkeypatch.setattr(browser_transport, "_registry", {})
    original = browser_transport._BrowserWorker._await_human_login
    monkeypatch.setattr(browser_transport._BrowserWorker, "_await_human_login",
                        lambda self, page: None if state.login.is_set() else (state.waiting.set(), original(self, page)))
    yield state
    browser_transport.shutdown_browsers(5)


def login(**extra):
    return browser_transport.authenticated_browser_transport(
        domain="ROD", user="alice", unit="CWB", base_url="https://tms.ssw.inf.br", **extra)


def pending_login(browser):
    failure = []

    def run():
        try:
            login()
        except Exception as exc:
            failure.append(str(exc))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert browser.waiting.wait(5)
    return thread, failure


def test_close_returns_only_after_chromium_and_driver_finished(browser):
    browser.login.set()
    transport = login()
    transport.shutdown()
    assert browser.events == ["context", "browser", "driver"]
    assert not browser_transport._live_workers


def test_pending_login_is_cancelled_without_waiting_for_the_registry_lock(browser):
    thread, failure = pending_login(browser)
    started = time.monotonic()
    browser_transport.cancel_pending_logins()
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - started < 4
    assert failure == [browser_transport.LOGIN_CANCELLED]
    assert browser.events == ["context", "browser", "driver"]
    with pytest.raises(browser_transport.SSWBrowserAuthenticationError, match="encerrado"):
        login()


def test_cancelling_logins_keeps_the_session_in_use(browser):
    browser.login.set()
    transport = login()
    browser_transport.cancel_pending_logins()
    assert transport.valid and browser.events == []
    assert browser_transport.shutdown_browsers(5)
    assert browser.events == ["context", "browser", "driver"]


def make_runtime(task=None):
    return SimpleNamespace(stop_event=threading.Event(), current_task=task)


def test_normal_exit_waits_for_the_running_task_before_closing_chromium(browser):
    browser.login.set()
    transport = login()
    runtime, seen = make_runtime("ssw.manual.op380.write"), []

    def work():
        runtime.stop_event.wait()
        time.sleep(0.6)
        seen.append(transport.valid)
        runtime.current_task = None

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    assert lifecycle.drain(runtime, worker, idle_timeout=0.3)
    assert seen == [True]
    assert browser.events == ["context", "browser", "driver"]


def test_windows_shutdown_when_idle_closes_chromium_and_exits(browser):
    browser.login.set()
    login()
    runtime, codes = make_runtime(), []
    lifecycle.end_session(runtime, None, exit_process=codes.append)
    assert codes == [0] and runtime.stop_event.is_set()
    assert browser.events == ["context", "browser", "driver"]


@pytest.mark.parametrize("task", ["ssw.manual.incidentes_op930", "ssw.manual.op380.write"])
def test_windows_shutdown_never_closes_chromium_under_a_running_task(browser, task):
    """Fechar o navegador faria o handler gravar falha e invalidaria o checkpoint."""
    browser.login.set()
    transport = login()
    codes, started = [], time.monotonic()
    lifecycle.end_session(make_runtime(task), None, exit_process=codes.append)
    assert codes == [0] and transport.valid and browser.events == []
    assert time.monotonic() - started < 5  # Limite do Windows antes de sinalizar bloqueio.


def test_windows_shutdown_is_bounded_when_worker_and_login_are_stuck(browser):
    pending_login(browser)
    worker = threading.Thread(target=time.sleep, args=(20,), daemon=True)
    worker.start()
    codes, started = [], time.monotonic()
    lifecycle.end_session(make_runtime(), worker, exit_process=codes.append)
    assert codes == [0] and time.monotonic() - started < 5


@pytest.mark.parametrize("task,lparam,expected", [
    (None, 0, 1), ("op", 0, 1), ("op", LOGOFF, 1), (None, CLOSEAPP, 1), ("op", CLOSEAPP, 0),
])
def test_only_the_installer_waits_for_a_task(task, lparam, expected):
    handler = lifecycle.SessionEndHandler(make_runtime(task), None, finish=lambda *_: pytest.fail("cedo"))
    assert handler.handle(lifecycle.WM_QUERYENDSESSION, 0, lparam) == expected


def test_cancelled_session_end_keeps_the_agent_running():
    calls = []
    handler = lifecycle.SessionEndHandler(make_runtime(), None, finish=lambda *a: calls.append(a))
    assert handler.handle(lifecycle.WM_ENDSESSION, 0, 0) == 0 and not calls
    assert handler.handle(lifecycle.WM_ENDSESSION, 1, 0) == 0 and len(calls) == 1
    assert handler.handle(0x0010, 0, 0) is None


@pytest.mark.skipif(os.name != "nt", reason="Job Object é exclusivo do Windows")
def test_only_own_children_die_with_the_agent():
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    outsider = subprocess.Popen(sleeper)
    code = ("import subprocess,sys,time;from modules.local_agent import lifecycle as l;"
            "assert l.contain_child_processes();"
            f"p=subprocess.Popen({sleeper!r});print(p.pid,flush=True);time.sleep(60)")
    agent = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        child = int(agent.stdout.readline())
        assert not lifecycle.wait_process_exit(child, 0.2)
        agent.kill()
        assert lifecycle.wait_process_exit(child, 10)
        assert outsider.poll() is None
    finally:
        agent.kill()
        outsider.kill()


def test_package_is_onedir_and_installer_keeps_user_data():
    spec = (ROOT / "deploy/local_agent/NexusAgent.spec").read_text(encoding="utf-8")
    setup = (ROOT / "deploy/local_agent/NexusAgentSetup.iss").read_text(encoding="utf-8")
    assert "exclude_binaries=True" in spec and "COLLECT(" in spec
    assert "dist\\NexusAgent\\*" in setup and "recursesubdirs" in setup
    assert "taskkill" not in setup.casefold()
    removed = [line for line in setup.splitlines() if line.startswith("Type:")]
    assert removed and all('Name: "{app}\\_internal"' in line for line in removed)


# --- Janela Qt -------------------------------------------------------------

@pytest.fixture
def window(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from modules.local_agent import desktop, desktop_prefs
    monkeypatch.setattr(desktop_prefs, "path", lambda: tmp_path / "desktop.json")
    monkeypatch.setattr(desktop.AgentWindow, "check_release", lambda self: None)
    monkeypatch.setattr(desktop.AgentWindow, "check_identity", lambda self: None)
    monkeypatch.setattr(browser_transport, "_shutting_down", threading.Event())
    app = QApplication.instance() or QApplication([])
    runtime = SimpleNamespace(
        client=SimpleNamespace(settings=SimpleNamespace(agent_id="t", server_url="https://nexus.invalid"),
                               last_contact_at=None, last_latency_ms=None, permissions=[]),
        status="Conectado", current_task=None, current_context=None, history=[],
        stop_event=threading.Event(), identity="rod/test")

    def work():
        runtime.stop_event.wait()
        while runtime.current_task:
            time.sleep(0.02)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    item = desktop.AgentWindow(runtime, worker)
    yield SimpleNamespace(app=app, window=item, runtime=runtime, desktop=desktop)
    runtime.current_task = None
    runtime.stop_event.set()
    item.tray.hide()
    item.timer.stop()
    item.release_timer.stop()


def pump(app, condition, seconds=10):
    limit = time.monotonic() + seconds
    while not condition() and time.monotonic() < limit:
        app.processEvents()
        time.sleep(0.01)
    return condition()


def test_tray_exit_keeps_window_responsive_until_task_finishes(window):
    window.runtime.current_task = "ssw.op001.nfd"
    window.window.quit()
    window.window.quit()
    assert not pump(window.app, lambda: window.window.finished, 0.6)
    assert "Encerrando" in window.window.status.text()
    window.runtime.current_task = None
    assert pump(window.app, lambda: window.window.finished)


@pytest.mark.skipif(os.name != "nt", reason="Mensagens de sessão do Windows")
@pytest.mark.skipif(os.environ.get("QT_QPA_PLATFORM") == "offscreen", reason="Exige janela nativa")
def test_native_window_receives_session_end_even_when_never_shown(window):
    import ctypes
    from ctypes import wintypes
    calls = []
    window.window.session_end.finish = lambda *args: calls.append(args)
    send = ctypes.windll.user32.SendMessageW
    send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    if window.app.platformName() != "windows":
        pytest.skip("plataforma Qt sem HWND")
    handle = int(window.window.winId())
    assert not window.window.isVisible()
    assert send(handle, lifecycle.WM_QUERYENDSESSION, 0, 0) == 1
    window.runtime.current_task = "op"
    assert send(handle, lifecycle.WM_QUERYENDSESSION, 0, CLOSEAPP) == 0
    assert send(handle, lifecycle.WM_QUERYENDSESSION, 0, 0) == 1
    assert not calls
    send(handle, lifecycle.WM_ENDSESSION, 1, 0)
    assert len(calls) == 1


@pytest.mark.parametrize("task,code", [("op", 2), (None, 0)])
def test_installer_request_is_refused_during_a_task(window, monkeypatch, task, code):
    desktop, name = window.desktop, f"NexusShutdownTest{os.getpid()}{code}"
    monkeypatch.setattr(lifecycle, "wait_process_exit", lambda pid, _t: pid == os.getpid())
    _, server = desktop.establish_instance(name)
    window.runtime.current_task = task
    desktop.serve_instance(server, window.window)
    client = ("import os,sys;sys.path.append(sys.argv[2]);from modules.local_agent import desktop,lifecycle;"
              "lifecycle.wait_process_exit=lambda p,t:True;sys.exit(desktop.request_shutdown(sys.argv[1]))")
    import PySide6
    process = subprocess.Popen([sys.executable, "-c", client, name, str(Path(PySide6.__file__).parents[1])], cwd=ROOT)
    try:
        assert pump(window.app, lambda: process.poll() is not None, 20)
        assert process.returncode == code
        assert window.window.closing is (task is None)
    finally:
        process.kill()
        server.close()


def test_shutdown_request_without_running_agent_succeeds():
    desktop = pytest.importorskip("modules.local_agent.desktop")
    assert desktop.request_shutdown(f"NexusInexistente{os.getpid()}") == 0


def test_installer_only_terminates_its_own_leftover_bootloader():
    setup = (ROOT / "deploy/local_agent/NexusAgentSetup.iss").read_text(encoding="utf-8")
    legacy = setup[setup.index("function StopLegacyAgent"):setup.index("function StopAgent")]
    # Com o agente ativo pede a saída pela bandeja; nunca encerra uma tarefa em andamento.
    assert legacy.index("WaitNamedPipe") < legacy.index("exit;") < legacy.index("Terminate()")
    assert "CompareText(Item.ExecutablePath, ExpandConstant('{app}\\NexusAgent.exe')) = 0" in legacy
    assert "chrome" not in setup.casefold()
