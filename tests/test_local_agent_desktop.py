import os
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

from modules.local_agent.desktop import AgentWindow, establish_instance


def test_close_hides_window_without_stopping_worker(monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from modules.local_agent import desktop_prefs
    monkeypatch.setattr(desktop_prefs, "path", lambda: tmp_path / "desktop.json")
    monkeypatch.setattr(AgentWindow, "check_release", lambda self: None)
    monkeypatch.setattr(AgentWindow, "check_identity", lambda self: None)
    app = QApplication.instance() or QApplication([])
    runtime = SimpleNamespace(
        client=SimpleNamespace(settings=SimpleNamespace(agent_id="paired-test", server_url="https://nexus.invalid"),
                               last_contact_at=None, last_latency_ms=None, permissions=[]),
        status="Conectado", current_task=None, current_context=None, history=[],
        stop_event=threading.Event(), identity="rod/test",
        remote_auth=SimpleNamespace(proxy_needs_configuration=False),
    )
    window = AgentWindow(runtime, None)
    window.show()
    app.processEvents()
    assert window.isVisible()
    window.close()
    assert not window.isVisible()
    assert not runtime.stop_event.is_set()
    window.tray.hide()
    window.timer.stop()
    window.release_timer.stop()


def test_second_launch_signals_existing_instance(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app, server = establish_instance("NexusAgentTestInstance")
    assert server is not None
    try:
        _, second = establish_instance("NexusAgentTestInstance")
        assert second is None
        app.processEvents()
        assert server.hasPendingConnections()
        server.nextPendingConnection().deleteLater()
    finally:
        server.close()
