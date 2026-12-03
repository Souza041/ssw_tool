"""Browser-based Nexus login with PKCE and a one-use loopback callback."""
from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import platform
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

from PySide6.QtCore import QObject, QEventLoop, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog
import requests

from modules.local_agent.windows_credentials import protect_token, save_config


class _Signals(QObject):
    completed = Signal(object)
    failed = Signal(str)


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return {401: "Login inválido ou expirado.", 403: "Acesso Nexus não autorizado.",
                409: "Solicitação já utilizada.", 429: "Muitas tentativas. Aguarde e tente novamente.",
                503: "Login Nexus temporariamente indisponível."}.get(
                    exc.response.status_code, f"Servidor Nexus: HTTP {exc.response.status_code}.")
    from modules.local_agent.windows_proxy import ProxyResolutionError
    if isinstance(exc, ProxyResolutionError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "Tempo de login encerrado. Inicie novamente."
    if isinstance(exc, requests.RequestException):
        return "Não foi possível conectar ao Nexus. Verifique a rede e o proxy."
    return "Não foi possível concluir o login Nexus."


def login_with_browser(config_path, server_url, proxy_session):
    app = QApplication.instance() or QApplication([])
    signals = _Signals()
    loop = QEventLoop()
    result = {}
    progress = QProgressDialog("Abra o navegador e entre com sua conta Nexus…", "", 0, 0)
    progress.setWindowTitle("Nexus Local Agent")
    progress.setCancelButton(None)
    progress.show()

    def done(config):
        result["config"] = config
        loop.quit()

    def failed(message):
        result["error"] = message
        loop.quit()

    signals.completed.connect(done)
    signals.failed.connect(failed)

    def work():
        server = None
        try:
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            callback = {"request_id": "", "code": ""}
            received = threading.Event()

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    parsed = urlsplit(self.path)
                    values = parse_qs(parsed.query)
                    if (parsed.path != "/callback" or values.get("request_id", [""])[0] != callback["request_id"]
                            or len(values.get("code", [])) != 1):
                        self.send_error(404)
                        return
                    callback["code"] = values["code"][0]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b"<h1>Login Nexus concluido. Volte ao aplicativo.</h1>")
                    received.set()

                def log_message(self, *_):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.timeout = 1
            url = f"http://127.0.0.1:{server.server_port}/callback"
            response = proxy_session.post(server_url + "/api/local-agent/v1/login/start",
                                          json={"challenge": challenge, "callback_url": url,
                                                "machine_name": (platform.node() or "windows")[:64]}, timeout=30)
            response.raise_for_status()
            data = response.json()
            request_id = data["request_id"]
            browser_path = data["browser_url"]
            if not browser_path.startswith("/agent-login?"):
                raise ValueError("URL de login inesperada.")
            callback["request_id"] = request_id
            webbrowser.open(server_url + browser_path)
            deadline = time.monotonic() + 300
            while not received.is_set() and time.monotonic() < deadline:
                server.handle_request()
            if not received.is_set():
                raise TimeoutError()
            response = proxy_session.post(server_url + "/api/local-agent/v1/login/exchange",
                                          json={"request_id": request_id, "code": callback["code"],
                                                "verifier": verifier}, timeout=30)
            response.raise_for_status()
            issued = response.json()
            config = {"server_url": server_url, "agent_id": issued["agent_id"],
                      "token_dpapi": protect_token(issued["token"]), "tasks": issued["tasks"],
                      "identity": issued["identity"], "expires_at": issued["expires_at"]}
            save_config(config_path, config)
            signals.completed.emit(config)
        except Exception as exc:
            signals.failed.emit(_safe_error(exc))
        finally:
            if server is not None:
                server.server_close()

    worker = threading.Thread(target=work, name="nexus-browser-login", daemon=True)
    QTimer.singleShot(0, worker.start)
    loop.exec()
    progress.close()
    if "error" in result:
        QMessageBox.critical(None, "Nexus Local Agent", result["error"])
        raise RuntimeError(result["error"])
    return result["config"]
