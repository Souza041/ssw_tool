from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import platform
import re
import threading
import time
from uuid import UUID, uuid4
from typing import Any, Callable

import requests

from modules.local_agent.config import ExecutorSettings, GCE_MAX_REPORT_BYTES, GCE_QUERY_TASK, MANUAL_SSW_ARTIFACT_TASKS
from modules.local_agent.contracts import checked_log_message, checked_task, permission_revision
from modules.local_agent.remote_auth import response_proof


Handler = Callable[[dict[str, Any], "ExecutionContext"], dict[str, Any]]
logger = logging.getLogger(__name__)
OP930_TASK = "ssw.manual.incidentes_op930"


class AgentProtocolError(RuntimeError):
    def __init__(self, message, *, category="protocol", endpoint="-", status=None, job_id=None):
        super().__init__(message)
        self.category, self.endpoint, self.status, self.job_id = category, endpoint, status, job_id

    @property
    def transient(self):
        return (self.category in {"timeout", "connection", "dns"}
                or (self.category == "proxy" and self.status is None)
                or self.status in {500, 502, 503, 504})


def failure_category(exc):
    from ssw.browser_transport import SSWBrowserAuthenticationError, SSWUncertainResultError

    if isinstance(exc, AgentProtocolError):
        return exc.category
    if isinstance(exc, SSWBrowserAuthenticationError):
        return "session_expired"
    if isinstance(exc, SSWUncertainResultError):
        return {"request_timeout": "timeout", "connection_interrupted": "connection",
                "dns_resolution": "dns", "proxy_auth_required": "proxy", "proxy_connection": "proxy",
                "tls_validation": "tls"}.get(exc.reason, "transport")
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(exc, requests.exceptions.SSLError):
        return "tls"
    if isinstance(exc, (requests.exceptions.Timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "connection"
    if isinstance(exc, requests.HTTPError):
        return "http"
    return failure_category(exc.__cause__) if exc.__cause__ is not None else "internal"


def log_failure(stage, exc, *, job_id=None, target=logger):
    # Mensagens de bibliotecas podem conter URLs, cookies e argumentos SQL.
    # Use apenas dados estruturados e a localização da última chamada Python.
    cause = exc
    while cause.__cause__ is not None:
        cause = cause.__cause__
    trace = cause.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    location = "-"
    if trace is not None:
        code = trace.tb_frame.f_code
        location = f"{code.co_filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{trace.tb_lineno}"
    reference = job_id or getattr(exc, "job_id", None)
    try:
        reference = str(UUID(str(reference))) if reference else "-"
    except ValueError:
        reference = "-"
    response = getattr(exc, "response", None)
    if response is None:
        response = getattr(cause, "response", None)
    status = getattr(exc, "status", None) or getattr(response, "status_code", None)
    endpoint = getattr(exc, "endpoint", "-") if isinstance(exc, AgentProtocolError) else "-"
    source_endpoint = getattr(exc, "op101_endpoint", None) or getattr(cause, "op101_endpoint", None)
    if source_endpoint in {"/bin/ssw0385", "/bin/ssw0053"}:
        endpoint = source_endpoint
    target.warning("Falha do agente etapa=%s job=%s endpoint=%s status=%s categoria=%s excecao=%s causa=%s origem=%s",
                   stage, reference, endpoint,
                   status if type(status) is int else "-", failure_category(exc), type(exc).__name__,
                   type(cause).__name__, location)


class AgentClient:
    def __init__(self, settings: ExecutorSettings, session: requests.Session | None = None,
                 *, agent_version: str | None = None):
        self.settings = settings
        self.session = session or requests.Session()
        self.agent_version = agent_version
        self.permission_revision: str | None = None
        self.permissions: list[str] = []
        self.last_contact_at: str | None = None
        self.last_latency_ms: int | None = None
        self.headers = {
            "Authorization": f"Bearer {settings.token}",
            "X-Nexus-Agent-Id": settings.agent_id,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        request_id = uuid4().hex
        response = None
        endpoint = path if path in {
            "/api/local-agent/v1/" + name for name in
            ("claim", "heartbeat", "logs", "complete", "op930-reconcile", "remote-auth/claim", "remote-auth/complete", "logout")
        } else "-"
        try:
            response = self.session.post(
                f"{self.settings.server_url}{path}",
                headers={**self.headers, "X-Nexus-Request-Id": request_id},
                json=payload,
                timeout=self.settings.request_timeout_seconds,
            )
            response.raise_for_status()
            data = response.json()
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            raise AgentProtocolError(f"Servidor Nexus HTTP {code}.", endpoint=endpoint,
                                     category={401: "unauthorized", 403: "forbidden", 407: "proxy"}.get(code, "http"),
                                     status=code, job_id=payload.get("job_id")) from exc
        except (requests.RequestException, ValueError) as exc:
            raise AgentProtocolError(f"Falha de comunicação com a VPS: {type(exc).__name__}.",
                                     endpoint=endpoint, category=failure_category(exc),
                                     job_id=payload.get("job_id")) from exc
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            if elapsed_ms >= 500 and endpoint != "-":
                logger.warning("Nexus HTTP lento requisicao=%s job=%s endpoint=%s status=%s latencia_ms=%s",
                               request_id, payload.get("job_id", "-"), endpoint,
                               getattr(response, "status_code", "-"), elapsed_ms)
        if not isinstance(data, dict):
            raise AgentProtocolError("Resposta inválida da VPS.", endpoint=endpoint, job_id=payload.get("job_id"))
        self.last_contact_at = datetime.now(timezone.utc).isoformat()
        self.last_latency_ms = round((time.monotonic() - started) * 1000)
        return data

    def claim(self, capabilities: list[str]) -> dict[str, Any]:
        from ssw.browser_transport import browser_session_snapshot

        payload: dict[str, Any] = {
            "capabilities": capabilities,
            "sessions": browser_session_snapshot(),
        }
        if self.agent_version is None:
            return self._post("/api/local-agent/v1/claim", payload)

        payload.update(agent_version=self.agent_version, permission_revision=self.permission_revision)
        response = self._post("/api/local-agent/v1/claim", payload)
        snapshot = response.get("permissions")
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("tasks"), list):
            raise AgentProtocolError("A VPS não oferece sincronização de permissões.")
        try:
            tasks = frozenset(checked_task(task) for task in snapshot["tasks"])
        except ValueError:
            raise AgentProtocolError("Lista de permissões inválida.") from None
        revision = permission_revision(tasks)
        if snapshot.get("revision") != revision:
            raise AgentProtocolError("Revisão de permissões inválida.")
        job = response.get("job")
        if job is not None and (
            self.permission_revision != revision or not isinstance(job, dict)
            or not isinstance(job.get("task"), str) or job["task"] not in tasks
            or job["task"] not in capabilities
        ):
            raise AgentProtocolError("A tarefa não pertence às permissões sincronizadas.")
        self.permission_revision = revision
        self.permissions = sorted(tasks)
        return response

    def heartbeat(
        self, job_id: str, lease_token: str, current: int, total: int
    ) -> dict[str, Any]:
        return self._post("/api/local-agent/v1/heartbeat", {
            "job_id": job_id,
            "lease_token": lease_token,
            "progress_current": current,
            "progress_total": total,
        })

    def reconcile_op930(self, job_id: str, lease_token: str, session_binding: str) -> dict[str, Any]:
        return self._post("/api/local-agent/v1/op930-reconcile", {
            "job_id": job_id, "lease_token": lease_token,
            "session_binding": session_binding,
        })

    def independent(self) -> "AgentClient":
        """A separate HTTP connection pool for lease traffic."""
        if not isinstance(self.session, requests.Session):
            # Injectable transports used by isolated integration tests.
            return AgentClient(self.settings, session=self.session, agent_version=self.agent_version)
        session = requests.Session()
        session.trust_env = self.session.trust_env
        session.proxies = dict(self.session.proxies)
        session.verify = self.session.verify
        session.cert = self.session.cert
        return AgentClient(self.settings, session=session, agent_version=self.agent_version)

    def refresh_connection(self) -> None:
        """Re-evaluate Nexus proxy routing after a network change, off the UI thread."""
        if os.name != "nt" or not isinstance(self.session, requests.Session):
            return
        from modules.local_agent.windows_app import _proxy_session

        replacement = _proxy_session(self.settings.server_url)
        previous = self.session
        self.session = replacement
        previous.close()

    def logs(self, job_id: str, lease_token: str, entries: list[dict[str, str]]) -> None:
        self._post("/api/local-agent/v1/logs", {
            "job_id": job_id, "lease_token": lease_token, "entries": entries,
        })

    def complete(
        self,
        job_id: str,
        lease_token: str,
        *,
        succeeded: bool,
        result: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        return self._post("/api/local-agent/v1/complete", {
            "job_id": job_id,
            "lease_token": lease_token,
            "succeeded": succeeded,
            "result": result or {},
            "error_message": error_message,
        })

    def remote_auth_claim(self) -> dict[str, Any]:
        return self._post("/api/local-agent/v1/remote-auth/claim", {})

    def upload_gce_report(self, job_id: str, lease_token: str, kind: str, content: bytes) -> None:
        if not 0 < len(content) <= GCE_MAX_REPORT_BYTES:
            raise ValueError("Relatório GCE vazio ou acima do limite.")
        endpoint = "/api/local-agent/v1/gce-reports/{job_id}/{kind}"
        for attempt in range(3):
            request_id = uuid4().hex
            started = time.monotonic()
            try:
                response = self.session.put(
                    f"{self.settings.server_url}/api/local-agent/v1/gce-reports/{job_id}/{kind}",
                    headers={
                        **self.headers, "Content-Type": "application/octet-stream",
                        "X-Nexus-Lease": lease_token,
                        "X-Nexus-SHA256": hashlib.sha256(content).hexdigest(),
                        "X-Nexus-Request-Id": request_id,
                    },
                    data=content, timeout=max(60, self.settings.request_timeout_seconds),
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                error = AgentProtocolError("Falha de comunicação durante a transferência GCE.",
                                           endpoint=endpoint, category=failure_category(exc),
                                           job_id=job_id)
                error.__cause__ = exc
            else:
                if response.status_code == 204:
                    return
                error = AgentProtocolError("A VPS rejeitou a transferência do relatório GCE.",
                                           endpoint=endpoint, job_id=job_id,
                                           category="proxy" if response.status_code == 407 else "http",
                                           status=response.status_code)
            finally:
                elapsed_ms = round((time.monotonic() - started) * 1000)
                if elapsed_ms >= 500:
                    logger.warning("Nexus upload lento requisicao=%s job=%s endpoint=%s latencia_ms=%s",
                                   request_id, job_id, endpoint, elapsed_ms)
            if attempt == 2 or not error.transient:
                raise error
            time.sleep(0.5 * (attempt + 1))

    def download_resume(self, job_id: str, lease_token: str, source_id: str, kind: str):
        endpoint = "/api/local-agent/v1/op930-resume"
        try:
            response = self.session.get(
                f"{self.settings.server_url}{endpoint}/{job_id}/{source_id}/{kind}",
                headers={**self.headers, "X-Nexus-Lease": lease_token},
                timeout=max(60, self.settings.request_timeout_seconds),
                allow_redirects=False,
            )
            response.raise_for_status()
            content = response.content
            digest = response.headers.get("X-Nexus-SHA256", "")
        except requests.RequestException as exc:
            raise AgentProtocolError("Arquivo de recuperação OP930 indisponível.",
                                     endpoint=endpoint, category=failure_category(exc), job_id=job_id) from exc
        if not 0 < len(content) <= GCE_MAX_REPORT_BYTES or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise AgentProtocolError("Arquivo de recuperação OP930 inválido.", endpoint=endpoint, job_id=job_id)
        return content, digest

    def remote_auth_complete(
        self,
        *,
        request_id: str,
        lease_token: str,
        challenge: str,
        identity_fingerprint: str,
        accepted: bool,
    ) -> dict[str, Any]:
        proof = response_proof(
            self.settings.token,
            request_id=request_id,
            challenge=challenge,
            identity=identity_fingerprint,
            agent_id=self.settings.agent_id,
            accepted=accepted,
        )
        return self._post("/api/local-agent/v1/remote-auth/complete", {
            "request_id": request_id,
            "lease_token": lease_token,
            "accepted": accepted,
            "identity_fingerprint": identity_fingerprint,
            "proof": proof,
        })


class HandlerRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, task: str, handler: Handler) -> None:
        task = checked_task(task)
        if task in self._handlers:
            raise ValueError(f"Handler duplicado: {task}.")
        if not callable(handler):
            raise TypeError("Handler precisa ser chamável.")
        self._handlers[task] = handler

    def capabilities(self) -> list[str]:
        return sorted(self._handlers)

    def get(self, task: str) -> Handler:
        try:
            return self._handlers[task]
        except KeyError:
            raise LookupError(f"Handler não registrado: {task}.") from None


@dataclass
class Progress:
    current: int = 0
    total: int = 0


class ExecutionContext:
    def __init__(self, log_callback: Callable[[str, str], None],
                 gce_upload: Callable[[str, bytes], None] | None = None) -> None:
        self.progress = Progress()
        self.cancel_event = threading.Event()
        self.cancellation_reason = "Execução cancelada pelo servidor."
        self._log_callback = log_callback
        self._gce_upload = gce_upload
        self._lock = threading.Lock()
        self.on_confirmed: Callable[[], None] | None = None

    def log(self, message: str, level: str = "INFO") -> None:
        safe = checked_log_message(message, maximum_bytes=4096)
        normalized_level = level.upper()
        if normalized_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("Nível de log inválido.")
        self._log_callback(normalized_level, safe)

    def set_progress(self, current: int, total: int) -> None:
        if current < 0 or total < 0 or (total and current > total):
            raise ValueError("Progresso inválido.")
        with self._lock:
            self.progress = Progress(current, total)
        callback = getattr(self, "progress_callback", None)
        if callback is not None:
            callback(current, total)

    def progress_snapshot(self) -> Progress:
        with self._lock:
            return Progress(self.progress.current, self.progress.total)

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        gate = getattr(self, "authorization_gate", None)
        if gate is not None:
            gate()
        if self.cancelled():
            raise RuntimeError(self.cancellation_reason)

    def upload_gce_report(self, kind: str, content: bytes) -> None:
        self.raise_if_cancelled()
        if self._gce_upload is None:
            raise RuntimeError("Transferência GCE não autorizada para esta tarefa.")
        self._gce_upload(kind, content)


class _Heartbeat:
    def __init__(
        self,
        client: AgentClient,
        job_id: str,
        lease_token: str,
        context: ExecutionContext,
        lease_seconds: int,
        *, tolerate_transient: bool = False,
    ) -> None:
        self.client = client
        self.job_id = job_id
        self.lease_token = lease_token
        self.context = context
        self.interval = max(1, min(10, lease_seconds // 3))
        self.grace = min(30, lease_seconds / 2) if tolerate_transient else 0
        self.stop_event = threading.Event()
        self.lost_lease = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=self.interval + 1)

    def _run(self) -> None:
        last_confirmed = time.monotonic()
        wait = self.interval
        while not self.stop_event.wait(wait):
            progress = self.context.progress_snapshot()
            try:
                state = self.client.heartbeat(
                    self.job_id, self.lease_token, progress.current, progress.total
                )
                if state.get("cancellation_requested"):
                    self.context.cancellation_reason = "Execução cancelada pelo servidor."
                    self.context.cancel_event.set()
                    return
                last_confirmed, wait = time.monotonic(), self.interval
            except AgentProtocolError as exc:
                log_failure("heartbeat", exc, job_id=self.job_id)
                if exc.transient and time.monotonic() + 2 < last_confirmed + self.grace:
                    wait = 2
                    continue
                self.lost_lease.set()
                self.context.cancellation_reason = (
                    f"Heartbeat sem confirmação; lease não confiável ({exc.category})."
                )
                self.context.cancel_event.set()
                return


def _op930_session_ready(workspace) -> bool:
    if workspace.artifact("archive"):
        return True
    from ssw.browser_transport import browser_session_snapshot

    expected = workspace.payload()
    return any(
        row.get("session_binding") == expected.get("session_binding")
        and row.get("observed_unit") == expected.get("unidade")
        and row.get("state") in {"authenticated", "busy"}
        for row in browser_session_snapshot()
    )


class _OP930Lease:
    """Independent lease and log loops; worker crosses an authorization gate."""

    def __init__(self, client: AgentClient, workspace, context: ExecutionContext,
                 lease_seconds: int, on_event=None):
        self.client = client.independent()
        self.log_client = client.independent()
        self.workspace = workspace
        self.context = context
        self.lease_seconds = lease_seconds
        self.on_event = on_event
        self._token = workspace.lease_token()
        self._lock = threading.Lock()
        self.authorized = threading.Event()
        self.authorized.set()
        self.stop_event = threading.Event()
        self.confirmed_until = time.monotonic() + lease_seconds - 5
        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                                 name="op930-lease")
        self.outbox_thread = threading.Thread(target=self._outbox_loop, daemon=True,
                                              name="op930-outbox")
        self._state = "executando"
        self._last_refresh = 0.0
        self._last_log_refresh = 0.0

    def token(self):
        with self._lock:
            return self._token

    def _set_state(self, state):
        if state == self._state:
            return
        self._state = state
        self.workspace.put("status", state)
        if self.on_event:
            try:
                self.on_event(state, OP930_TASK, self.context)
            except Exception:
                pass

    def start(self):
        self.heartbeat_thread.start()
        self.outbox_thread.start()

    def stop(self):
        self.stop_event.set()
        self.heartbeat_thread.join(timeout=1)
        self.outbox_thread.join(timeout=1)
        for session in (self.client.session, self.log_client.session):
            if hasattr(session, "close"):
                session.close()

    def wait_authorized(self):
        while not self.authorized.wait(1):
            if self.context.cancelled():
                raise RuntimeError(self.context.cancellation_reason)
        if self.context.cancelled():
            raise RuntimeError(self.context.cancellation_reason)

    def _fatal(self, exc):
        self.authorized.clear()
        self.context.cancellation_reason = f"Autorização OP930 perdida ({exc.category})."
        self.context.cancel_event.set()
        self._set_state("bloqueado")

    def _heartbeat_loop(self):
        while not self.stop_event.is_set() and not self.context.cancelled():
            progress = self.context.progress_snapshot()
            try:
                state = self.client.heartbeat(self.workspace.job_id, self.token(),
                                              progress.current, progress.total)
                if state.get("cancellation_requested"):
                    self.context.cancellation_reason = "Execução cancelada pelo servidor."
                    self.context.cancel_event.set()
                    self.authorized.clear()
                    self._set_state("cancelado")
                    return
                self.confirmed_until = time.monotonic() + self.lease_seconds - 5
                self.authorized.set()
                self._set_state("executando")
                wait = max(2, min(10, self.lease_seconds // 3))
            except AgentProtocolError as exc:
                log_failure("heartbeat", exc, job_id=self.workspace.job_id)
                if exc.status == 409:
                    self.authorized.clear()
                    self._set_state("pausado")
                    if not _op930_session_ready(self.workspace):
                        self.stop_event.wait(2)
                        continue
                    try:
                        response = self.client.reconcile_op930(
                            self.workspace.job_id, self.token(),
                            str(self.workspace.payload().get("session_binding") or ""),
                        )
                        with self._lock:
                            self._token = response["lease_token"]
                            self.workspace.put("lease_token", self._token, private=True)
                        self.confirmed_until = time.monotonic() + self.lease_seconds - 5
                        self.authorized.set()
                        self._set_state("retomando")
                        wait = 0
                    except AgentProtocolError as recovery_error:
                        log_failure("reconciliacao", recovery_error, job_id=self.workspace.job_id)
                        if not recovery_error.transient:
                            self._fatal(recovery_error)
                            return
                        wait = 2
                elif exc.transient:
                    if time.monotonic() - self._last_refresh >= 30:
                        self._last_refresh = time.monotonic()
                        try:
                            getattr(self.client, "refresh_connection", lambda: None)()
                        except (OSError, ValueError, RuntimeError, requests.RequestException) as refresh_error:
                            log_failure("proxy_nexus", refresh_error, job_id=self.workspace.job_id)
                    if time.monotonic() >= self.confirmed_until:
                        self.authorized.clear()
                        self._set_state("pausado")
                    else:
                        self._set_state("reconectando")
                    wait = 2
                else:
                    self._fatal(exc)
                    return
            self.stop_event.wait(wait)

    def _outbox_loop(self):
        while not self.stop_event.wait(1) and not self.context.cancelled():
            if not self.authorized.is_set():
                continue
            entries = self.workspace.pending_logs()
            if not entries:
                continue
            try:
                self.log_client.logs(self.workspace.job_id, self.token(), entries)
                self.workspace.acknowledge_logs([row["event_id"] for row in entries])
            except AgentProtocolError as exc:
                log_failure("logs", exc, job_id=self.workspace.job_id)
                if exc.transient and time.monotonic() - self._last_log_refresh >= 30:
                    self._last_log_refresh = time.monotonic()
                    try:
                        getattr(self.log_client, "refresh_connection", lambda: None)()
                    except (OSError, ValueError, RuntimeError, requests.RequestException) as refresh_error:
                        log_failure("proxy_nexus", refresh_error, job_id=self.workspace.job_id)
                if not exc.transient and exc.status != 409:
                    self._fatal(exc)
                    return


class LocalAgentExecutor:
    def __init__(self, client: AgentClient, registry: HandlerRegistry, on_event=None):
        self.client = client
        self.registry = registry
        self.on_event = on_event

    def run_once(self) -> bool:
        from modules.local_agent.op930_workspace import OP930Workspace

        pending = OP930Workspace.pending()
        if pending:
            workspace = pending[0]
            try:
                with workspace.exclusive():
                    return self._resume_op930(workspace)
            except BlockingIOError:
                return False

        response = self.client.claim(self.registry.capabilities())
        job = response.get("job")
        if job is None:
            return False
        if not isinstance(job, dict):
            raise AgentProtocolError("Job inválido recebido da VPS.")
        job_id = str(job.get("id") or "")
        task = str(job.get("task") or "")
        lease_token = str(job.get("lease_token") or "")
        payload = job.get("payload")
        if not job_id or not lease_token or not isinstance(payload, dict):
            raise AgentProtocolError("Contrato de job incompleto.")
        if task == OP930_TASK:
            workspace = OP930Workspace(job_id)
            try:
                with workspace.exclusive():
                    workspace.initialize(payload, lease_token, self.client.settings.agent_id)
                    return self._run_op930(job, response, workspace)
            except BlockingIOError:
                return False

        buffered_logs: list[dict[str, str]] = []

        def log_callback(level: str, message: str) -> None:
            buffered_logs.append({"level": level, "message": message,
                                  "event_at": datetime.now(timezone.utc).isoformat()})
            if len(buffered_logs) >= 10:
                try:
                    self.client.logs(job_id, lease_token, list(buffered_logs))
                except AgentProtocolError as exc:
                    log_failure("logs", exc, job_id=job_id)
                    if task != OP930_TASK or not exc.transient:
                        raise
                finally:
                    buffered_logs.clear()

        def upload(kind: str, content: bytes) -> None:
            self.client.upload_gce_report(job_id, lease_token, kind, content)

        context = ExecutionContext(
            log_callback, gce_upload=upload if task == GCE_QUERY_TASK or task in MANUAL_SSW_ARTIFACT_TASKS else None,
        )
        context.job_id = job_id
        context.download_resume = lambda source_id, kind: self.client.download_resume(
            job_id, lease_token, source_id, kind)
        context.agent_scope = str(getattr(getattr(self.client, "settings", None), "agent_id", ""))
        if self.on_event:
            try:
                self.on_event("started", task, context)
            except Exception:
                pass
        heartbeat = _Heartbeat(
            self.client,
            job_id,
            lease_token,
            context,
            int(response.get("lease_seconds") or 120),
            tolerate_transient=task == OP930_TASK,
        )
        heartbeat.start()
        succeeded = False
        result: dict[str, Any] = {}
        error_message: str | None = None
        try:
            context.log(f"Iniciando handler permitido: {task}.")
            handler = self.registry.get(task)
            result = handler(payload, context)
            if not isinstance(result, dict):
                raise TypeError("Handler deve retornar um objeto JSON.")
            context.raise_if_cancelled()
            succeeded = True
            context.log("Handler concluído com sucesso.")
        except BaseException as exc:
            log_failure("handler", exc, job_id=job_id)
            error_message = (
                f"{type(exc).__name__}: {context.cancellation_reason}"
                if isinstance(exc, RuntimeError) and context.cancelled()
                else f"{type(exc).__name__}: falha no handler ({failure_category(exc)})"
            )
            try:
                context.log(error_message, "ERROR")
            except Exception:
                pass
        finally:
            heartbeat.stop()
            if self.on_event:
                try:
                    self.on_event("completed" if succeeded else "failed", task, context)
                except Exception:
                    pass

        final_progress = context.progress_snapshot()
        try:
            final_state = self.client.heartbeat(
                job_id,
                lease_token,
                final_progress.current,
                final_progress.total,
            )
            if final_state.get("cancellation_requested"):
                context.cancel_event.set()
        except AgentProtocolError as exc:
            # A conclusão abaixo preserva o comportamento fail-closed do lease.
            log_failure("heartbeat_final", exc, job_id=job_id)

        if buffered_logs:
            try:
                self.client.logs(job_id, lease_token, buffered_logs)
            except AgentProtocolError as exc:
                log_failure("logs_finais", exc, job_id=job_id)
        for attempt in range(2):
            try:
                completion = self.client.complete(
                    job_id,
                    lease_token,
                    succeeded=succeeded,
                    result=result if succeeded else {},
                    error_message=error_message,
                )
                break
            except AgentProtocolError as exc:
                if attempt or not exc.transient:
                    raise
                log_failure("confirmacao_conclusao", exc, job_id=job_id)
        if (succeeded and isinstance(completion, dict) and completion.get("status") == "SUCCEEDED"
                and context.on_confirmed):
            try:
                context.on_confirmed()
            except OSError as exc:
                log_failure("limpeza_retomada", exc, job_id=job_id)
        return True

    def _resume_op930(self, workspace) -> bool:
        token = workspace.lease_token()
        completion = workspace.get("completion")
        if not _op930_session_ready(workspace):
            workspace.put("status", "pausado")
            return False
        if completion and not workspace.pending_logs():
            saved = json.loads(completion)
            try:
                receipt = self.client.complete(workspace.job_id, token, **saved)
                workspace.put("status", "concluido" if receipt.get("status") == "SUCCEEDED" else "falhou")
                return True
            except AgentProtocolError as exc:
                if exc.transient:
                    log_failure("confirmacao_pendente", exc, job_id=workspace.job_id)
                    return False
                if exc.status != 409:
                    workspace.put("status", "bloqueado")
                    raise
        try:
            response = self.client.reconcile_op930(
                workspace.job_id, token,
                str(workspace.payload().get("session_binding") or ""),
            )
        except AgentProtocolError as exc:
            if not exc.transient:
                workspace.put("status", "bloqueado")
            log_failure("retomada_op930", exc, job_id=workspace.job_id)
            return False
        workspace.put("lease_token", response["lease_token"], private=True)
        job = {"id": workspace.job_id, "task": OP930_TASK,
               "lease_token": response["lease_token"], "payload": workspace.payload()}
        return self._run_op930(job, response, workspace)

    def _run_op930(self, job: dict[str, Any], response: dict[str, Any], workspace) -> bool:
        job_id = workspace.job_id
        payload = job["payload"]
        def log_callback(level: str, message: str) -> None:
            workspace.add_log(level, message)

        context = ExecutionContext(log_callback)
        context.job_id = job_id
        context.agent_scope = self.client.settings.agent_id
        context.op930_workspace = workspace
        context.progress_callback = lambda current, total: workspace.put(
            "progress", json.dumps([current, total]))
        previous_progress = workspace.get("progress")
        if previous_progress:
            current, total = json.loads(previous_progress)
            context.set_progress(current, total)
        lease = _OP930Lease(self.client, workspace, context,
                            int(response.get("lease_seconds") or 120), self.on_event)
        context.authorization_gate = lease.wait_authorized

        def upload(kind: str, content: bytes) -> None:
            while True:
                lease.wait_authorized()
                try:
                    self.client.upload_gce_report(job_id, lease.token(), kind, content)
                    return
                except AgentProtocolError as exc:
                    log_failure("op930_upload", exc, job_id=job_id)
                    if not exc.transient and exc.status != 409:
                        raise
                    if exc.transient:
                        try:
                            getattr(self.client, "refresh_connection", lambda: None)()
                        except (OSError, ValueError, RuntimeError, requests.RequestException) as refresh_error:
                            log_failure("proxy_nexus", refresh_error, job_id=job_id)
                    time.sleep(2)

        context._gce_upload = upload
        context.download_resume = lambda source_id, kind: self.client.download_resume(
            job_id, lease.token(), source_id, kind)
        if self.on_event:
            self.on_event("started", OP930_TASK, context)
        lease.start()
        succeeded = False
        result: dict[str, Any] = {}
        error_message = None
        try:
            context.log("Iniciando ou retomando OP930.")
            result = self.registry.get(OP930_TASK)(payload, context)
            if not isinstance(result, dict):
                raise TypeError("Handler deve retornar um objeto JSON.")
            context.raise_if_cancelled()
            succeeded = True
            context.log("OP930 concluída; aguardando confirmação do servidor.")
        except BaseException as exc:
            log_failure("handler", exc, job_id=job_id)
            error_message = (f"{type(exc).__name__}: {context.cancellation_reason}"
                             if isinstance(exc, RuntimeError) and context.cancelled()
                             else f"{type(exc).__name__}: falha no handler ({failure_category(exc)})")
            workspace.add_log("ERROR", error_message)
        completion = {"succeeded": succeeded, "result": result if succeeded else {},
                      "error_message": error_message}
        workspace.put("completion", json.dumps(completion, ensure_ascii=False))
        workspace.put("stage", "confirmacao")
        try:
            while not context.cancelled():
                lease.wait_authorized()
                # Publication follows durable acknowledgment of every log. A
                # timeout may mean the server committed; event_id deduplicates.
                if workspace.pending_logs():
                    time.sleep(1)
                    continue
                try:
                    receipt = self.client.complete(job_id, lease.token(), **completion)
                    workspace.put("status", "concluido" if receipt.get("status") == "SUCCEEDED" else "falhou")
                    if receipt.get("status") == "SUCCEEDED" and context.on_confirmed:
                        context.on_confirmed()
                    break
                except AgentProtocolError as exc:
                    log_failure("op930_complete", exc, job_id=job_id)
                    if not exc.transient and exc.status != 409:
                        workspace.put("status", "bloqueado")
                        break
                    time.sleep(2)
            if context.cancelled():
                workspace.put("status", "cancelado" if "cancelada" in context.cancellation_reason else "bloqueado")
        finally:
            lease.stop()
            if self.on_event:
                self.on_event("completed" if workspace.get("status") == "concluido" else "failed",
                              OP930_TASK, context)
        return True

    def run_forever(self, *, poll_seconds: int, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                worked = self.run_once()
            except AgentProtocolError as exc:
                log_failure("poll", exc)
                worked = False
            if not worked:
                stop_event.wait(poll_seconds)


def register_builtin_handlers(registry: HandlerRegistry) -> None:
    def system_ping(payload: dict[str, Any], context: ExecutionContext) -> dict[str, Any]:
        context.set_progress(0, 1)
        context.log("Teste local do executor iniciado.")
        context.raise_if_cancelled()
        context.set_progress(1, 1)
        return {
            "ok": True,
            "message": str(payload.get("message") or "pong")[:200],
            "platform": platform.system(),
        }

    registry.register("system.ping", system_ping)
