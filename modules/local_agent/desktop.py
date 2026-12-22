"""Qt presentation layer. Operational work stays on the agent worker thread."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading
from urllib.parse import urljoin, urlsplit

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QAction, QFont, QFontDatabase, QIcon, QPixmap, QPainter, QColor
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFormLayout, QHBoxLayout,
    QFrame, QLabel, QMainWindow, QMessageBox, QPushButton, QSplashScreen, QStackedWidget,
    QSystemTrayIcon, QTextEdit, QVBoxLayout, QWidget)
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from modules.local_agent import profiles
from modules.local_agent.config import INDIVIDUAL_AGENT_VERSION
from modules.local_agent.desktop_prefs import load, save


def _icon(color: str) -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("#07111f"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor(color))
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(7, 7, 50, 50)
    painter.setPen(QColor("#07111f"))
    font = painter.font()
    font.setPointSize(25)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignCenter, "N")
    painter.end()
    return QIcon(pixmap)


class Bridge(QObject):
    release = Signal(object)
    diagnostic = Signal(str)
    identity = Signal(object, str)
    profile_changed = Signal(object)
    drained = Signal()


class AgentWindow(QMainWindow):
    def __init__(self, runtime, worker):
        super().__init__()
        self.runtime, self.worker = runtime, worker
        self.prefs = load()
        self.bridge = Bridge()
        self.bridge.release.connect(self._show_release)
        self.bridge.diagnostic.connect(self._show_diagnostic)
        self.bridge.identity.connect(self._show_identity)
        self.bridge.drained.connect(self._finish_quit)
        self.bridge.profile_changed.connect(self._profile_changed)
        self.closing = self.finished = self.switching = self.quit_requested = False
        from modules.local_agent.lifecycle import SessionEndHandler
        self.session_end = SessionEndHandler(runtime, worker)
        self.release_data = None
        self._last_status = None
        self.setWindowTitle("Nexus Local Agent")
        self.setMinimumSize(830, 550)
        self.setWindowIcon(_icon("#31d0aa"))
        outer = QWidget()
        row = QHBoxLayout(outer)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        navigation = QVBoxLayout(sidebar)
        navigation.setContentsMargins(18, 26, 18, 20)
        navigation.setSpacing(9)
        brand = QLabel("NEXUS")
        brand.setObjectName("brand")
        navigation.addWidget(brand)
        subtitle = QLabel("LOCAL AGENT · DESKTOP")
        subtitle.setObjectName("subtitle")
        navigation.addWidget(subtitle)
        navigation.addSpacing(24)
        self.pages = QStackedWidget()
        self.pages.setObjectName("pages")
        for title, page in (("Visão geral", self._overview()), ("Atividades", self._activities()),
                            ("Atualizações", self._updates()), ("Configurações", self._settings()),
                            ("Diagnóstico", self._diagnostics()), ("Sobre", self._about())):
            button = QPushButton(title)
            index = self.pages.addWidget(page)
            button.clicked.connect(lambda checked=False, i=index: self.pages.setCurrentIndex(i))
            navigation.addWidget(button)
        navigation.addStretch()
        row.addWidget(sidebar, 1)
        row.addWidget(self.pages, 4)
        self.setCentralWidget(outer)
        self.tray = QSystemTrayIcon(_icon("#eab65c"), self)
        menu = self.tray.contextMenu()
        from PySide6.QtWidgets import QMenu
        menu = QMenu()
        open_action = QAction("Abrir Nexus Local Agent", self)
        open_action.triggered.connect(self.restore)
        menu.addAction(open_action)
        quit_action = QAction("Sair após concluir a tarefa", self)
        quit_action.triggered.connect(self.quit)
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.restore() if reason == QSystemTrayIcon.DoubleClick else None)
        self.tray.show()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()
        QTimer.singleShot(0, self.check_release)
        QTimer.singleShot(0, self.check_identity)
        self.release_timer = QTimer(self)
        self.release_timer.timeout.connect(self.check_release)
        self.release_timer.start(6 * 60 * 60 * 1000)

    def _page(self, title):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(30, 30, 30, 24)
        layout.setSpacing(13)
        label = QLabel(title)
        label.setStyleSheet("font-size: 23px; font-weight: 700; margin-bottom: 14px")
        layout.addWidget(label)
        return widget, layout

    def _overview(self):
        page, layout = self._page("Visão geral")
        intro = QLabel("Acompanhe a conexão e a execução do agente neste computador.")
        intro.setObjectName("intro")
        layout.addWidget(intro)
        layout.addWidget(self._profile_card())
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 22)
        card_layout.setSpacing(15)
        self.status = QLabel()
        self.pairing = QLabel(f"Agente: {self.runtime.client.settings.agent_id}")
        self.identity = QLabel("Identidade SSW: " + (self.runtime.identity or "Indisponível"))
        self.version = QLabel(f"Versão: {INDIVIDUAL_AGENT_VERSION}")
        self.permissions = QLabel("Automações autorizadas: Indisponível")
        self.heartbeat = QLabel("Última comunicação: Indisponível")
        self.latency = QLabel("Latência: Indisponível")
        for label in (self.status, self.identity, self.pairing, self.permissions,
                      self.version, self.heartbeat, self.latency):
            card_layout.addWidget(label)
        layout.addWidget(card)
        layout.addStretch()
        return page

    def _profile_card(self):
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        row = QHBoxLayout()
        row.addWidget(QLabel("Perfil SSW"))
        self.profile_select = QComboBox()
        # A troca só acontece no botão: girar a roda do mouse sobre a lista não muda o perfil.
        self.profile_select.currentIndexChanged.connect(lambda _index: self._update_profile_controls())
        row.addWidget(self.profile_select, 1)
        self.profile_use = QPushButton("Usar este perfil")
        self.profile_use.clicked.connect(self.use_selected_profile)
        row.addWidget(self.profile_use)
        self.profile_add = QPushButton("Adicionar perfil SSW")
        self.profile_add.clicked.connect(self.add_profile)
        row.addWidget(self.profile_add)
        layout.addLayout(row)
        self.profile_hint = QLabel()
        self.profile_hint.setWordWrap(True)
        layout.addWidget(self.profile_hint)
        self._reload_profiles()
        return card

    def _reload_profiles(self):
        items = profiles.list_profiles()
        current = getattr(self.runtime, "profile_id", "")
        self.profile_select.blockSignals(True)
        self.profile_select.clear()
        for item in items:
            self.profile_select.addItem(profiles.label(item, items), item.id)
        self.profile_select.setCurrentIndex(self.profile_select.findData(current))
        self.profile_select.blockSignals(False)
        self._profiles_shown = self.runtime.identity
        self._update_profile_controls()

    def _update_profile_controls(self):
        current = getattr(self.runtime, "profile_id", "")
        locked = bool(self.runtime.current_task or self.switching or self.closing or not current)
        self.profile_select.setEnabled(not locked)
        self.profile_add.setEnabled(not locked)
        self.profile_use.setEnabled(not locked and self.profile_select.currentData() not in (None, current))
        self.profile_hint.setText(
            "Trocando de perfil…" if self.switching else
            "A troca de perfil fica bloqueada enquanto houver uma tarefa em andamento." if self.runtime.current_task else
            "Cada perfil tem dispositivo, permissões e sessão SSW próprios. "
            "Ao trocar, a janela do SSW é fechada e é preciso entrar novamente.")

    def use_selected_profile(self):
        self._change_profile(self.profile_select.currentData())

    def add_profile(self):
        """Cadastra um novo dispositivo Nexus neste computador; os perfis existentes não são alterados."""
        waiting = next((item for item in profiles.list_profiles() if item.pending and item.readable), None)
        if waiting is not None and waiting.id == getattr(self.runtime, "profile_id", ""):
            self._inform("Este perfil novo ainda aguarda o primeiro login no Nexus.")
            return
        if waiting is None:
            from modules.local_agent.windows_app import _interactive_pair
            waiting = profiles.new_profile()
            try:
                _interactive_pair(waiting.config_path, parent=self)
            except RuntimeError:
                return
        self._change_profile(waiting.id)

    def _inform(self, message):
        QMessageBox.information(self, "Perfis SSW", message)

    def _change_profile(self, target=None, *, unlink=False):
        if self.switching or self.closing:
            return
        self.switching = True
        self._update_profile_controls()
        runtime, worker = self.runtime, self.worker

        def work():
            from modules.local_agent.windows_app import ProfileChange, change_profile
            try:
                result = change_profile(runtime, worker, target, unlink=unlink)
            except Exception as exc:
                from modules.local_agent.executor import log_failure
                log_failure("trocar_perfil", exc)
                result = ProfileChange(message="Falha ao trocar de perfil. O agente será fechado; abra-o novamente.",
                                       quit=True)
            self.bridge.profile_changed.emit(result)
        threading.Thread(target=work, name="nexus-profile", daemon=True).start()

    def _profile_changed(self, result):
        self.switching = False
        if result.runtime is not None:
            self.runtime = result.runtime
            self.worker = threading.Thread(target=self.runtime.run, name="nexus-agent", daemon=True)
            self.session_end.runtime, self.session_end.worker = self.runtime, self.worker
            self.worker.start()
            self._last_status = None
            self.pairing.setText(f"Agente: {self.runtime.client.settings.agent_id}")
            self.check_identity()
        self._reload_profiles()
        self.refresh()
        if self.quit_requested:
            self.quit()
            return
        if result.message:
            self._inform(result.message)
        if result.quit:
            self.quit()

    def _activities(self):
        page, layout = self._page("Atividades")
        self.activity = QLabel("Execução atual: nenhuma")
        self.progress = QLabel("Progresso: Indisponível")
        self.history = QTextEdit()
        self.history.setReadOnly(True)
        layout.addWidget(self.activity)
        layout.addWidget(self.progress)
        layout.addWidget(QLabel("Histórico desta sessão"))
        layout.addWidget(self.history)
        return page

    def _updates(self):
        page, layout = self._page("Atualizações")
        self.update_label = QLabel("Verificando disponibilidade…")
        self.changelog = QTextEdit()
        self.changelog.setReadOnly(True)
        button = QPushButton("Baixar instalador verificado")
        button.clicked.connect(self.download_release)
        self.defer_button = QPushButton("Lembrar depois")
        self.defer_button.setEnabled(False)
        self.defer_button.clicked.connect(self.defer_release)
        layout.addWidget(self.update_label)
        layout.addWidget(self.changelog)
        layout.addWidget(button)
        layout.addWidget(self.defer_button)
        return page

    def _settings(self):
        page, layout = self._page("Configurações")
        form = QFormLayout()
        self.theme = QComboBox()
        self.theme.addItems(["Sistema", "Claro", "Escuro"])
        self.theme.setCurrentIndex({"system": 0, "light": 1, "dark": 2}.get(self.prefs["theme"], 0))
        self.theme.currentIndexChanged.connect(self._save_settings)
        form.addRow("Tema", self.theme)
        self.connection = QComboBox()
        self.connection.addItems(["Automático", "Conexão direta", "Proxy corporativo", "Proxy personalizado"])
        self.connection.setCurrentIndex({"auto": 0, "direct": 1, "corporate": 2, "custom": 3}.get(self.prefs["nexus_connection"], 0))
        self.connection.currentIndexChanged.connect(self._save_settings)
        form.addRow("Conexão Nexus", self.connection)
        from PySide6.QtWidgets import QLineEdit
        self.custom_proxy = QLineEdit(self.prefs["custom_proxy"])
        self.custom_proxy.setPlaceholderText("http://proxy:porta")
        self.custom_proxy.editingFinished.connect(self._save_settings)
        form.addRow("Proxy Nexus", self.custom_proxy)
        self.ssw_connection = QComboBox()
        self.ssw_connection.addItems(["Proxy corporativo", "Conexão direta"])
        self.ssw_connection.setCurrentIndex(1 if self.prefs["ssw_connection"] == "direct" else 0)
        self.ssw_connection.currentIndexChanged.connect(self._save_settings)
        form.addRow("Conexão SSW", self.ssw_connection)
        proxy_button = QPushButton("Configurar credenciais do proxy SSW")
        proxy_button.clicked.connect(self._configure_ssw_proxy)
        form.addRow(proxy_button)
        self.autostart = QCheckBox("Iniciar com o Windows")
        self.autostart.setChecked(self.prefs["autostart"])
        self.autostart.toggled.connect(self._save_settings)
        form.addRow(self.autostart)
        self.minimized = QCheckBox("Iniciar minimizado")
        self.minimized.setChecked(self.prefs["start_minimized"])
        self.minimized.toggled.connect(self._save_settings)
        form.addRow(self.minimized)
        self.notifications = QCheckBox("Notificações")
        self.notifications.setChecked(self.prefs["notifications"])
        self.notifications.toggled.connect(self._save_settings)
        form.addRow(self.notifications)
        layout.addLayout(form)
        layout.addWidget(QLabel("A conexão SSW e suas credenciais de proxy são configuradas separadamente."))
        logout_button = QPushButton("Desvincular o perfil em uso")
        logout_button.clicked.connect(self.logout)
        layout.addWidget(logout_button)
        layout.addStretch()
        return page

    def _diagnostics(self):
        page, layout = self._page("Diagnóstico")
        self.diagnostic_label = QLabel("Conectividade: Indisponível")
        button = QPushButton("Testar conexão Nexus")
        button.clicked.connect(self.diagnose)
        layout.addWidget(self.diagnostic_label)
        layout.addWidget(button)
        layout.addWidget(QLabel("Logs locais podem conter dados operacionais; consulte a TI para análise."))
        layout.addStretch()
        return page

    def _about(self):
        page, layout = self._page("Sobre")
        layout.addWidget(QLabel(f"Nexus Local Agent {INDIVIDUAL_AGENT_VERSION}"))
        layout.addWidget(QLabel("Rodobras · Windows 10/11 x64"))
        layout.addStretch()
        return page

    def _save_settings(self, *_):
        from modules.local_agent.windows_proxy import proxy_url
        from modules.local_agent.desktop_prefs import set_autostart
        mode = ("auto", "direct", "corporate", "custom")[self.connection.currentIndex()]
        if mode == "custom":
            try:
                proxy_url(self.custom_proxy.text())
            except ValueError:
                self.diagnostic_label.setText("Proxy Nexus inválido; configuração anterior preservada.")
                return
        self.prefs.update(theme=("system", "light", "dark")[self.theme.currentIndex()],
                          nexus_connection=mode, custom_proxy=self.custom_proxy.text(),
                          ssw_connection=("corporate", "direct")[self.ssw_connection.currentIndex()],
                          autostart=self.autostart.isChecked(), start_minimized=self.minimized.isChecked(),
                          notifications=self.notifications.isChecked())
        save(self.prefs)
        set_autostart(self.prefs["autostart"])
        if hasattr(self.runtime, "network_changed"):
            self.runtime.network_changed.set()
        if hasattr(self.runtime, "ssw_network_changed"):
            self.runtime.ssw_network_changed.set()
        self._apply_theme()
        self.diagnostic_label.setText("Configuração salva. A conexão Nexus será atualizada automaticamente.")

    def _configure_ssw_proxy(self):
        from modules.local_agent.windows_app import _proxy_configuration_dialog
        if _proxy_configuration_dialog(updated=True, parent=self):
            if hasattr(self.runtime, "ssw_network_changed"):
                self.runtime.ssw_network_changed.set()

    def _apply_theme(self):
        theme = self.prefs["theme"]
        if theme == "system":
            theme = "dark" if QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark else "light"
        colors = ("#101b2a", "#ecf4f6", "#1b3348") if theme == "dark" else ("#f4f8fb", "#182d3d", "#d9e8ee")
        self.setStyleSheet(f"""
            QWidget#pages, QWidget#pages QWidget {{background:{colors[0]};color:{colors[1]};font-size:14px}}
            QWidget#sidebar {{background:#0b1c2b;color:#ecf4f6}}
            QWidget#sidebar QLabel {{color:#ecf4f6;background:transparent}}
            QLabel#brand {{font-size:27px;font-weight:800;color:#31d0aa}}
            QLabel#subtitle {{font-size:10px;letter-spacing:2px;color:#9cb6c6}}
            QLabel#intro {{color:#6f8998}}
            QWidget#sidebar QPushButton {{background:transparent;color:#d9e9ef;border:0;border-radius:8px;text-align:left;padding:12px}}
            QWidget#sidebar QPushButton:hover {{background:#18394b}}
            QFrame#card {{background:{'#17293a' if theme == 'dark' else '#ffffff'};border:1px solid {colors[2]};border-radius:12px}}
            QFrame#card QLabel {{background:transparent}}
            QPushButton,QComboBox,QLineEdit,QTextEdit {{border:1px solid {colors[2]};border-radius:7px;padding:9px}}
            QPushButton:hover {{background:{colors[2]}}}
            QWidget#pages QPushButton:disabled,QWidget#pages QComboBox:disabled {{color:#8fa3af;border-style:dashed}}
        """)

    def refresh(self):
        status = "Encerrando após concluir a tarefa" if self.closing else self.runtime.status
        self.status.setText("Estado: " + status)
        if self.runtime.identity != self._profiles_shown:
            self._reload_profiles()
        else:
            self._update_profile_controls()
        self.identity.setText("Identidade SSW: " + (self.runtime.identity or "Indisponível"))
        permissions = self.runtime.client.permissions
        self.permissions.setText("Automações autorizadas: " +
                                 (", ".join(permissions) if permissions else "Nenhuma ou indisponível"))
        self.heartbeat.setText("Última comunicação: " + (self.runtime.client.last_contact_at or "Indisponível"))
        latency = self.runtime.client.last_latency_ms
        self.latency.setText("Latência: " + (f"{latency} ms" if latency is not None else "Indisponível"))
        self.activity.setText("Execução atual: " + (self.runtime.current_task or "nenhuma"))
        context = self.runtime.current_context
        if context is not None:
            snapshot = context.progress_snapshot()
            self.progress.setText(f"Progresso: {snapshot.current}/{snapshot.total}" if snapshot.total else "Progresso: Indisponível")
        else:
            self.progress.setText("Progresso: Indisponível")
        self.history.setPlainText("\n".join(f"{x['at']} · {x['task']} · {x['state']}" for x in self.runtime.history))
        if status != self._last_status:
            color = "#31d0aa" if status == "Conectado" else "#eab65c" if status in ("Executando", "Conectando") or self.closing else "#e47777"
            self.tray.setIcon(_icon(color))
            self.tray.setToolTip(" · ".join(filter(None, ("Nexus Local Agent", self.runtime.identity, status))))
            if self._last_status and self.prefs["notifications"] and status in ("Conectado", "Desconectado"):
                self.tray.showMessage("Nexus Local Agent", status)
            self._last_status = status

    def check_release(self):
        def work():
            try:
                from modules.local_agent.windows_app import _proxy_session
                response = _proxy_session(self.runtime.client.settings.server_url).get(
                    self.runtime.client.settings.server_url + "/api/local-agent/v1/release", timeout=15)
                response.raise_for_status()
                self.bridge.release.emit(response.json())
            except Exception:
                self.bridge.release.emit(None)
        threading.Thread(target=work, daemon=True).start()

    def check_identity(self):
        runtime = self.runtime

        def work():
            try:
                from modules.local_agent.windows_app import _proxy_session
                response = _proxy_session(runtime.client.settings.server_url).get(
                    runtime.client.settings.server_url + "/api/local-agent/v1/me",
                    headers=runtime.client.headers, timeout=15)
                response.raise_for_status()
                identity = response.json().get("identity", "")
                if isinstance(identity, str):
                    self.bridge.identity.emit(runtime, identity)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _show_identity(self, runtime, identity):
        if runtime is not self.runtime or not identity:
            return  # Resposta atrasada do perfil anterior.
        runtime.remember_identity(identity)
        self.identity.setText("Identidade SSW: " + (identity or "Indisponível"))

    def _show_release(self, data):
        self.release_data = data if isinstance(data, dict) and data.get("available") else None
        if not self.release_data:
            self.update_label.setText("Release: Indisponível")
            return
        version = self.release_data["version"]
        self.update_label.setText(f"Versão disponível: {version} · {self.release_data['policy']}")
        self.changelog.setPlainText(self.release_data.get("changelog", ""))
        self.defer_button.setEnabled(self.release_data["policy"] == "optional")
        if (version != INDIVIDUAL_AGENT_VERSION and self.prefs["notifications"]
                and version != self.prefs["dismissed_version"]):
            self.tray.showMessage("Atualização Nexus", f"Versão {version} disponível")

    def defer_release(self):
        if self.release_data and self.release_data["policy"] == "optional":
            self.prefs["dismissed_version"] = self.release_data["version"]
            save(self.prefs)
            self.update_label.setText("Atualização opcional adiada. Disponível nesta tela.")

    def download_release(self):
        from PySide6.QtWidgets import QFileDialog
        data = self.release_data
        if not data:
            QMessageBox.information(self, "Atualizações", "Release indisponível.")
            return
        destination, _ = QFileDialog.getSaveFileName(self, "Salvar instalador", f"NexusAgentSetup-{data['version']}.exe", "Executável (*.exe)")
        if not destination:
            return
        def work():
            try:
                url = urljoin(self.runtime.client.settings.server_url, data["download_url"])
                if urlsplit(url).scheme != "https" or urlsplit(url).netloc != urlsplit(self.runtime.client.settings.server_url).netloc:
                    raise ValueError("Origem do download inválida")
                from modules.local_agent.windows_app import _proxy_session
                response = _proxy_session(self.runtime.client.settings.server_url).get(url, stream=True, timeout=60)
                response.raise_for_status()
                digest, size = hashlib.sha256(), 0
                temporary = Path(destination + ".part")
                try:
                    with temporary.open("wb") as output:
                        for chunk in response.iter_content(1024 * 1024):
                            size += len(chunk)
                            if size > data["size"]:
                                raise ValueError("Tamanho incorreto")
                            digest.update(chunk)
                            output.write(chunk)
                    if size != data["size"] or digest.hexdigest() != data["sha256"]:
                        raise ValueError("Integridade incorreta")
                    temporary.replace(destination)
                finally:
                    temporary.unlink(missing_ok=True)
                self.bridge.diagnostic.emit("Instalador verificado e salvo. Execute após concluir suas tarefas.")
            except Exception:
                self.bridge.diagnostic.emit("Falha no download ou na validação do instalador.")
        threading.Thread(target=work, daemon=True).start()

    def diagnose(self):
        def work():
            try:
                from modules.local_agent.windows_app import _proxy_session
                response = _proxy_session(self.runtime.client.settings.server_url).get(
                    self.runtime.client.settings.server_url + "/api/local-agent/v1/release", timeout=15)
                self.bridge.diagnostic.emit(f"Nexus: HTTP {response.status_code}")
            except Exception as exc:
                from modules.local_agent.windows_proxy import ProxyResolutionError
                if isinstance(exc, ProxyResolutionError):
                    self.bridge.diagnostic.emit(str(exc))
                else:
                    self.bridge.diagnostic.emit(f"Nexus: falha de conexão ({type(exc).__name__})")
        threading.Thread(target=work, daemon=True).start()

    def _show_diagnostic(self, message):
        self.diagnostic_label.setText(message)

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        event.ignore()
        self.hide()

    def nativeEvent(self, event_type, message):
        if os.name == "nt" and bytes(event_type) == b"windows_generic_MSG":
            from ctypes import wintypes
            msg = wintypes.MSG.from_address(int(message))
            result = self.session_end.handle(msg.message, msg.wParam or 0, msg.lParam or 0)
            if result is not None:
                return True, result
        return super().nativeEvent(event_type, message)

    def quit(self):
        """Encerra em segundo plano: a janela segue respondendo a um desligamento do Windows."""
        if self.closing:
            return
        if self.switching:
            self.quit_requested = True  # Conclui assim que a troca devolver o controle.
            return
        self.closing = True
        self.runtime.stop_event.set()
        self.refresh()

        def work():
            from modules.local_agent.lifecycle import drain
            try:
                drain(self.runtime, self.worker)
            finally:
                self.bridge.drained.emit()
        threading.Thread(target=work, name="nexus-shutdown", daemon=True).start()

    def _finish_quit(self):
        self.finished = True
        self.tray.hide()
        QApplication.instance().exit(0)

    def logout(self):
        if self.runtime.current_task:
            self._inform("Aguarde a conclusão da tarefa em andamento.")
            return
        answer = QMessageBox.question(
            self, "Desvincular perfil",
            f"Desvincular {self.runtime.identity or 'este perfil'} deste computador?\n\n"
            "Os demais perfis são preservados. Para voltar a usar este, será preciso cadastrá-lo de novo.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self._change_profile(unlink=True)


def instance_name() -> str:
    return os.environ.get("NEXUS_LOCAL_AGENT_INSTANCE") or "NexusLocalAgentDesktop"


def request_shutdown(name=None, *, timeout: float = 60) -> int:
    """Encerra a instância em execução. 0: parada; 2: tarefa em andamento; 3: sem resposta."""
    from modules.local_agent.lifecycle import wait_process_exit

    app = QApplication.instance() or QApplication([])  # noqa: F841 - exigido pelo QLocalSocket
    socket = QLocalSocket()
    socket.connectToServer(name or instance_name())
    if not socket.waitForConnected(1000):
        return 0
    socket.write(b"quit")
    socket.waitForBytesWritten(1000)
    if not socket.bytesAvailable() and not socket.waitForReadyRead(5000):
        return 3
    reply = bytes(socket.readAll()).split()
    if reply[:1] == [b"busy"]:
        return 2
    if len(reply) != 2 or reply[0] != b"closing" or not reply[1].isdigit():
        return 3
    return 0 if wait_process_exit(int(reply[1]), timeout) else 3


def serve_instance(server, window) -> None:
    """Atende "show" (segunda abertura) e "quit" (instalador e desinstalador)."""
    def accept():
        while (socket := server.nextPendingConnection()) is not None:
            def read(socket=socket):
                command = bytes(socket.readAll())
                if command == b"show":
                    window.restore()
                elif command == b"quit":
                    busy = bool(window.runtime.current_task)
                    socket.write(b"busy" if busy else b"closing %d" % os.getpid())
                    socket.flush()
                    if not busy:
                        window.quit()
            socket.readyRead.connect(read)
            socket.disconnected.connect(socket.deleteLater)
            if socket.bytesAvailable():
                read()
    server.newConnection.connect(accept)
    accept()


def establish_instance(name=None):
    name = name or instance_name()
    app = QApplication.instance() or QApplication([])
    socket = QLocalSocket()
    socket.connectToServer(name)
    if socket.waitForConnected(300):
        socket.write(b"show")
        socket.waitForBytesWritten(300)
        socket.disconnectFromServer()
        return app, None
    server = QLocalServer()
    if not server.listen(name):
        QLocalServer.removeServer(name)
        if not server.listen(name):
            raise RuntimeError("Não foi possível iniciar a instância local do Nexus.")
    return app, server


def run_desktop(runtime, server, *, start_minimized=False):
    app = QApplication.instance() or QApplication([])
    font_file = Path("C:/Windows/Fonts/segoeui.ttf")
    if font_file.is_file():
        QFontDatabase.addApplicationFont(str(font_file))
    app.setFont(QFont("Segoe UI", 10))
    app.setQuitOnLastWindowClosed(False)
    splash = QSplashScreen(QPixmap(420, 180))
    splash.showMessage("Inicializando Nexus Local Agent…", Qt.AlignCenter)
    splash.show()
    app.processEvents()
    worker = threading.Thread(target=runtime.run, name="nexus-agent", daemon=True)
    worker.start()
    window = AgentWindow(runtime, worker)
    window.winId()  # Garante a janela nativa que recebe o fim de sessão, mesmo iniciando oculta.
    serve_instance(server, window)
    window._apply_theme()
    splash.finish(window)
    if not start_minimized:
        window.show()
    try:
        # "Sair" pode concluir durante a splash, antes de existir o loop principal.
        return 0 if window.finished else app.exec()
    finally:
        if not window.finished:
            from modules.local_agent.lifecycle import drain
            drain(window.runtime, window.worker)
