"""Aplicativo mínimo de bandeja do Nexus Local Agent empacotável pelo PyInstaller."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import sys
import threading
import time
import urllib.request
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

import requests

from modules.local_agent import profiles
from modules.local_agent.config import load_executor_settings
from modules.local_agent.executor import (
    AgentClient, AgentProtocolError, HandlerRegistry, LocalAgentExecutor,
    log_failure, register_builtin_handlers,
)
from modules.local_agent.remote_auth import RemoteAuthError, WindowsRemoteAuthExecutor
from modules.local_agent.ssw_tasks import register_ssw_handlers
from modules.local_agent.windows_credentials import (
    DEFAULT_PROXY_SERVER, PROXY_SECRET_KEYS, default_config_path, load_config, migrate_proxy_credentials,
    protect_token, read_proxy_credentials, save_config, save_proxy_credentials, unprotect_token,
)


OFFICIAL_SERVER = "https://nexus.rodobrastransp.com.br"
PROXY_STATUS = "Proxy: use Configurar proxy"


def _nexus_proxy_with_credentials(server: str) -> str:
    if not server:
        return server
    try:
        credentials = read_proxy_credentials(server)
    except (OSError, RuntimeError, ValueError):
        credentials = None
    if not credentials:
        return server
    username, password = credentials
    parsed = urlsplit(server)
    netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{parsed.netloc}"
    return urlunsplit((parsed.scheme, netloc, "", "", ""))


_log_handler = None
LOGGER_NAMES = (__name__, "modules.local_agent.remote_auth", "modules.local_agent.ssw_tasks.gce",
                "modules.local_agent.executor", "modules.local_agent.lifecycle", "modules.local_agent.profiles")


def _configure_logging(directory: Path | None = None) -> Path:
    """Um log por perfil: ao trocar, o arquivo do perfil anterior é fechado."""
    global _log_handler
    path = (directory or default_config_path().parent) / "agent.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=512_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    previous, _log_handler = _log_handler, handler
    for name in LOGGER_NAMES:
        logger = logging.getLogger(name)
        if previous is not None:
            logger.removeHandler(previous)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        logger.propagate = False
    if previous is not None:
        previous.close()
    return path


def _resource_path(name: str) -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return root / name


def _prepare_playwright() -> None:
    bundled = _resource_path("playwright-browsers")
    if bundled.is_dir():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundled)


def _single_instance():
    if os.name != "nt":
        return None
    handle = __import__("ctypes").windll.kernel32.CreateMutexW(
        None, False, "Local\\NexusLocalAgentInteractive"
    )
    if __import__("ctypes").windll.kernel32.GetLastError() == 183:
        raise RuntimeError("O Nexus Local Agent já está em execução nesta sessão Windows.")
    return handle


def _proxy_session(server_url: str = OFFICIAL_SERVER) -> requests.Session:
    """Usa proxy do usuário Windows ou PROXY_* privado, sem registrar credenciais."""
    session = requests.Session()
    from modules.local_agent.desktop_prefs import load as load_desktop_prefs
    preferences = load_desktop_prefs()
    mode = preferences["nexus_connection"]
    if mode == "direct":
        session.trust_env = False
        return session
    if mode == "custom":
        from modules.local_agent.windows_proxy import proxy_url
        explicit = proxy_url(preferences["custom_proxy"])
        session.trust_env = False
        session.proxies = {"http": explicit, "https": _nexus_proxy_with_credentials(explicit)}
        return session
    detected_proxies = urllib.request.getproxies()
    session.proxies.update({
        key: value for key, value in detected_proxies.items()
        if key in {"http", "https"}
    })
    bypass = detected_proxies.get("no")
    if bypass:
        session.proxies["no_proxy"] = bypass.replace(";", ",")
    # Optional per-user, Nexus-only override approved by corporate IT.
    proxy_file = default_config_path().with_name("nexus-proxy.txt")
    if proxy_file.is_file():
        explicit = proxy_file.read_text(encoding="utf-8-sig").strip()
        parsed = urlsplit(explicit)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.path not in {"", "/"}
                or parsed.query or parsed.fragment or any(c.isspace() for c in explicit)):
            raise ValueError("Proxy Nexus inválido.")
        session.trust_env = False
        session.proxies = {"http": explicit, "https": _nexus_proxy_with_credentials(explicit)}
        return session
    from modules.local_agent.windows_proxy import ProxyResolutionError, WPAD_ABSENT, resolve_pac
    automatic = resolve_pac(server_url)
    if automatic is WPAD_ABSENT:
        logging.getLogger(__name__).info("Nexus proxy mode: WPAD_UNAVAILABLE")
        if session.proxies or os.getenv("PROXY_SERVER", "").strip():
            automatic = None
        elif mode == "corporate":
            raise ProxyResolutionError("Proxy corporativo indisponível nesta rede.")
        else:
            session.trust_env = False
            return session
    if automatic is not None:
        session.trust_env = False
        session.proxies = {"http": automatic, "https": _nexus_proxy_with_credentials(automatic)} if automatic else {}
        logging.getLogger(__name__).info("Nexus proxy mode: %s", "PAC" if automatic else "DIRECT_WPAD_ABSENT")
        return session
    server = os.getenv("PROXY_SERVER", "").strip().rstrip("/")
    username = os.getenv("PROXY_USER", "").strip()
    password = os.getenv("PROXY_PASS", "")
    if server:
        parsed = urlsplit(server)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Configuração de proxy inválida.")
        if bool(username) != bool(password):
            raise ValueError("Configuração de proxy incompleta.")
        from ssw.browser_transport import _individual_proxy_provider, _validated_playwright_proxy

        managed = _individual_proxy_provider is not None
        # Compatibilidade para agente que já usava proxy explícito com a VPS,
        # somente no túnel HTTPS. As políticas PAC e Nexus têm precedência.
        if managed:
            _validated_playwright_proxy(server, "", "")
            if urlsplit(server_url).scheme == "https":
                try:
                    username, password = read_proxy_credentials(server) or ("", "")
                except (OSError, RuntimeError, ValueError):
                    username, password = "", ""
        netloc = parsed.netloc
        if username:
            netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{parsed.netloc}"
        proxy_url = urlunsplit((parsed.scheme, netloc, "", "", ""))
        session.proxies.update({"http": server if managed else proxy_url, "https": proxy_url})
    if mode == "corporate" and not session.proxies.get("https"):
        raise ProxyResolutionError("Proxy corporativo indisponível nesta rede.")
    return session


def pair(server_url: str, code: str, config_path: Path) -> dict:
    parsed = urlparse(server_url.strip().rstrip("/"))
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Informe a URL HTTPS oficial do Nexus.")
    response = _proxy_session(server_url).post(
        server_url.strip().rstrip("/") + "/api/local-agent/v1/pair",
        json={"code": code.strip().upper(), "machine_name": platform.node() or "windows"},
        timeout=30,
    )
    if response.status_code != 201:
        raise RuntimeError(f"Pareamento recusado pelo servidor (HTTP {response.status_code}).")
    payload = response.json()
    config = {
        "server_url": server_url.strip().rstrip("/"),
        "agent_id": str(payload["agent_id"]),
        "token_dpapi": protect_token(str(payload["token"])),
        "tasks": list(payload["tasks"]),
    }
    if isinstance(payload.get("identity"), str):
        config["identity"] = payload["identity"]
    save_config(config_path, config)
    return config


RECOVERY_CODE = re.compile(r"[0-9A-Fa-f]{12}-[0-9A-Fa-f]{12}")


def _interactive_pair(config_path: Path, parent=None) -> dict:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import (QApplication, QDialog, QFormLayout, QLabel,
                                   QLineEdit, QPushButton, QVBoxLayout)

    QApplication.instance() or QApplication([])

    class Signals(QObject):
        completed = Signal(object)
        failed = Signal(str)

    dialog = QDialog(parent)
    dialog.setWindowTitle("Nexus Local Agent · adicionar perfil SSW")
    dialog.setMinimumWidth(440)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("Informe a chave corporativa ou um código de recuperação da TI.\n"
                            "Após o cadastro, entre no Nexus com o usuário SSW deste perfil."))
    form = QFormLayout()
    key_input = QLineEdit()
    key_input.setEchoMode(QLineEdit.Password)
    form.addRow("Chave ou código", key_input)
    layout.addLayout(form)
    status = QLabel("Aguardando cadastro. A interface permanece disponível sem internet.")
    status.setWordWrap(True)
    layout.addWidget(status)
    button = QPushButton("Cadastrar dispositivo")
    layout.addWidget(button)
    proxy_button = QPushButton("Configurar credenciais do proxy")
    proxy_button.clicked.connect(lambda: _proxy_configuration_dialog(parent=dialog))
    layout.addWidget(proxy_button)
    signals = Signals()
    result = {}

    def completed(config):
        result["config"] = config
        dialog.accept()

    def failed(message):
        status.setText(message)
        button.setEnabled(True)

    signals.completed.connect(completed)
    signals.failed.connect(failed)

    def submit():
        key = key_input.text().strip()
        recovery = bool(RECOVERY_CODE.fullmatch(key))
        if len(key) < 32 and not recovery:
            status.setText("Informe a chave corporativa ou o código de recuperação completo.")
            return
        button.setEnabled(False)
        status.setText("Conectando ao Nexus…")
        key_input.clear()

        def work():
            try:
                if recovery:
                    signals.completed.emit(pair(OFFICIAL_SERVER, key, config_path))
                    return
                with _proxy_session() as session:
                    response = session.post(
                        OFFICIAL_SERVER + "/api/local-agent/v1/register-device",
                        json={"key": key, "machine_name": (platform.node() or "windows")[:64]},
                        timeout=15,
                    )
                    if response.status_code != 201:
                        signals.failed.emit("Cadastro indisponível ou chave inválida (HTTP %s)." % response.status_code)
                        return
                    payload = response.json()
                    config = {"server_url": OFFICIAL_SERVER, "agent_id": str(payload["agent_id"]),
                              "token_dpapi": protect_token(str(payload["token"])),
                              "tasks": [], "registration_pending": True}
                    save_config(config_path, config)
                    signals.completed.emit(config)
            except Exception as exc:
                log_failure("cadastro_dispositivo", exc, target=logging.getLogger(__name__))
                signals.failed.emit("Código recusado, expirado ou Nexus indisponível." if recovery else
                                    "Nexus indisponível. Verifique a rede e tente novamente.")

        threading.Thread(target=work, name="nexus-registration", daemon=True).start()

    button.clicked.connect(submit)
    if dialog.exec() != QDialog.Accepted:
        raise RuntimeError("Cadastro de dispositivo cancelado.")
    return result["config"]


def _finish_enrollment(config_path, pending, session, root=None):
    import json
    import time
    data = json.loads(pending.read_text(encoding="utf-8"))
    token = unprotect_token(data["proof_dpapi"])
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        response = session.post(OFFICIAL_SERVER + "/api/local-agent/v1/enrollment/" + data["id"] + "/poll", json={"token":token}, timeout=30)
        response.raise_for_status()
        result = response.json()
        if result["state"] == "ISSUED":
            config = {"server_url":OFFICIAL_SERVER,"agent_id":result["agent_id"],"token_dpapi":protect_token(token),"tasks":result["tasks"],"identity":result.get("identity", "")}
            save_config(config_path, config)
            pending.unlink()
            return config
        if result["state"] not in {"PENDING","APPROVED"}:
            raise RuntimeError("Solicitação antiga expirada. Use a chave corporativa para cadastrar este dispositivo.")
        time.sleep(5)
    raise RuntimeError("Prazo de autorização encerrado.")


def _apply_config(config: dict) -> None:
    os.environ.update({
        "NEXUS_LOCAL_AGENT_SERVER_URL": str(config["server_url"]),
        "NEXUS_LOCAL_AGENT_ID": str(config["agent_id"]),
        "NEXUS_LOCAL_AGENT_TOKEN": unprotect_token(str(config["token_dpapi"])),
        "NEXUS_LOCAL_AGENT_POLL_SECONDS": "5",
        "NEXUS_LOCAL_AGENT_REQUEST_TIMEOUT_SECONDS": "15",
        "NEXUS_LOCAL_AGENT_ALLOW_INSECURE_HTTP": "false",
        "NEXUS_SSW_REMOTE_AUTH_ENABLED": "true",
        "NEXUS_LOCAL_AGENT_IDENTITY": str(config.get("identity") or ""),
    })
    for key in PROXY_SECRET_KEYS:
        os.environ.pop(key, None)
    runtime = default_config_path().with_name("runtime.env")
    if runtime.is_file():
        from modules.local_agent.private_env import SSW_RUNTIME_PREFIXES, load_private_environment
        load_private_environment(runtime, allowed_prefixes=SSW_RUNTIME_PREFIXES, exclude_keys=PROXY_SECRET_KEYS)
    os.environ.setdefault("SSW_BASE_URL", "https://tms.ssw.inf.br")
    os.environ.setdefault("SSW_AUTH_MODE", "browser")
    os.environ.setdefault("SSW_HUMAN_LOGIN_TIMEOUT", "900")


def _proxy_server() -> str:
    return os.getenv("PROXY_SERVER", "").strip() or DEFAULT_PROXY_SERVER


def _managed_ssw_proxy() -> dict[str, str]:
    from ssw.browser_transport import SSWBrowserAuthenticationError, _validated_playwright_proxy

    try:
        server = _proxy_server()
        credentials = read_proxy_credentials(server)
        if credentials:
            proxy = _validated_playwright_proxy(server, *credentials)
            if proxy is not None and "username" in proxy:
                return proxy
    except (OSError, RuntimeError, ValueError):
        pass
    raise SSWBrowserAuthenticationError("Credenciais do proxy indisponíveis. Use Configurar proxy.") from None


def _proxy_configuration_dialog(*, updated: bool = False, parent=None) -> bool:
    from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QMessageBox

    app = QApplication.instance() or QApplication([])
    dialog = QDialog(parent)
    dialog.setWindowTitle("Configurar proxy SSW")
    form = QFormLayout(dialog)
    username = QLineEdit()
    password = QLineEdit()
    password.setEchoMode(QLineEdit.Password)
    form.addRow("Usuário", username)
    form.addRow("Senha", password)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    form.addRow(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    if dialog.exec() != QDialog.Accepted:
        return False
    try:
        save_proxy_credentials(_proxy_server(), username.text(), password.text())
    except (OSError, RuntimeError, ValueError):
        QMessageBox.critical(parent, "Configurar proxy", "Não foi possível salvar. Confira os dados ou consulte a TI.")
        return False
    try:
        migrate_proxy_credentials(default_config_path().with_name("runtime.env"), _proxy_server())
    except (OSError, RuntimeError, ValueError):
        QMessageBox.warning(parent, "Configurar proxy", "Credencial salva. A TI deve revisar o arquivo privado antigo.")
    if updated:
        QMessageBox.information(parent, "Configurar proxy", "Credencial salva. Reinicie o agente para aplicar.")
    return True


def _prepare_individual_proxy(*, interactive: bool) -> bool:
    from ssw import browser_transport
    from modules.local_agent.desktop_prefs import load as load_desktop_prefs

    if load_desktop_prefs()["ssw_connection"] == "direct":
        browser_transport._individual_proxy_provider = lambda: None
        logging.getLogger(__name__).info("SSW proxy mode: DIRECT")
        return True

    for key in PROXY_SECRET_KEYS:
        os.environ.pop(key, None)
    browser_transport._individual_proxy_provider = _managed_ssw_proxy
    try:
        migrate_proxy_credentials(default_config_path().with_name("runtime.env"), _proxy_server())
    except (OSError, RuntimeError, ValueError):
        logging.getLogger(__name__).warning("Não foi possível concluir a migração do proxy; arquivo original preservado.")
    try:
        _managed_ssw_proxy()
        return True
    except browser_transport.SSWBrowserAuthenticationError:
        return interactive and _proxy_configuration_dialog()


class AgentRuntime:
    def __init__(self, *, defer_network: bool = False) -> None:
        from modules.local_agent.config import INDIVIDUAL_AGENT_VERSION, INDIVIDUAL_TASKS

        settings = load_executor_settings()
        registry = HandlerRegistry()
        register_builtin_handlers(registry)
        register_ssw_handlers(registry, supported_tasks=INDIVIDUAL_TASKS - {"system.ping"})
        self.stop_event = threading.Event()
        self.network_changed = threading.Event()
        self.ssw_network_changed = threading.Event()
        self.ssw_network_changed.set()
        self.client = AgentClient(
            settings, session=requests.Session() if defer_network else _proxy_session(settings.server_url),
            agent_version=INDIVIDUAL_AGENT_VERSION,
        )
        self.current_task = None
        self.current_context = None
        from modules.local_agent.activity_history import load as load_history
        self.history = load_history()
        self.executor = LocalAgentExecutor(self.client, registry, on_event=self._on_event)
        self.remote_auth = WindowsRemoteAuthExecutor(self.client)
        self.poll_seconds = settings.poll_seconds
        self.identity = os.getenv("NEXUS_LOCAL_AGENT_IDENTITY", "")
        self.status = "Conectando"
        self.pending_registration = False
        self.config_path = None
        self.profile_id = ""
        # Retido durante cada ciclo de login ou tarefa: quem o obtém sabe que nada está em execução.
        self.cycle_lock = threading.Lock()
        self.remote_auth.refuse_identity = self._refuse_identity

    def _refuse_identity(self, identity: str) -> str | None:
        if self.identity:
            return None if identity == self.identity.casefold() else "profile_mismatch"
        if self.pending_registration and any(
                item.identity == identity and item.id != self.profile_id for item in profiles.list_profiles()):
            return "profile_already_exists"
        return None

    def remember_identity(self, identity: str) -> None:
        """Grava a identidade confirmada pelo servidor em pareamentos antigos que não a tinham."""
        if self.pending_registration:
            return  # O ciclo do agente grava a identidade junto com o fim do cadastro.
        if self.config_path is None:
            self.identity = identity
            return
        try:
            config = load_config(self.config_path)
            if not config.get("identity"):
                save_config(self.config_path, {**config, "identity": identity})
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("Não foi possível atualizar a identidade local.")
        self.identity = identity

    def _server_active_jobs(self) -> int | None:
        """Tarefas ainda em aberto no servidor; None quando não há como saber."""
        try:
            with _proxy_session(self.client.settings.server_url) as session:
                response = session.get(self.client.settings.server_url + "/api/local-agent/v1/me",
                                       headers=self.client.headers, timeout=15)
            if response.status_code in (401, 403):
                return 0  # Dispositivo revogado ou ainda sem vínculo não tem tarefa.
            response.raise_for_status()
            active = response.json().get("active_jobs")
            return active if type(active) is int else None
        except Exception as exc:
            log_failure("consulta_tarefas_ativas", exc, target=logging.getLogger(__name__))
            return None

    def stop_if_idle(self, timeout: float = 20) -> str | None:
        """Para de receber tarefas somente se nada estiver ativo; senão devolve o motivo e segue ativo."""
        from modules.local_agent.op930_workspace import OP930Workspace

        busy = "Há uma tarefa em andamento neste perfil. Aguarde a conclusão ou cancele-a no Nexus."
        if self.current_task:
            return busy
        if not self.cycle_lock.acquire(timeout=timeout):
            return busy if self.current_task else (
                "Há um login SSW ou uma comunicação em andamento. Conclua ou feche a janela do SSW e tente novamente.")
        try:
            active = self._server_active_jobs()
            if active or (active is None and OP930Workspace.pending()):
                return busy
            self.stop_event.set()
            return None
        finally:
            self.cycle_lock.release()

    def _on_event(self, state, task, context):
        from datetime import datetime, timezone
        if state == "started":
            self.current_task, self.current_context = task, context
            self.status = "Executando"
        elif state in {"executando", "reconectando", "pausado", "retomando"}:
            self.current_task, self.current_context = task, context
            self.status = {
                "executando": "Executando", "reconectando": "Reconectando",
                "pausado": "Pausado: aguardando autorização",
                "retomando": "Retomando",
            }[state]
        else:
            self.history.insert(0, {"at": datetime.now(timezone.utc).isoformat(),
                                    "task": task, "state": state})
            del self.history[30:]
            from modules.local_agent.activity_history import save as save_history
            try:
                save_history(self.history)
            except OSError:
                logging.getLogger(__name__).warning("Não foi possível salvar o histórico local.")
            self.current_task = self.current_context = None

    def run(self, update_status=None) -> None:
        last_network_check = 0.0
        lock = getattr(self, "cycle_lock", None) or nullcontext()
        while not self.stop_event.is_set():
            previous_status = self.status
            with lock:
                if self.stop_event.is_set():
                    break
                try:
                    ssw_changed = getattr(self, "ssw_network_changed", None)
                    if ssw_changed is not None and ssw_changed.is_set():
                        self.remote_auth.proxy_needs_configuration = not _prepare_individual_proxy(interactive=False)
                        ssw_changed.clear()
                    changed = getattr(self, "network_changed", None)
                    now = time.monotonic()
                    if changed is not None and (changed.is_set() or now - last_network_check >= 30):
                        session = _proxy_session(self.client.settings.server_url)
                        old_session = self.client.session
                        self.client.session = session
                        if old_session is not session:
                            old_session.close()
                        last_network_check = now
                        changed.clear()
                    worked = self.remote_auth.run_once()
                    if not worked and not self.stop_event.is_set():
                        worked = self.executor.run_once()
                        if self.pending_registration and self.client.permission_revision is not None:
                            try:
                                response = self.client.session.get(
                                    self.client.settings.server_url + "/api/local-agent/v1/me",
                                    headers=self.client.headers, timeout=15)
                                response.raise_for_status()
                                identity = response.json().get("identity")
                                if isinstance(identity, str) and "/" in identity:
                                    config = load_config(self.config_path)
                                    config.pop("registration_pending", None)
                                    config["identity"] = identity
                                    save_config(self.config_path, config)
                                    self.identity = identity
                                    self.pending_registration = False
                            except (OSError, ValueError, requests.RequestException):
                                logging.getLogger(__name__).warning("Não foi possível atualizar a identidade local.")
                    self.status = (PROXY_STATUS if self.remote_auth.proxy_needs_configuration else
                                   "Aguardando login SSW" if self.pending_registration else "Conectado")
                except (AgentProtocolError, RemoteAuthError, requests.RequestException) as exc:
                    log_failure("poll", exc, target=logging.getLogger(__name__))
                    if getattr(self, "network_changed", None) is not None:
                        self.network_changed.set()
                    worked = False
                    detail = str(exc)
                    self.status = ("Aguardando login SSW" if self.pending_registration and "HTTP 401" in detail else
                                   "Sessão expirada" if "HTTP 401" in detail else
                                   "Acesso revogado" if "HTTP 403" in detail else
                                   "Muitas solicitações" if "HTTP 429" in detail else
                                   "Conflito de sessão" if "HTTP 409" in detail else
                                   "Desconectado")
                except Exception:
                    logging.getLogger(__name__).warning("Agent runtime failed")
                    if getattr(self, "network_changed", None) is not None:
                        self.network_changed.set()
                    worked = False
                    self.status = "Atenção necessária"
            if update_status is not None and self.status != previous_status and not self.stop_event.is_set():
                update_status()
            if not worked:
                self.stop_event.wait(self.poll_seconds)


@dataclass(frozen=True)
class ProfileChange:
    runtime: AgentRuntime | None = None  # None: o perfil atual segue em uso.
    message: str = ""
    quit: bool = False


def open_profile(profile: profiles.Profile, *, defer_network: bool = True) -> AgentRuntime:
    """Prepara o agente com os dados do perfil; nada do perfil anterior é aproveitado."""
    config = load_config(profile.config_path)
    unprotect_token(str(config["token_dpapi"]))  # Falha antes de tocar no estado do processo.
    profiles.activate(profile)
    _configure_logging(profile.directory)
    _apply_config(config)
    runtime = AgentRuntime(defer_network=defer_network)
    runtime.config_path = profile.config_path
    runtime.profile_id = profile.id
    runtime.pending_registration = bool(config.get("registration_pending"))
    return runtime


def _unlink_on_server(runtime: AgentRuntime) -> bool:
    try:
        with _proxy_session(runtime.client.settings.server_url) as session:
            response = session.post(runtime.client.settings.server_url + "/api/local-agent/v1/logout",
                                    headers=runtime.client.headers, timeout=20)
        if response.status_code not in (204, 401, 403):
            response.raise_for_status()
        return True
    except Exception as exc:
        log_failure("desvincular_perfil", exc, target=logging.getLogger(__name__))
        return False


def change_profile(runtime: AgentRuntime, worker, target: str | None = None, *,
                   unlink: bool = False) -> ProfileChange:
    """Troca de perfil ou desvincula o atual. Fecha todo Chromium antes de abrir o próximo perfil."""
    from modules.local_agent.lifecycle import drain
    from ssw import browser_transport

    external = not runtime.profile_id  # Aberto com --config: não participa da lista de perfis.
    if not unlink and (external or profiles.find(target or "") is None):
        return ProfileChange(message="Este perfil não existe mais neste computador.")
    refusal = runtime.stop_if_idle()
    if refusal:
        return ProfileChange(message=refusal)
    closed = drain(runtime, worker)
    message = ""
    if unlink:
        if _unlink_on_server(runtime):
            runtime.config_path.unlink(missing_ok=True)
            following = None if external else profiles.current()
            if following is None:
                return ProfileChange(message="Perfil desvinculado do Nexus.", quit=True)
            target, message = following.id, "Perfil desvinculado. Os demais perfis foram preservados."
        else:
            target = runtime.profile_id
            message = "Não foi possível confirmar a desvinculação no servidor. O perfil foi mantido."
            if external:
                return ProfileChange(message=message, quit=True)
    if not closed or not browser_transport.reopen_after_shutdown():
        # Sem a confirmação de que o Chromium terminou, o próximo perfil só abre em um processo novo.
        profiles.select(target)
        return ProfileChange(message="A sessão anterior não encerrou por completo. "
                                     "O agente será fechado; abra-o novamente.", quit=True)
    for profile_id, notice in ((target, message),
                               (runtime.profile_id, "Não foi possível abrir o perfil escolhido. O anterior foi mantido.")):
        profile = profiles.find(profile_id)
        if profile is None:
            continue
        try:
            opened = open_profile(profile)
        except Exception as exc:
            log_failure("abrir_perfil", exc, target=logging.getLogger(__name__))
            continue
        profiles.select(profile.id)
        runtime.client.session.close()
        logging.getLogger(__name__).info("Perfil em uso agente=%s", opened.client.settings.agent_id)
        return ProfileChange(opened, notice)
    return ProfileChange(message="Não foi possível abrir nenhum perfil. O agente será fechado.", quit=True)


def _run_tray(runtime: AgentRuntime) -> bool:
    import pystray
    import tkinter as tk
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (64, 64), "#07111f")
    draw = ImageDraw.Draw(image)
    draw.ellipse((8, 8, 56, 56), fill="#31d0aa")
    draw.text((23, 18), "N", fill="#07111f")

    def title(_item):
        return runtime.status

    repair = False

    def stop(_icon, _item):
        runtime.stop_event.set()

    def repair_pairing(icon, _item):
        nonlocal repair
        # The worker must finish its current operation before enrollment starts.
        repair = True
        stop(icon, _item)

    def diagnostic(icon, _item):
        os.startfile(str(default_config_path().with_name("agent.log")))

    proxy_requested = threading.Event()

    def configure_proxy(_icon, _item):
        proxy_requested.set()

    icon = pystray.Icon(
        "NexusLocalAgent", image, "Nexus Local Agent",
        menu=pystray.Menu(
            pystray.MenuItem(title, None, enabled=False), pystray.MenuItem("Configurar proxy", configure_proxy),
            pystray.MenuItem("Abrir diagnóstico", diagnostic),
            pystray.MenuItem("Refazer pareamento (após concluir tarefas)", repair_pairing),
            pystray.MenuItem("Sair", stop),
        ),
    )
    worker = threading.Thread(target=runtime.run, args=(icon.update_menu,), name="nexus-agent", daemon=False)

    def start(icon):
        icon.visible = True
        worker.start()

    root = tk.Tk()
    root.withdraw()

    def process_proxy_request():
        if runtime.stop_event.is_set():
            root.quit()
            return
        if proxy_requested.is_set():
            # Keep the modal loop on Tk's thread.
            try:
                if _proxy_configuration_dialog(updated=True, parent=root):
                    runtime.remote_auth.proxy_needs_configuration = False
            finally:
                proxy_requested.clear()
        root.after(100, process_proxy_request)

    try:
        icon.run_detached(setup=start)
        root.after(0, process_proxy_request)
        root.mainloop()
    finally:
        runtime.stop_event.set()
        icon.stop()
        root.destroy()
        if worker.ident is not None:
            worker.join()
    return repair


def _open_first_usable(profile, *, listed: bool, defer_network: bool) -> AgentRuntime:
    """Abre o perfil escolhido; um token ilegível em um perfil não impede o uso dos demais."""
    others = [item for item in profiles.list_profiles() if item.id != profile.id] if listed else []
    for index, item in enumerate((profile, *others)):
        try:
            runtime = open_profile(item, defer_network=defer_network)
        except (OSError, ValueError) as exc:
            log_failure("abrir_perfil", exc, target=logging.getLogger(__name__))
            if index == len(others):
                raise
            continue
        if listed:
            profiles.select(item.id)
        return runtime
    raise AssertionError("inalcançável")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-url")
    parser.add_argument("--pair-code")
    parser.add_argument("--config", type=Path, help="Usa um pareamento avulso, fora dos perfis.")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--shutdown", action="store_true",
                        help="Pede à instância em execução que encerre (usado pelo instalador).")
    args = parser.parse_args()
    if args.shutdown:
        from modules.local_agent.desktop import request_shutdown
        return request_shutdown()
    if args.once:
        mutex = _single_instance()
    else:
        from modules.local_agent.desktop import establish_instance
        from modules.local_agent.lifecycle import prioritize_session_end
        _, server = establish_instance()
        if server is None:
            return 0
        prioritize_session_end()
    profile = profiles.external(args.config) if args.config else profiles.current()
    if profile is not None:
        profiles.activate(profile)
    _configure_logging(profiles.profile_directory())
    from modules.local_agent.lifecycle import contain_child_processes
    contain_child_processes()
    _prepare_playwright()
    if args.server_url or args.pair_code:
        if not args.server_url or not args.pair_code:
            parser.error("--server-url e --pair-code devem ser usados juntos.")
        if not args.config:
            profile = profiles.new_profile()  # Nunca sobrescreve o pareamento existente.
        pair(args.server_url, args.pair_code, profile.config_path)
    else:
        previous = None
        if profile is not None and profile.config_path.is_file():
            config = load_config(profile.config_path)
            from datetime import datetime, timezone
            try:
                expired = bool(config.get("expires_at") and
                               datetime.fromisoformat(config["expires_at"]) <= datetime.now(timezone.utc))
            except (TypeError, ValueError):
                expired = True
            if expired and not args.once:
                previous = profile
        if profile is None or not profile.config_path.is_file() or previous is not None:
            if args.once and profiles.profile_directory().joinpath("enrollment.json").is_file():
                raise RuntimeError("Cadastro antigo pendente; abra a interface para usar a chave corporativa.")
            if not args.config:
                profile = profiles.new_profile()
            try:
                _interactive_pair(profile.config_path)
            except RuntimeError:
                return 1
            if previous is not None and not args.config:
                previous.config_path.unlink(missing_ok=True)
    try:
        runtime = _open_first_usable(profile, listed=not args.config, defer_network=not args.once)
    except Exception as exc:
        from modules.local_agent.windows_proxy import ProxyResolutionError
        if not args.once and isinstance(exc, ProxyResolutionError):
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(None, "Diagnóstico de conexão Nexus", str(exc))
        raise
    if args.once:
        runtime.remote_auth.proxy_needs_configuration = not _prepare_individual_proxy(interactive=False)
        runtime.remote_auth.run_once() or runtime.executor.run_once()
        return 0
    from modules.local_agent.desktop import run_desktop
    from modules.local_agent.desktop_prefs import load as load_desktop_prefs
    run_desktop(runtime, server, start_minimized=load_desktop_prefs()["start_minimized"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
