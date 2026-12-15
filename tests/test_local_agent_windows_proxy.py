import json
import os
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from fastapi import HTTPException
from modules.local_agent import windows_app, windows_credentials, windows_proxy, routes
from modules.local_agent.config import INDIVIDUAL_AGENT_VERSION
from ssw import browser_transport
from ssw.browser_transport import _browser_launch_options, _load_playwright_proxy


def test_residential_wpad_absent_uses_direct_without_corporate_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path / 'config.json')
    monkeypatch.delenv('PROXY_SERVER', raising=False)
    monkeypatch.setattr(windows_app.urllib.request, 'getproxies', lambda: {})
    monkeypatch.setattr(windows_proxy, 'resolve_pac', lambda _: windows_proxy._autoproxy_failure(
        12180, autodetect=True, pac_url=None, static_proxy=None))
    session = windows_app._proxy_session()
    assert not session.trust_env
    assert session.proxies == {}


def test_corporate_mode_requires_a_proxy_when_wpad_is_absent(monkeypatch, tmp_path):
    from modules.local_agent import desktop_prefs
    monkeypatch.setattr(desktop_prefs, "load", lambda: {**desktop_prefs.DEFAULTS, "nexus_connection": "corporate"})
    monkeypatch.setattr(windows_app, "default_config_path", lambda: tmp_path / "config.json")
    monkeypatch.delenv("PROXY_SERVER", raising=False)
    monkeypatch.setattr(windows_app.urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(windows_proxy, "resolve_pac", lambda _: windows_proxy.WPAD_ABSENT)
    with pytest.raises(windows_proxy.ProxyResolutionError):
        windows_app._proxy_session()


def test_direct_mode_skips_proxy_discovery(monkeypatch):
    from modules.local_agent import desktop_prefs
    monkeypatch.setattr(desktop_prefs, "load", lambda: {**desktop_prefs.DEFAULTS, "nexus_connection": "direct"})
    monkeypatch.setattr(windows_proxy, "resolve_pac", lambda _: pytest.fail("PAC usado em modo direto"))
    monkeypatch.setattr(windows_app.urllib.request, "getproxies", lambda: pytest.fail("proxy consultado"))
    session = windows_app._proxy_session()
    assert not session.trust_env and session.proxies == {}


def test_pac_uses_existing_proxy_credentials_without_exposing_them(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, "default_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(windows_proxy, "resolve_pac", lambda _: "http://proxy.invalid:3128")
    monkeypatch.setattr(windows_app, "read_proxy_credentials", lambda _: ("corporate-user", "private password"))
    session = windows_app._proxy_session()
    assert session.proxies["https"] == "http://corporate-user:private%20password@proxy.invalid:3128"
    assert "private password" not in str(session.headers)


def test_network_change_rebuilds_nexus_session_on_worker(monkeypatch):
    from threading import Event
    sessions = []

    def new_session(_url):
        session = Mock()
        sessions.append(session)
        return session

    monkeypatch.setattr(windows_app, "_proxy_session", new_session)
    runtime = object.__new__(windows_app.AgentRuntime)
    runtime.stop_event = Event()
    runtime.network_changed = Event()
    runtime.status = "Conectando"
    runtime.pending_registration = False
    runtime.poll_seconds = 0
    previous = Mock()
    runtime.client = SimpleNamespace(settings=SimpleNamespace(server_url="https://nexus.invalid"),
                                     session=previous, permission_revision=None)
    runtime.remote_auth = SimpleNamespace(run_once=lambda: False, proxy_needs_configuration=False)
    calls = []

    def run_once():
        calls.append(True)
        if len(calls) == 1:
            runtime.network_changed.set()
        else:
            runtime.stop_event.set()
        return False

    runtime.executor = SimpleNamespace(run_once=run_once)
    runtime.run()
    assert len(sessions) == 2
    previous.close.assert_called_once()
    sessions[0].close.assert_called_once()
    assert runtime.client.session is sessions[1]


@pytest.mark.parametrize('error,pac,static', [(12166, None, None), (12180, 'http://pac.invalid', None),
                                               (12180, None, 'proxy.invalid:8080')])
def test_explicit_or_broken_proxy_policy_stays_fail_closed(error, pac, static):
    with pytest.raises(windows_proxy.ProxyResolutionError, match='WinHTTP'):
        windows_proxy._autoproxy_failure(error, autodetect=True, pac_url=pac, static_proxy=static)


def test_wpad_absent_preserves_explicit_environment_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path / 'config.json')
    monkeypatch.setattr(windows_app.urllib.request, 'getproxies', lambda: {'https': 'http://approved.invalid:3128'})
    monkeypatch.setattr(windows_proxy, 'resolve_pac', lambda _: windows_proxy.WPAD_ABSENT)
    session = windows_app._proxy_session()
    assert session.proxies['https'] == 'http://approved.invalid:3128'


def test_static_windows_proxy_preserves_bypass(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path / 'config.json')
    monkeypatch.setattr(windows_app.urllib.request, 'getproxies', lambda: {
        'https': 'http://approved.invalid:3128', 'no': '*.internal,localhost'})
    monkeypatch.setattr(windows_proxy, 'resolve_pac', lambda _: None)
    session = windows_app._proxy_session()
    assert session.proxies['https'] == 'http://approved.invalid:3128'
    assert session.proxies['no_proxy'] == '*.internal,localhost'


def test_ssw_direct_mode_never_uses_corporate_default(monkeypatch):
    from modules.local_agent import desktop_prefs
    monkeypatch.setattr(desktop_prefs, 'load', lambda: {**desktop_prefs.DEFAULTS, 'ssw_connection': 'direct'})
    monkeypatch.setattr(browser_transport, '_individual_proxy_provider', None)
    monkeypatch.setattr(windows_app, 'read_proxy_credentials', lambda _: pytest.fail('Unexpected credential lookup'))
    assert windows_app._prepare_individual_proxy(interactive=False)
    assert browser_transport._individual_proxy_provider() is None


@pytest.fixture
def proxy_vault(monkeypatch, tmp_path):
    vault = {}
    monkeypatch.setattr(browser_transport, "_individual_proxy_provider", None)
    monkeypatch.setattr(windows_credentials, "read_proxy_credentials", vault.get)
    monkeypatch.setattr(windows_credentials, "save_proxy_credentials",
                        lambda server, username, password: vault.update({server: (username, password)}))
    monkeypatch.setattr(windows_app, "read_proxy_credentials", windows_credentials.read_proxy_credentials)
    monkeypatch.setattr(windows_app, "save_proxy_credentials", windows_credentials.save_proxy_credentials)
    monkeypatch.setattr(windows_app, "default_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(windows_app, "unprotect_token", lambda _: "t" * 48)
    return vault


@pytest.mark.parametrize("previous_version", ["0.2.4", "0.2.5", "0.2.6", "0.2.10"])
def test_upgrade_preserves_proxy_and_pairing(proxy_vault, monkeypatch, tmp_path, previous_version):
    server = "http://approved.invalid:3128"
    runtime = tmp_path / "runtime.env"
    preserved = b"\xef\xbb\xbf# existing settings\r\nPROXY_SERVER=http://approved.invalid:3128\r\nSSW_AUTH_MODE=browser\r\n"
    if previous_version == "0.2.4":
        runtime.write_bytes(preserved + b'export PROXY_USER=synthetic\r\nPROXY_PASS="synthetic-pass"\r\n')
    else:
        runtime.write_bytes(preserved)
        proxy_vault[server] = ("synthetic", "synthetic-pass")
    config = {"server_url": "https://nexus.invalid", "agent_id": "paired-agent", "token_dpapi": "old-dpapi",
              "tasks": ["system.ping"]}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    original_config = path.read_bytes()
    monkeypatch.setattr(windows_proxy, "resolve_pac", lambda _: "http://pac.invalid:3128")
    with patch.dict(os.environ, PROXY_SERVER="http://old.invalid:3128", PROXY_PASS="inherited"):
        windows_app._apply_config(windows_credentials.load_config(path))
        assert windows_app._prepare_individual_proxy(interactive=False)
        assert runtime.read_bytes() == preserved
        assert path.read_bytes() == original_config
        assert "PROXY_USER" not in os.environ and "PROXY_PASS" not in os.environ
        assert proxy_vault[server] == ("synthetic", "synthetic-pass")
        assert _browser_launch_options(_load_playwright_proxy())["proxy"] == {
            "server": server, "username": "synthetic", "password": "synthetic-pass",
        }
        agent = windows_app.AgentRuntime()
        assert agent.client.settings.agent_id == "paired-agent"
        assert agent.client.settings.token == "t" * 48
        assert agent.client.agent_version == INDIVIDUAL_AGENT_VERSION
        assert agent.client.session.proxies["https"] == "http://pac.invalid:3128"
        assert "Proxy-Authorization" not in agent.client.headers


def test_first_run_makes_proxy_available_and_reads_rotated_password(proxy_vault, monkeypatch):
    monkeypatch.delenv("PROXY_SERVER", raising=False)
    server = windows_credentials.DEFAULT_PROXY_SERVER
    prompts = []

    def dialog():
        prompts.append(True)
        windows_app.save_proxy_credentials(server, "synthetic", "first")
        return True

    monkeypatch.setattr(windows_app, "_proxy_configuration_dialog", dialog)
    assert windows_app._prepare_individual_proxy(interactive=True)
    assert windows_app._prepare_individual_proxy(interactive=True)
    assert prompts == [True]
    assert _load_playwright_proxy() == {"server": server, "username": "synthetic", "password": "first"}
    windows_app.save_proxy_credentials(server, "synthetic", "rotated")
    assert _load_playwright_proxy()["password"] == "rotated"
    assert "PROXY_PASS" not in os.environ


def test_missing_and_invalid_proxy_credentials_are_sanitized(proxy_vault, monkeypatch, caplog):
    monkeypatch.delenv("PROXY_SERVER", raising=False)
    monkeypatch.setattr(windows_app, "_proxy_configuration_dialog", lambda: pytest.fail("unexpected dialog"))
    assert not windows_app._prepare_individual_proxy(interactive=False)
    with pytest.raises(browser_transport.SSWBrowserAuthenticationError, match="Use Configurar proxy"):
        _load_playwright_proxy()
    proxy_vault[windows_credentials.DEFAULT_PROXY_SERVER] = ("private-user", "private-password" * 100)
    with pytest.raises(browser_transport.SSWBrowserAuthenticationError, match="Use Configurar proxy") as error:
        _load_playwright_proxy()
    assert "private-" not in str(error.value) + caplog.text


def test_migration_preserves_file_when_vault_write_cannot_be_confirmed(proxy_vault, monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.env"
    original = b"# keep\nPROXY_USER=synthetic\nPROXY_PASS=synthetic-pass\nSSW_AUTH_MODE=browser\n"
    runtime.write_bytes(original)
    monkeypatch.setattr(windows_credentials, "save_proxy_credentials", lambda *_: None)
    with pytest.raises(RuntimeError, match="confirmado"):
        windows_credentials.migrate_proxy_credentials(runtime, windows_credentials.DEFAULT_PROXY_SERVER)
    assert runtime.read_bytes() == original


def test_migration_does_not_overwrite_newer_vault_credentials(proxy_vault, tmp_path):
    runtime = tmp_path / "runtime.env"
    runtime.write_text("PROXY_USER=obsolete\nPROXY_PASS=obsolete\nSSW_AUTH_MODE=browser\n", encoding="utf-8")
    server = windows_credentials.DEFAULT_PROXY_SERVER
    proxy_vault[server] = ("synthetic", "rotated")
    windows_credentials.migrate_proxy_credentials(runtime, server)
    assert runtime.read_text(encoding="utf-8") == "SSW_AUTH_MODE=browser\n"
    assert proxy_vault[server] == ("synthetic", "rotated")


def test_legacy_explicit_proxy_uses_vault_only_for_https_tunnel(proxy_vault, monkeypatch):
    server = "http://approved.invalid:3128"
    monkeypatch.setenv("PROXY_SERVER", server)
    monkeypatch.setattr(windows_proxy, "resolve_pac", lambda _: None)
    proxy_vault[server] = ("synthetic", "password")
    assert windows_app._prepare_individual_proxy(interactive=False)
    with windows_app._proxy_session("https://nexus.invalid") as session:
        assert session.proxies["http"] == server
        assert session.proxies["https"] == "http://synthetic:password@approved.invalid:3128"
        assert "Proxy-Authorization" not in session.headers


def test_proxy_refusal_refreshes_tray_guidance():
    agent = object.__new__(windows_app.AgentRuntime)
    agent.stop_event = Event()
    agent.status = "Conectado"
    agent.remote_auth = SimpleNamespace(proxy_needs_configuration=False)
    updated = []

    def refuse():
        agent.remote_auth.proxy_needs_configuration = True
        return True

    def refresh():
        updated.append(agent.status)
        agent.stop_event.set()

    agent.remote_auth.run_once = refuse
    agent.run(refresh)
    assert updated == [windows_app.PROXY_STATUS]


def test_tray_defers_proxy_dialog_to_tk_and_allows_reopening(monkeypatch):
    import tkinter as tk

    callbacks = {}
    scheduled = []
    root = Mock()
    root.after.side_effect = lambda _delay, callback: scheduled.append(callback)
    icon = Mock()
    icon.run_detached.side_effect = lambda setup: setup(icon)
    runtime = SimpleNamespace(
        status="Conectado", stop_event=Event(), remote_auth=SimpleNamespace(proxy_needs_configuration=True),
        run=Mock(),
    )
    dialog = Mock(side_effect=[False, True])
    monkeypatch.setattr(windows_app, "_proxy_configuration_dialog", dialog)
    monkeypatch.setitem(sys.modules, "pystray", SimpleNamespace(
        Icon=lambda *_args, **_kwargs: icon,
        Menu=lambda *items: items,
        MenuItem=lambda label, callback, **_kwargs: callbacks.update({label: callback}),
    ))

    def run_ui():
        configure = callbacks["Configurar proxy"]
        configure(icon, None)
        configure(icon, None)
        dialog.assert_not_called()
        scheduled.pop(0)()
        dialog.assert_called_once_with(updated=True, parent=root)
        assert runtime.remote_auth.proxy_needs_configuration
        configure(icon, None)
        scheduled.pop(0)()
        assert dialog.call_count == 2
        assert not runtime.remote_auth.proxy_needs_configuration
        callbacks["Sair"](icon, None)
        scheduled.pop(0)()

    monkeypatch.setattr(tk, "Tk", lambda: root)
    root.mainloop.side_effect = run_ui
    assert windows_app._run_tray(runtime) is False
    root.quit.assert_called_once()
    root.destroy.assert_called_once()

@pytest.mark.parametrize('value,expected', [('proxy:3128','http://proxy:3128'), ('http=a:80;https=b:3128','http://b:3128')])
def test_proxy_selection(value, expected):
    assert windows_proxy.select_proxy(value) == expected

@pytest.mark.parametrize('value', ['http://user:pass@proxy:3128', 'socks://proxy:1080', 'http://proxy/path', 'http=a:80'])
def test_invalid_proxy(value):
    with pytest.raises((ValueError, RuntimeError)):
        windows_proxy.select_proxy(value)

@pytest.mark.parametrize('resolved', ['', 'http://proxy:3128'])
def test_pac_policy(monkeypatch, tmp_path, resolved):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path/'config.json')
    monkeypatch.setattr(windows_proxy, 'resolve_pac', lambda url: resolved)
    monkeypatch.setenv('HTTPS_PROXY', 'http://other:80')
    with windows_app._proxy_session() as session:
        assert not session.trust_env
        assert session.proxies == ({'http':resolved,'https':resolved} if resolved else {})

def test_manual_override(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path/'config.json')
    (tmp_path/'nexus-proxy.txt').write_text('http://manual:3128')
    def fail(url):
        raise AssertionError('PAC should not run')
    monkeypatch.setattr(windows_proxy, 'resolve_pac', fail)
    with windows_app._proxy_session() as session:
        assert session.proxies['https'] == 'http://manual:3128'
        assert not session.trust_env

def test_pac_failure_does_not_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_app, 'default_config_path', lambda: tmp_path/'config.json')
    def fail(url):
        raise RuntimeError('PAC unavailable')
    monkeypatch.setattr(windows_proxy, 'resolve_pac', fail)
    with pytest.raises(RuntimeError, match='PAC unavailable'):
        windows_app._proxy_session()

@pytest.mark.parametrize('client,admin,status', [(None,False,401),(object(),False,403)])
def test_manager_requires_admin(monkeypatch, client, admin, status):
    monkeypatch.setattr(routes, 'obter_client', lambda request: client)
    monkeypatch.setattr(routes, 'is_admin', lambda request: admin)
    request = SimpleNamespace(session={})
    for call in (lambda: routes.agent_manager(request), lambda: routes.agent_manager_decision(request,'ref','approve','csrf')):
        with pytest.raises(HTTPException) as error:
            call()
        assert error.value.status_code == status

def test_manager_rejects_invalid_csrf(monkeypatch):
    monkeypatch.setattr(routes, '_admin', lambda request: (object(),object()))
    with pytest.raises(HTTPException) as error:
        routes.agent_manager_decision(SimpleNamespace(session={'local_agent_csrf':'correct'}),'ref','approve','wrong')
    assert error.value.status_code == 403
