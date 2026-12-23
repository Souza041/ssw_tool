from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import sys
import time
import re
from typing import Any, Iterator
import uuid

from modules.local_agent.contracts import (
    checked_json_object,
    checked_log_message,
    checked_task,
    decoded_object,
    permission_revision,
)
from modules.local_agent.config import (
    GCE_MAX_REPORT_BYTES, GCE_PIPELINE_TASK, GCE_QUERY_TASK, GCE_REPORTS,
    MANUAL_ARTIFACT_KIND, MANUAL_SSW_ARTIFACT_TASKS, MANUAL_SSW_QUEUE_SECONDS, MANUAL_SSW_TASKS, individual_task_grants,
    OP380_QUEUE_SECONDS, OP380_WRITE_QUEUE_SECONDS, OP380_TASK, OP380_WRITE,
)
from ssw.domains import DEFAULT_DOMAIN, allowed_domains, domain_allowed


_schema_lock = threading.Lock()
_writer_locks_guard = threading.Lock()
_writer_locks: dict[Path, threading.Lock] = {}
_writer_owners: dict[Path, tuple[str, float]] = {}
request_id_context: ContextVar[str] = ContextVar("nexus_request_id", default="-")


@contextmanager
def _writer_slot(path: Path, operation: str = "initialize"):
    key = path.resolve()
    with _writer_locks_guard:
        lock = _writer_locks.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=_LOCK_WINDOW):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with _writer_locks_guard:
            owner, since = _writer_owners.get(key, ("unknown", time.monotonic()))
        logger.warning("SQLite Local Agent ocupado requisicao=%s etapa=writer_slot codigo=5 janela_s=%s operacao=%s titular=%s titular_s=%.3f",
                       request_id_context.get(), _LOCK_WINDOW, operation, owner, time.monotonic() - since)
        raise exc
    started = time.monotonic()
    with _writer_locks_guard:
        _writer_owners[key] = (operation, started)
    try:
        yield
    finally:
        elapsed = time.monotonic() - started
        with _writer_locks_guard:
            _writer_owners.pop(key, None)
        lock.release()
        if elapsed >= 0.5:
            logger.warning("SQLite Local Agent escrita lenta requisicao=%s operacao=%s duracao_s=%.3f",
                           request_id_context.get(), operation, elapsed)

_initialized_databases: dict[Path, tuple[int, int]] = {}
_LOCK_WINDOW = 4.0
_LOCK_SLICE_MS = 250
_BODY_TIMEOUT_MS = 2000
logger = logging.getLogger(__name__)


def _acquire_sqlite(stage, operation):
    """Repete apenas preparação sem efeitos ou um BEGIN ainda não adquirido."""
    deadline = time.monotonic() + _LOCK_WINDOW
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0)
            if (code & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("SQLite Local Agent ocupado etapa=%s codigo=%s janela_s=%s",
                               stage, code, _LOCK_WINDOW)
                raise
            time.sleep(min(0.05, remaining))


OP930_DURABLE_MIN_VERSION = (0, 2, 20)


def agent_version_at_least(version: object, minimum: tuple[int, ...]) -> bool:
    """Compara versões X.Y.Z numericamente; formatos desconhecidos não atendem ao mínimo."""
    match = re.fullmatch(r"([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})", str(version or "").strip())
    return bool(match) and tuple(int(part) for part in match.groups()) >= minimum


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


# Uma identidade nunca contém ":"; nenhum pareamento criado pela web colide com este prefixo.
RECOVERY_PREFIX = "recovery:"


class BootstrapReplayError(RuntimeError):
    pass


class BootstrapRateLimitError(RuntimeError):
    pass


class LocalAgentRepository:
    def __init__(
        self,
        database_path: Path,
        *,
        max_payload_bytes: int = 65536,
        max_result_bytes: int = 65536,
        max_log_bytes: int = 4096,
    ) -> None:
        self.database_path = Path(database_path).absolute()
        self.max_payload_bytes = max_payload_bytes
        self.max_result_bytes = max_result_bytes
        self.max_log_bytes = max_log_bytes
        self.database_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if self.database_path.is_symlink():
            raise RuntimeError("O banco do Local Agent não pode ser um link simbólico.")
        if not self.database_path.exists():
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                descriptor = os.open(self.database_path, flags, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        stat = self.database_path.stat()
        file_identity = (stat.st_dev, stat.st_ino)
        if _initialized_databases.get(self.database_path) != file_identity:
            with _schema_lock:
                if _initialized_databases.get(self.database_path) != file_identity:
                    self._initialize()
                    _initialized_databases[self.database_path] = file_identity

    def _configured_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=_LOCK_SLICE_MS / 1000)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(f"PRAGMA busy_timeout={_BODY_TIMEOUT_MS}")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = _acquire_sqlite("configuracao", self._configured_connection)
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        operation = sys._getframe(2).f_code.co_name
        started = time.monotonic()
        with _writer_slot(self.database_path, operation):
            acquired = time.monotonic()
            configured = begun = body_end = commit_end = acquired
            try:
                with self._connect() as connection:
                    configured = time.monotonic()
                    with connection:
                        connection.execute(f"PRAGMA busy_timeout={_LOCK_SLICE_MS}")
                        _acquire_sqlite("begin", lambda: connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN"))
                        connection.execute(f"PRAGMA busy_timeout={_BODY_TIMEOUT_MS}")
                        begun = time.monotonic()
                        try:
                            yield connection
                        finally:
                            body_end = time.monotonic()
                    commit_end = time.monotonic()
            finally:
                ended = time.monotonic()
                if commit_end != acquired and ended - started >= 0.5:
                    logger.warning(
                        "SQLite Local Agent fases requisicao=%s operacao=%s espera_s=%.3f conexao_s=%.3f "
                        "begin_s=%.3f corpo_s=%.3f commit_s=%.3f fechamento_s=%.3f",
                        request_id_context.get(), operation, acquired-started, configured-acquired, begun-configured,
                        body_end-begun, commit_end-body_end, ended-commit_end,
                    )

    def _initialize(self) -> None:
        if os.name != "nt":
            os.chmod(self.database_path, 0o600)
            for suffix in ("-wal", "-shm"):
                try:
                    Path(str(self.database_path) + suffix).chmod(0o600)
                except FileNotFoundError:
                    pass
        with _writer_slot(self.database_path), self._connect() as db, db:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise RuntimeError("O SQLite do Local Agent exige WAL.")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS local_agent_jobs (
                    id TEXT PRIMARY KEY,
                    task TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN (
                        'QUEUED','LEASED','SUCCEEDED','FAILED','CANCELLED'
                    )),
                    priority INTEGER NOT NULL DEFAULT 100,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    agent_id TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    cancellation_requested INTEGER NOT NULL DEFAULT 0,
                    progress_current INTEGER NOT NULL DEFAULT 0,
                    progress_total INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_jobs_claim
                    ON local_agent_jobs(status, priority, created_at);
                CREATE INDEX IF NOT EXISTS idx_local_agent_jobs_lease
                    ON local_agent_jobs(status, lease_expires_at);
                CREATE TABLE IF NOT EXISTS local_agent_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES local_agent_jobs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_logs_job
                    ON local_agent_logs(job_id, id);
                CREATE TABLE IF NOT EXISTS local_agent_agents (
                    agent_id TEXT PRIMARY KEY,
                    capabilities_json TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    current_job_id TEXT
                );
                CREATE TABLE IF NOT EXISTS local_agent_sessions (
                    session_digest TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN (
                        'authenticated','busy','reauthentication_required'
                    )),
                    operation TEXT NOT NULL DEFAULT '',
                    observed_unit TEXT NOT NULL DEFAULT '',
                    last_seen_at TEXT NOT NULL,
                    FOREIGN KEY(agent_id) REFERENCES local_agent_agents(agent_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_sessions_agent
                    ON local_agent_sessions(agent_id, last_seen_at);
                CREATE TABLE IF NOT EXISTS local_agent_credentials (
                    agent_id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    tasks_json TEXT NOT NULL,
                    machine_name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE TABLE IF NOT EXISTS local_agent_permission_audit (
                    id INTEGER PRIMARY KEY,
                    occurred_at TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    identity_key TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    task TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('grant','remove'))
                );
                CREATE TABLE IF NOT EXISTS local_agent_user_bindings (
                    identity_key TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    FOREIGN KEY(agent_id) REFERENCES local_agent_credentials(agent_id)
                );
                CREATE TABLE IF NOT EXISTS local_agent_identity_permissions (
                    identity_key TEXT PRIMARY KEY,
                    tasks_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_agent_identity_agents (
                    identity_key TEXT NOT NULL,
                    agent_id TEXT NOT NULL UNIQUE REFERENCES local_agent_credentials(agent_id),
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    PRIMARY KEY(identity_key, agent_id)
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_identity_agents_identity
                    ON local_agent_identity_agents(identity_key, revoked_at);
                CREATE TABLE IF NOT EXISTS local_agent_permission_migration_conflicts (
                    identity_key TEXT PRIMARY KEY,
                    observed_json TEXT NOT NULL,
                    intersection_json TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_agent_nexus_accounts (
                    identity_key TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    disabled_at TEXT
                );
                CREATE TABLE IF NOT EXISTS local_agent_registration_key (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    salt TEXT NOT NULL, key_hash TEXT NOT NULL,
                    rotated_at TEXT NOT NULL, rotated_by TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_agent_registration_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL, occurred_at TEXT NOT NULL, succeeded INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_registration_attempts
                    ON local_agent_registration_attempts(source,occurred_at);
                CREATE TABLE IF NOT EXISTS local_agent_provisional_devices (
                    agent_id TEXT PRIMARY KEY REFERENCES local_agent_credentials(agent_id),
                    source TEXT NOT NULL, created_at TEXT NOT NULL, bound_at TEXT
                );
                CREATE TABLE IF NOT EXISTS nexus_web_remote_sessions (
                    session_hash TEXT PRIMARY KEY,
                    dominio TEXT NOT NULL, usuario TEXT NOT NULL, unidade TEXT NOT NULL,
                    agent_id TEXT NOT NULL, session_binding TEXT NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_agent_login_flows (
                    request_id TEXT PRIMARY KEY,
                    code_challenge TEXT NOT NULL,
                    callback_url TEXT NOT NULL,
                    machine_name TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    identity_key TEXT,
                    code_hash TEXT,
                    consumed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_login_flows_rate
                    ON local_agent_login_flows(source, created_at);
                CREATE TABLE IF NOT EXISTS local_agent_login_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    identity_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    succeeded INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_login_audit_rate
                    ON local_agent_login_audit(identity_key, source, occurred_at);
                CREATE TABLE IF NOT EXISTS local_agent_access_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    identity_key TEXT NOT NULL,
                    agent_id TEXT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_agent_pairings (
                    code_hash TEXT PRIMARY KEY,
                    identity_key TEXT NOT NULL,
                    tasks_json TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT
                );
                CREATE TABLE IF NOT EXISTS local_agent_enrollment (
                    id TEXT PRIMARY KEY, identity_key TEXT NOT NULL,
                    machine_name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                    state TEXT NOT NULL, decided_by TEXT, decided_at TEXT,
                    agent_id TEXT, source TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_enrollment_source
                    ON local_agent_enrollment(source, created_at);
                CREATE TABLE IF NOT EXISTS local_agent_bootstrap_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    occurred_at TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    nonce_hash TEXT NOT NULL,
                    remote_address TEXT NOT NULL,
                    authenticated INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    job_id TEXT,
                    UNIQUE(key_id, nonce_hash)
                );
                CREATE INDEX IF NOT EXISTS idx_local_agent_bootstrap_rate
                    ON local_agent_bootstrap_audit(occurred_at, key_id, remote_address);
                CREATE TABLE IF NOT EXISTS local_agent_gce_reports (
                    job_id TEXT NOT NULL REFERENCES local_agent_jobs(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL CHECK(kind IN ('op455','op930')),
                    digest TEXT NOT NULL,
                    content BLOB NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY(job_id, kind)
                );
                CREATE INDEX IF NOT EXISTS idx_gce_reports_expiry
                    ON local_agent_gce_reports(expires_at);
                CREATE TRIGGER IF NOT EXISTS discard_failed_gce_reports
                    AFTER UPDATE OF status ON local_agent_jobs
                    WHEN NEW.task='ssw.documentos_gce.collect_ssw'
                      AND NEW.status IN ('FAILED','CANCELLED')
                BEGIN
                    DELETE FROM local_agent_gce_reports WHERE job_id=NEW.id;
                END;
            """)
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(local_agent_jobs)")
            }
            if "idempotency_key" not in columns:
                db.execute("ALTER TABLE local_agent_jobs ADD COLUMN idempotency_key TEXT")
            if "concurrency_key" not in columns:
                db.execute("ALTER TABLE local_agent_jobs ADD COLUMN concurrency_key TEXT")
            if "target_agent_id" not in columns:
                db.execute("ALTER TABLE local_agent_jobs ADD COLUMN target_agent_id TEXT")
            agent_columns = {row["name"] for row in db.execute("PRAGMA table_info(local_agent_agents)")}
            if "agent_version" not in agent_columns:
                db.execute("ALTER TABLE local_agent_agents ADD COLUMN agent_version TEXT")
            if "permission_ack" not in agent_columns:
                db.execute("ALTER TABLE local_agent_agents ADD COLUMN permission_ack TEXT")
            credential_columns = {row["name"] for row in db.execute("PRAGMA table_info(local_agent_credentials)")}
            if "expires_at" not in credential_columns:
                db.execute("ALTER TABLE local_agent_credentials ADD COLUMN expires_at TEXT")
            log_columns = {row["name"] for row in db.execute("PRAGMA table_info(local_agent_logs)")}
            if "event_at" not in log_columns:
                db.execute("ALTER TABLE local_agent_logs ADD COLUMN event_at TEXT")
            if "event_id" not in log_columns:
                db.execute("ALTER TABLE local_agent_logs ADD COLUMN event_id TEXT")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_local_agent_logs_event
                          ON local_agent_logs(job_id, event_id) WHERE event_id IS NOT NULL""")
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_local_agent_jobs_idempotency
                ON local_agent_jobs(idempotency_key)
                WHERE idempotency_key IS NOT NULL
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_local_agent_jobs_concurrency
                ON local_agent_jobs(concurrency_key, status)
            """)
            self._migrate_identity_permissions(db)

    @staticmethod
    def _migrate_identity_permissions(db: sqlite3.Connection) -> None:
        """Idempotently seed identity grants with the intersection of active legacy grants."""
        rows = db.execute("""
            WITH memberships AS (
                SELECT identity_key,agent_id,created_at FROM local_agent_user_bindings
                    WHERE revoked_at IS NULL
                UNION
                SELECT identity_key,agent_id,created_at FROM local_agent_identity_agents
                    WHERE revoked_at IS NULL
            )
            SELECT b.identity_key,b.agent_id,c.tasks_json,b.created_at
            FROM memberships b JOIN local_agent_credentials c ON c.agent_id=b.agent_id
            WHERE c.revoked_at IS NULL ORDER BY b.identity_key,b.agent_id
        """).fetchall()
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            groups.setdefault(row["identity_key"], []).append(row)
            db.execute("""
                INSERT OR IGNORE INTO local_agent_identity_agents
                    (identity_key,agent_id,created_at) VALUES (?,?,?)
            """, (row["identity_key"], row["agent_id"], row["created_at"]))
        for identity, agents in groups.items():
            observed = [set(json.loads(row["tasks_json"])) for row in agents]
            common = set.intersection(*observed)
            timestamp = utc_text(utc_now())
            db.execute("""
                INSERT OR IGNORE INTO local_agent_identity_permissions
                    (identity_key,tasks_json,updated_at) VALUES (?,?,?)
            """, (identity, json.dumps(sorted(common)), timestamp))
            if any(tasks != common for tasks in observed):
                db.execute("""
                    INSERT OR IGNORE INTO local_agent_permission_migration_conflicts
                        (identity_key,observed_json,intersection_json,occurred_at)
                    VALUES (?,?,?,?)
                """, (identity, json.dumps([sorted(tasks) for tasks in observed]),
                      json.dumps(sorted(common)), timestamp))

    @staticmethod
    def _nonce_hash(key_id: str, nonce: str) -> str:
        return hashlib.sha256(f"{key_id}\0{nonce}".encode("utf-8")).hexdigest()

    @staticmethod
    def _bootstrap_rate_exceeded(
        db: sqlite3.Connection,
        *,
        key_id: str,
        remote_address: str,
        now: datetime,
        per_minute: int,
        per_hour: int,
    ) -> bool:
        minute = utc_text(now - timedelta(minutes=1))
        hour = utc_text(now - timedelta(hours=1))
        query = """
            SELECT COUNT(*) FROM local_agent_bootstrap_audit
            WHERE occurred_at >= ? AND (key_id=? OR remote_address=?)
        """
        minute_count = int(db.execute(
            query, (minute, key_id, remote_address)
        ).fetchone()[0])
        hour_count = int(db.execute(
            query, (hour, key_id, remote_address)
        ).fetchone()[0])
        return minute_count >= per_minute or hour_count >= per_hour

    def audit_bootstrap_rejection(
        self,
        *,
        key_id: str,
        nonce: str,
        remote_address: str,
        outcome: str,
        per_minute: int,
        per_hour: int,
        now: datetime | None = None,
    ) -> str:
        current = now or utc_now()
        timestamp = utc_text(current)
        nonce_hash = self._nonce_hash(key_id, nonce)
        with self._transaction(immediate=True) as db:
            limited = self._bootstrap_rate_exceeded(
                db,
                key_id=key_id,
                remote_address=remote_address,
                now=current,
                per_minute=per_minute,
                per_hour=per_hour,
            )
            recorded_outcome = "RATE_LIMITED" if limited else outcome
            inserted = db.execute("""
                INSERT OR IGNORE INTO local_agent_bootstrap_audit (
                    occurred_at, key_id, nonce_hash, remote_address,
                    authenticated, action, outcome
                ) VALUES (?, ?, ?, ?, 0, 'AUTH', ?)
            """, (
                timestamp, key_id, nonce_hash, remote_address, recorded_outcome,
            ))
            if inserted.rowcount != 1:
                return "REPLAY"
            return recorded_outcome

    def bootstrap_enqueue_ping(
        self,
        *,
        key_id: str,
        nonce: str,
        remote_address: str,
        message: str,
        per_minute: int,
        per_hour: int,
        now: datetime | None = None,
    ) -> str:
        current = now or utc_now()
        timestamp = utc_text(current)
        nonce_hash = self._nonce_hash(key_id, nonce)
        payload_json = checked_json_object(
            {"message": message},
            maximum_bytes=self.max_payload_bytes,
            label="Payload",
        )
        job_id = str(uuid.uuid4())
        rate_limited = False
        with self._transaction(immediate=True) as db:
            if self._bootstrap_rate_exceeded(
                db,
                key_id=key_id,
                remote_address=remote_address,
                now=current,
                per_minute=per_minute,
                per_hour=per_hour,
            ):
                db.execute("""
                    INSERT OR IGNORE INTO local_agent_bootstrap_audit (
                        occurred_at, key_id, nonce_hash, remote_address,
                        authenticated, action, outcome
                    ) VALUES (?, ?, ?, ?, 1, 'ENQUEUE_PING', 'RATE_LIMITED')
                """, (timestamp, key_id, nonce_hash, remote_address))
                rate_limited = True
            if not rate_limited:
                try:
                    db.execute("""
                        INSERT INTO local_agent_bootstrap_audit (
                            occurred_at, key_id, nonce_hash, remote_address,
                            authenticated, action, outcome, job_id
                        ) VALUES (?, ?, ?, ?, 1, 'ENQUEUE_PING', 'ENQUEUED', ?)
                    """, (timestamp, key_id, nonce_hash, remote_address, job_id))
                except sqlite3.IntegrityError as exc:
                    raise BootstrapReplayError("Requisição de bootstrap repetida.") from exc
                db.execute("""
                    INSERT INTO local_agent_jobs (
                        id, task, payload_json, status, priority, max_attempts,
                        created_at, updated_at
                    ) VALUES (?, 'system.ping', ?, 'QUEUED', 100, 2, ?, ?)
                """, (job_id, payload_json, timestamp, timestamp))
        if rate_limited:
            raise BootstrapRateLimitError("Limite do bootstrap excedido.")
        return job_id

    def bootstrap_authorize_status(
        self,
        *,
        key_id: str,
        nonce: str,
        remote_address: str,
        job_id: str,
        per_minute: int,
        per_hour: int,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        current = now or utc_now()
        timestamp = utc_text(current)
        nonce_hash = self._nonce_hash(key_id, nonce)
        rate_limited = False
        with self._transaction(immediate=True) as db:
            if self._bootstrap_rate_exceeded(
                db,
                key_id=key_id,
                remote_address=remote_address,
                now=current,
                per_minute=per_minute,
                per_hour=per_hour,
            ):
                db.execute("""
                    INSERT OR IGNORE INTO local_agent_bootstrap_audit (
                        occurred_at, key_id, nonce_hash, remote_address,
                        authenticated, action, outcome, job_id
                    ) VALUES (?, ?, ?, ?, 1, 'READ_PING', 'RATE_LIMITED', ?)
                """, (timestamp, key_id, nonce_hash, remote_address, job_id))
                rate_limited = True
            if not rate_limited:
                try:
                    db.execute("""
                        INSERT INTO local_agent_bootstrap_audit (
                            occurred_at, key_id, nonce_hash, remote_address,
                            authenticated, action, outcome, job_id
                        ) VALUES (?, ?, ?, ?, 1, 'READ_PING', 'AUTHORIZED', ?)
                    """, (timestamp, key_id, nonce_hash, remote_address, job_id))
                except sqlite3.IntegrityError as exc:
                    raise BootstrapReplayError("Requisição de bootstrap repetida.") from exc
                allowed = db.execute("""
                    SELECT 1 FROM local_agent_bootstrap_audit
                    WHERE action='ENQUEUE_PING' AND outcome='ENQUEUED' AND job_id=?
                """, (job_id,)).fetchone()
                if allowed is None:
                    db.execute("""
                        UPDATE local_agent_bootstrap_audit SET outcome='NOT_FOUND'
                        WHERE key_id=? AND nonce_hash=?
                    """, (key_id, nonce_hash))
                    return None
        if rate_limited:
            raise BootstrapRateLimitError("Limite do bootstrap excedido.")
        job = self.get_job(job_id, log_limit=100)
        if job is None or job.get("task") != "system.ping":
            return None
        return {
            "id": job["id"],
            "task": job["task"],
            "status": job["status"],
            "progress_current": job["progress_current"],
            "progress_total": job["progress_total"],
            "result": job["result"],
            "error_message": job["error_message"],
            "created_at": job["created_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "logs": job["logs"],
        }

    def list_bootstrap_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT occurred_at, key_id, remote_address, authenticated,
                       action, outcome, job_id
                FROM local_agent_bootstrap_audit
                ORDER BY id DESC LIMIT ?
            """, (max(1, min(limit, 500)),)).fetchall()
        return [dict(row) for row in rows]

    def enqueue(
        self,
        *,
        task: str,
        payload: dict[str, Any],
        priority: int = 100,
        max_attempts: int = 3,
        idempotency_key: str | None = None,
        concurrency_key: str | None = None,
        coalesce_active: bool = False,
        target_agent_id: str | None = None,
        paired_ceiling: frozenset[str] | None = None,
        now: datetime | None = None,
    ) -> str:
        task = checked_task(task)
        payload_json = checked_json_object(
            payload, maximum_bytes=self.max_payload_bytes, label="Payload"
        )
        if not 0 <= priority <= 1000:
            raise ValueError("Prioridade fora do intervalo permitido.")
        if not 1 <= max_attempts <= 10:
            raise ValueError("Número máximo de tentativas inválido.")
        if task == GCE_QUERY_TASK and (not target_agent_id or max_attempts != 1):
            raise ValueError("Consulta GCE exige agente de destino e tentativa única.")
        if task in MANUAL_SSW_TASKS and (not target_agent_id or max_attempts != 1):
            raise ValueError("Automação manual exige agente de destino e tentativa única.")
        for label, value in (
            ("Chave de idempotência", idempotency_key),
            ("Chave de concorrência", concurrency_key),
        ):
            if value is not None and (
                not isinstance(value, str)
                or not 1 <= len(value) <= 200
                or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-" for character in value)
            ):
                raise ValueError(f"{label} inválida.")
        if target_agent_id is not None and (
            not isinstance(target_agent_id, str)
            or not 3 <= len(target_agent_id) <= 64
            or not target_agent_id[0].islower()
            or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for character in target_agent_id)
        ):
            raise ValueError("Agente de destino inválido.")
        job_id = str(uuid.uuid4())
        timestamp = utc_text(now or utc_now())
        with self._transaction(immediate=True) as db:
            if paired_ceiling is not None:
                row = self._active_binding(db, target_agent_id)
                if row is None or task not in self._effective_tasks(row, paired_ceiling):
                    raise RuntimeError("O agente não tem permissão para esta tarefa.")
            self._recover_expired(db, timestamp)
            resume_source = payload.get("resume_source_id") if task == "ssw.manual.incidentes_op930" else None
            if resume_source and db.execute("""
                SELECT 1 FROM local_agent_jobs
                WHERE task=? AND status IN ('QUEUED','LEASED')
                  AND json_extract(payload_json, '$.resume_source_id')=? LIMIT 1
            """, (task, resume_source)).fetchone():
                raise RuntimeError("Já existe uma retomada pendente ou ativa desta execução OP930.")
            # Only the reads from this OP380 import can wait together. Claim still checks
            # the same session key before leasing any member of the batch.
            op380_prefix = idempotency_key.rsplit(":", 1)[0] + ":" if task == OP380_WRITE and idempotency_key else (
                idempotency_key.rsplit(":", 2)[0] + ":" if task == OP380_TASK and idempotency_key else "")
            if task in MANUAL_SSW_TASKS and concurrency_key and db.execute("""
                SELECT 1 FROM local_agent_jobs WHERE concurrency_key=? AND status IN ('QUEUED','LEASED')
                  AND NOT (? AND task=? AND target_agent_id=?
                           AND COALESCE(substr(idempotency_key, 1, length(?)), '')=?)
                LIMIT 1
            """, (concurrency_key, bool(op380_prefix), task, target_agent_id, op380_prefix, op380_prefix)).fetchone():
                raise RuntimeError("Já existe uma operação pendente ou em andamento nesta sessão SSW.")
            if idempotency_key:
                existing = db.execute(
                    "SELECT id FROM local_agent_jobs WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    return str(existing["id"])
            if task == GCE_PIPELINE_TASK:
                active_gce = db.execute("""
                    SELECT id
                    FROM local_agent_jobs
                    WHERE task = ?
                      AND status IN ('QUEUED', 'LEASED')
                    LIMIT 1
                """, (task,)).fetchone()

                if active_gce is not None:
                    raise RuntimeError(
                        "O Documentos GCE já possui uma execução "
                        "pendente ou em andamento."
                    )

            if concurrency_key and coalesce_active:
                active = db.execute("""
                    SELECT id FROM local_agent_jobs
                    WHERE concurrency_key=? AND status IN ('QUEUED','LEASED')
                    ORDER BY created_at LIMIT 1
                """, (concurrency_key,)).fetchone()
                if active is not None:
                    return str(active["id"])
            inserted = db.execute("""
                INSERT OR IGNORE INTO local_agent_jobs (
                    id, task, payload_json, status, priority, max_attempts,
                    idempotency_key, concurrency_key, target_agent_id, created_at, updated_at
                ) VALUES (?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?)
            """, (
                job_id, task, payload_json, priority, max_attempts,
                idempotency_key, concurrency_key, target_agent_id, timestamp, timestamp,
            ))
            if inserted.rowcount != 1:
                existing = db.execute(
                    "SELECT id FROM local_agent_jobs WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing is None:
                    raise RuntimeError("Falha ao resolver idempotência da tarefa.")
                return str(existing["id"])
        return job_id

    def _recover_expired(self, db: sqlite3.Connection, now_text: str) -> None:
        # Agentes com a OP930 durável (0.2.20 em diante) reconciliam o próprio lease;
        # a comparação é numérica para valer também nas versões futuras.
        durable = json.dumps([
            row["agent_id"] for row in db.execute(
                "SELECT agent_id, agent_version FROM local_agent_agents WHERE agent_version IS NOT NULL")
            if agent_version_at_least(row["agent_version"], OP930_DURABLE_MIN_VERSION)
        ])
        db.execute("DELETE FROM local_agent_gce_reports WHERE expires_at < ?", (now_text,))
        queue_cutoff = utc_text(datetime.fromisoformat(now_text) - timedelta(minutes=65))
        db.execute("""
            UPDATE local_agent_jobs
            SET status='CANCELLED', cancellation_requested=1, finished_at=?, updated_at=?,
                error_message='Consulta GCE expirou na fila.'
            WHERE task=? AND status='QUEUED' AND created_at < ?
        """, (now_text, now_text, GCE_QUERY_TASK, queue_cutoff))
        manual_cutoff = utc_text(datetime.fromisoformat(now_text) - timedelta(seconds=MANUAL_SSW_QUEUE_SECONDS))
        op380_cutoff = utc_text(datetime.fromisoformat(now_text) - timedelta(seconds=OP380_QUEUE_SECONDS))
        op380_write_cutoff = utc_text(datetime.fromisoformat(now_text) - timedelta(seconds=OP380_WRITE_QUEUE_SECONDS))
        db.execute("""
            UPDATE local_agent_jobs
            SET status='CANCELLED', payload_json='{}', cancellation_requested=1, finished_at=?, updated_at=?,
                error_message='Automação manual expirou na fila.'
            WHERE task GLOB 'ssw.manual.*' AND status='QUEUED'
              AND created_at < CASE WHEN task=? THEN ? WHEN task=? THEN ? ELSE ? END
        """, (now_text, now_text, OP380_TASK, op380_cutoff, OP380_WRITE, op380_write_cutoff, manual_cutoff))
        db.execute("""
            UPDATE local_agent_agents SET current_job_id=NULL
            WHERE current_job_id IN (
                SELECT id FROM local_agent_jobs
                WHERE status='LEASED' AND lease_expires_at < ?
                  AND (task != 'ssw.manual.incidentes_op930'
                       OR agent_id IS NULL OR agent_id NOT IN (SELECT value FROM json_each(?)))
            )
        """, (now_text, durable))
        db.execute("""
            UPDATE local_agent_jobs
            SET status = CASE
                    WHEN cancellation_requested = 1 THEN 'CANCELLED'
                    WHEN attempts >= max_attempts THEN 'FAILED'
                    ELSE 'QUEUED'
                END,
                error_message = CASE
                    WHEN cancellation_requested = 1 THEN NULL
                    WHEN attempts >= max_attempts THEN 'Lease expirado; tentativas esgotadas.'
                    ELSE 'Lease anterior expirou; tarefa recolocada na fila.'
                END,
                finished_at = CASE
                    WHEN cancellation_requested = 1 OR attempts >= max_attempts THEN ?
                    ELSE NULL
                END,
                agent_id = NULL, lease_token = NULL, lease_expires_at = NULL,
                updated_at = ?
            WHERE status = 'LEASED' AND lease_expires_at < ?
              AND (task != 'ssw.manual.incidentes_op930'
                   OR agent_id IS NULL OR agent_id NOT IN (SELECT value FROM json_each(?)))
        """, (now_text, now_text, now_text, durable))

        # OP930 mantém o vínculo exclusivo enquanto a comunicação é incerta.
        # Só o mesmo agente pode reconciliar o lease; o teto operacional encerra
        # definitivamente jobs abandonados sem colocá-los na fila de outro agente.
        ceiling = self._op930_ceiling()
        cutoff = utc_text(datetime.fromisoformat(now_text) - timedelta(seconds=ceiling))
        db.execute("""
            UPDATE local_agent_agents SET current_job_id=NULL
            WHERE current_job_id IN (
                SELECT id FROM local_agent_jobs
                WHERE task='ssw.manual.incidentes_op930' AND status='LEASED'
                  AND started_at < ?
            )
        """, (cutoff,))
        db.execute("""
            UPDATE local_agent_jobs
            SET status=CASE WHEN cancellation_requested=1 THEN 'CANCELLED' ELSE 'FAILED' END,
                finished_at=?, updated_at=?, lease_token=NULL, lease_expires_at=NULL,
                error_message='Prazo operacional OP930 encerrado.'
            WHERE task='ssw.manual.incidentes_op930' AND status='LEASED'
              AND started_at < ?
        """, (now_text, now_text, cutoff))

    @staticmethod
    def _op930_ceiling() -> int:
        try:
            configured = int(os.getenv("NEXUS_OP930_MAX_SECONDS", "43200"))
        except ValueError:
            configured = 43200
        return max(3600, min(configured, 86400))

    def reconcile_op930(self, *, job_id: str, agent_id: str, lease_token: str,
                        session_binding: str, lease_seconds: int,
                        now: datetime | None = None) -> dict[str, Any]:
        """Renova um lease OP930 incerto com fencing do token anterior."""
        current = now or utc_now()
        timestamp = utc_text(current)
        with self._transaction(immediate=True) as db:
            row = db.execute("""
                SELECT task, status, agent_id, target_agent_id, lease_token,
                       lease_expires_at, cancellation_requested, started_at,
                       payload_json, concurrency_key
                FROM local_agent_jobs WHERE id=?
            """, (job_id,)).fetchone()
            if (row is None or row["task"] != "ssw.manual.incidentes_op930"
                    or row["status"] != "LEASED" or row["agent_id"] != agent_id
                    or row["target_agent_id"] != agent_id
                    or row["cancellation_requested"]
                    or not row["lease_token"]
                    or not secrets.compare_digest(row["lease_token"], lease_token)
                    or not row["started_at"]
                    or current - datetime.fromisoformat(row["started_at"])
                    >= timedelta(seconds=self._op930_ceiling())):
                raise LookupError("OP930 sem autorização vigente para reconciliação.")
            payload = decoded_object(row["payload_json"])
            if not session_binding or not secrets.compare_digest(
                str(payload.get("session_binding") or ""), session_binding
            ):
                raise LookupError("Sessão SSW divergente na reconciliação OP930.")
            if row["concurrency_key"] and db.execute("""
                SELECT 1 FROM local_agent_jobs WHERE id!=? AND status='LEASED'
                  AND concurrency_key=? LIMIT 1
            """, (job_id, row["concurrency_key"])).fetchone():
                raise LookupError("Outra execução ocupa o mesmo escopo.")
            # Rotacionar também um lease ainda válido permite que um processo
            # reiniciado invalide qualquer worker anterior do mesmo agente.
            rotated = row["lease_expires_at"] < timestamp
            next_token = secrets.token_urlsafe(32)
            expires = utc_text(current + timedelta(seconds=lease_seconds))
            updated = db.execute("""
                UPDATE local_agent_jobs SET lease_token=?, lease_expires_at=?, updated_at=?
                WHERE id=? AND status='LEASED' AND agent_id=? AND lease_token=?
                  AND cancellation_requested=0
            """, (next_token, expires, timestamp, job_id, agent_id, lease_token))
            if updated.rowcount != 1:
                raise LookupError("Lease OP930 substituído.")
            db.execute("UPDATE local_agent_agents SET current_job_id=?, last_seen_at=? WHERE agent_id=?",
                       (job_id, timestamp, agent_id))
            return {"lease_token": next_token, "lease_expires_at": expires,
                    "rotated": rotated, "cancellation_requested": False}

    def expire_op930_if_due(self, job_id: str, *, now: datetime | None = None) -> bool:
        current = now or utc_now()
        timestamp = utc_text(current)
        cutoff = utc_text(current - timedelta(seconds=self._op930_ceiling()))
        with self._transaction(immediate=True) as db:
            row = db.execute("""
                SELECT agent_id, cancellation_requested FROM local_agent_jobs
                WHERE id=? AND task='ssw.manual.incidentes_op930' AND status='LEASED'
                  AND started_at < ?
            """, (job_id, cutoff)).fetchone()
            if row is None:
                return False
            db.execute("""UPDATE local_agent_jobs SET
                          status=CASE WHEN cancellation_requested=1 THEN 'CANCELLED' ELSE 'FAILED' END,
                          finished_at=?, updated_at=?, lease_token=NULL, lease_expires_at=NULL,
                          error_message='Prazo operacional OP930 encerrado.' WHERE id=?""",
                       (timestamp, timestamp, job_id))
            db.execute("UPDATE local_agent_agents SET current_job_id=NULL WHERE agent_id=? AND current_job_id=?",
                       (row["agent_id"], job_id))
            return True

    def claim(self, **options) -> dict[str, Any] | None:
        return self.poll(**options)["job"]

    def poll(
        self,
        *,
        agent_id: str,
        capabilities: set[str] | frozenset[str],
        lease_seconds: int,
        claim_gce_pipeline: bool = True,
        sessions: list[dict[str, str]] | None = None,
        paired_ceiling: frozenset[str] | None = None,
        agent_version: str | None = None,
        revision_ack: str | None = None,
        idle_refresh_seconds: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        checked_capabilities = sorted({checked_task(task) for task in capabilities})
        if not checked_capabilities:
            raise ValueError("Executor sem capacidades registradas.")
        current = now or utc_now()
        now_text = utc_text(current)
        capabilities_json = json.dumps(checked_capabilities, separators=(",", ":"))
        session_rows = []
        for session in sessions or []:
            binding = str(session.get("session_binding") or "")
            state = str(session.get("state") or "")
            operation = str(session.get("operation") or "")[:120]
            observed_unit = str(session.get("observed_unit") or "")[:16]
            if (
                not 32 <= len(binding) <= 128
                or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for character in binding)
                or state not in {"authenticated", "busy", "reauthentication_required"}
            ):
                raise ValueError("Estado de sessão do agente inválido.")
            digest = hashlib.sha256(binding.encode("utf-8")).hexdigest()
            session_rows.append((digest, state, operation, observed_unit))

        def plan(db):
            eligible = checked_capabilities
            response: dict[str, Any] = {"job": None}
            ack = None
            if paired_ceiling is not None:
                binding = self._active_binding(db, agent_id)
                if binding is None:
                    raise LookupError("Agente sem vínculo ativo.")
                permissions = self._effective_tasks(binding, paired_ceiling)
                eligible = sorted(set(checked_capabilities) & permissions)
                if agent_version is not None:
                    revision = permission_revision(permissions)
                    response["permissions"] = {"tasks": sorted(permissions), "revision": revision}
                    if revision_ack == revision:
                        ack = revision
                    else:
                        eligible = []
            return eligible, response, ack

        if idle_refresh_seconds > 0:
            # WAL read snapshot: no writer slot, synchronous PRAGMA or write transaction.
            # Any changed announcement, queued work or maintenance falls through to
            # the original fenced transaction, which checks permissions again.
            uri = self.database_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=_LOCK_SLICE_MS / 1000)) as reader:
                reader.row_factory = sqlite3.Row
                reader.execute("BEGIN")
                _, response, ack = plan(reader)
                fresh = reader.execute("""
                    SELECT 1 FROM local_agent_agents
                    WHERE agent_id=? AND last_seen_at>? AND last_seen_at<=?
                      AND capabilities_json=? AND agent_version IS ? AND permission_ack IS ?
                """, (agent_id, utc_text(current-timedelta(seconds=idle_refresh_seconds)),
                      now_text, capabilities_json, agent_version, ack)).fetchone()
                if fresh and sorted(session_rows) == sorted(map(tuple, reader.execute("""
                    SELECT session_digest, state, operation, observed_unit
                    FROM local_agent_sessions WHERE agent_id=?
                """, (agent_id,)))):
                    work = reader.execute("""
                        SELECT 1 FROM local_agent_jobs WHERE status='QUEUED'
                        UNION ALL
                        SELECT 1 FROM local_agent_jobs WHERE status='LEASED' AND lease_expires_at<?
                        UNION ALL
                        SELECT 1 FROM local_agent_gce_reports WHERE expires_at<?
                        LIMIT 1
                    """, (now_text, now_text)).fetchone()
                    if work is None:
                        return response

        lease_token = secrets.token_urlsafe(32)
        with self._transaction(immediate=True) as db:
            current = now or utc_now()
            now_text = utc_text(current)
            expires_text = utc_text(current + timedelta(seconds=lease_seconds))
            eligible, response, ack = plan(db)
            self._recover_expired(db, now_text)
            db.execute("""
                INSERT INTO local_agent_agents (
                    agent_id, capabilities_json, first_seen_at, last_seen_at, agent_version, permission_ack
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    capabilities_json=excluded.capabilities_json,
                    last_seen_at=excluded.last_seen_at,
                    agent_version=excluded.agent_version, permission_ack=excluded.permission_ack
            """, (agent_id, capabilities_json, now_text, now_text, agent_version, ack))
            db.execute("DELETE FROM local_agent_sessions WHERE agent_id=?", (agent_id,))
            for digest, state, operation, observed_unit in session_rows:
                # O mesmo vínculo web pode ter sido usado antes no outro perfil deste computador:
                # vale o agente que informa a sessão agora.
                db.execute("""
                    INSERT OR REPLACE INTO local_agent_sessions (
                        session_digest, agent_id, state, operation, observed_unit, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (digest, agent_id, state, operation, observed_unit, now_text))
            if not eligible:
                return response
            placeholders = ",".join("?" for _ in eligible)
            row = db.execute(f"""
                SELECT id, task, payload_json, attempts, max_attempts
                FROM local_agent_jobs
                WHERE status = 'QUEUED'
                  AND cancellation_requested = 0
                  AND attempts < max_attempts
                  AND (target_agent_id IS NULL OR target_agent_id = ?)
                  AND task IN ({placeholders})
                  AND (? OR task != ?)
                  AND (
                    concurrency_key IS NULL OR NOT EXISTS (
                        SELECT 1 FROM local_agent_jobs active
                        WHERE active.status='LEASED'
                          AND active.concurrency_key=local_agent_jobs.concurrency_key
                    )
                  )
                ORDER BY priority ASC, created_at ASC
                LIMIT 1
            """, [agent_id, *eligible, claim_gce_pipeline, GCE_PIPELINE_TASK]).fetchone()
            if row is None:
                return response
            updated = db.execute("""
                UPDATE local_agent_jobs
                SET status='LEASED', agent_id=?, lease_token=?, lease_expires_at=?,
                    attempts=attempts+1, started_at=COALESCE(started_at, ?), updated_at=?
                WHERE id=? AND status='QUEUED'
            """, (agent_id, lease_token, expires_text, now_text, now_text, row["id"]))
            if updated.rowcount != 1:
                return response
            db.execute(
                "UPDATE local_agent_agents SET current_job_id=? WHERE agent_id=?",
                (row["id"], agent_id),
            )
            response["job"] = {
                "id": row["id"],
                "task": row["task"],
                "payload": decoded_object(row["payload_json"]),
                "lease_token": lease_token,
                "lease_expires_at": expires_text,
                "attempt": int(row["attempts"]) + 1,
                "max_attempts": int(row["max_attempts"]),
            }
            return response

    def heartbeat(
        self,
        *,
        job_id: str,
        agent_id: str,
        lease_token: str,
        lease_seconds: int,
        progress_current: int = 0,
        progress_total: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if progress_current < 0 or progress_total < 0 or (
            progress_total and progress_current > progress_total
        ):
            raise ValueError("Progresso inválido.")
        with self._transaction(immediate=True) as db:
            current = now or utc_now()
            now_text = utc_text(current)
            expires_text = utc_text(current + timedelta(seconds=lease_seconds))
            updated = db.execute("""
                UPDATE local_agent_jobs
                SET lease_expires_at=?, progress_current=?, progress_total=?, updated_at=?
                WHERE id=? AND status='LEASED' AND agent_id=? AND lease_token=?
                  AND lease_expires_at >= ?
            """, (
                expires_text, progress_current, progress_total, now_text,
                job_id, agent_id, lease_token, now_text,
            ))
            if updated.rowcount != 1:
                raise LookupError("Lease inexistente ou expirado.")
            row = db.execute(
                "SELECT task, started_at, cancellation_requested FROM local_agent_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row["task"] == "ssw.manual.incidentes_op930" and row["started_at"]:
                try:
                    configured_ceiling = int(os.getenv("NEXUS_OP930_MAX_SECONDS", "43200"))
                except ValueError:
                    configured_ceiling = 43200
                ceiling = max(3600, min(configured_ceiling, 86400))
                if current - datetime.fromisoformat(row["started_at"]) >= timedelta(seconds=ceiling):
                    db.execute("UPDATE local_agent_jobs SET cancellation_requested=1 WHERE id=?", (job_id,))
                    row = {"cancellation_requested": 1}
            db.execute(
                "UPDATE local_agent_agents SET last_seen_at=? WHERE agent_id=?",
                (now_text, agent_id),
            )
            return {
                "lease_expires_at": expires_text,
                "cancellation_requested": bool(row["cancellation_requested"]),
            }

    def append_logs(
        self,
        *,
        job_id: str,
        agent_id: str,
        lease_token: str,
        entries: list[dict[str, str]],
        now: datetime | None = None,
    ) -> int:
        if not 1 <= len(entries) <= 100:
            raise ValueError("Lote de logs inválido.")
        normalized: list[tuple[str, str, str | None, str | None]] = []
        for entry in entries:
            level = str(entry.get("level") or "INFO").upper()
            if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
                raise ValueError("Nível de log inválido.")
            event_at = entry.get("event_at")
            if isinstance(event_at, datetime):
                event_at = utc_text(event_at)
            elif event_at is not None:
                try:
                    event_at = utc_text(datetime.fromisoformat(str(event_at)))
                except ValueError:
                    event_at = None
            event_id = entry.get("event_id")
            if event_id is not None and (not isinstance(event_id, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", event_id)):
                raise ValueError("Identificador de evento inválido.")
            normalized.append((level, checked_log_message(
                entry.get("message"), maximum_bytes=self.max_log_bytes), event_at, event_id))
        with self._transaction(immediate=True) as db:
            timestamp = utc_text(now or utc_now())
            lease = db.execute("""
                SELECT 1 FROM local_agent_jobs
                WHERE id=? AND status='LEASED' AND agent_id=? AND lease_token=?
                  AND lease_expires_at >= ?
            """, (job_id, agent_id, lease_token, timestamp)).fetchone()
            if lease is None:
                raise LookupError("Lease inválido para logs.")
            db.executemany("""
                INSERT OR IGNORE INTO local_agent_logs(job_id, created_at, level, message, event_at, event_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, [(job_id, timestamp, level, message, event_at, event_id)
                  for level, message, event_at, event_id in normalized])
        return len(normalized)

    def complete(
        self,
        *,
        job_id: str,
        agent_id: str,
        lease_token: str,
        succeeded: bool,
        result: dict[str, Any] | None = None,
        error_message: str | None = None,
        now: datetime | None = None,
    ) -> str:
        result_json = checked_json_object(
            result or {}, maximum_bytes=self.max_result_bytes, label="Resultado"
        )
        safe_error = None
        if error_message:
            safe_error = checked_log_message(
                error_message, maximum_bytes=min(self.max_log_bytes, 2048)
            )
        receipt = "completed:" + hashlib.sha256(json.dumps(
            [lease_token, succeeded, result_json, safe_error], separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        with self._transaction(immediate=True) as db:
            timestamp = utc_text(now or utc_now())
            row = db.execute("""
                SELECT task, cancellation_requested FROM local_agent_jobs
                WHERE id=? AND status='LEASED' AND agent_id=? AND lease_token=?
                  AND lease_expires_at >= ?
            """, (job_id, agent_id, lease_token, timestamp)).fetchone()
            if row is None:
                previous = db.execute("""
                    SELECT status FROM local_agent_jobs WHERE id=? AND agent_id=?
                      AND status IN ('SUCCEEDED','FAILED','CANCELLED') AND lease_token=?
                """, (job_id, agent_id, receipt)).fetchone()
                if previous is not None:
                    return previous["status"]
                raise LookupError("Lease inválido para conclusão.")
            status = (
                "CANCELLED" if row["cancellation_requested"]
                else "SUCCEEDED" if succeeded else "FAILED"
            )
            if status == "SUCCEEDED" and row["task"] == GCE_QUERY_TASK:
                reports = db.execute(
                    """SELECT kind, digest, length(content) AS size
                       FROM local_agent_gce_reports WHERE job_id=? AND expires_at>=?""",
                    (job_id, timestamp),
                ).fetchall()
                if len(reports) != len(GCE_REPORTS):
                    status = "FAILED"
                    safe_error = "Transferência OP455/OP930 incompleta."
                    result_json = "{}"
                else:
                    result_json = checked_json_object({
                        "reports": {
                            report["kind"]: {"sha256": report["digest"], "bytes": report["size"]}
                            for report in reports
                        },
                    }, maximum_bytes=self.max_result_bytes, label="Auditoria GCE")
            if status == "SUCCEEDED" and row["task"] in MANUAL_SSW_ARTIFACT_TASKS:
                artifact = db.execute(
                    """SELECT digest, length(content) AS size FROM local_agent_gce_reports
                       WHERE job_id=? AND kind=? AND expires_at>=?""",
                    (job_id, "op455", timestamp),
                ).fetchone()
                if artifact is None:
                    status, safe_error, result_json = "FAILED", "Transferência incompleta.", "{}"
                else:
                    result_json = checked_json_object({
                        **(result or {}),
                        "artifact": {"sha256": artifact["digest"], "bytes": artifact["size"]},
                    }, maximum_bytes=self.max_result_bytes, label="Resultado remoto")
            db.execute("""
                UPDATE local_agent_jobs
                SET status=?, result_json=?, error_message=?, finished_at=?, updated_at=?,
                    lease_token=?, lease_expires_at=NULL,
                    payload_json=CASE WHEN ? THEN json_object('unidade', json_extract(payload_json, '$.unidade'))
                                      WHEN ? THEN '{}' ELSE payload_json END
                WHERE id=?
            """, (status, result_json, safe_error, timestamp, timestamp, receipt,
                  # Consulta OP380 malsucedida guarda só a unidade da sessão, para o diagnóstico.
                  row["task"] == OP380_TASK and status == "FAILED", row["task"] in MANUAL_SSW_TASKS, job_id))
            db.execute(
                "UPDATE local_agent_agents SET current_job_id=NULL, last_seen_at=? WHERE agent_id=?",
                (timestamp, agent_id),
            )
        return status

    def gce_pipeline_running(self) -> bool:
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM local_agent_jobs WHERE task=? AND status='LEASED' LIMIT 1",
                (GCE_PIPELINE_TASK,),
            ).fetchone() is not None

    def agent_has_capability(self, agent_id: str, task: str) -> bool:
        with self._connect() as db:
            row = db.execute(
                "SELECT capabilities_json FROM local_agent_agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
        return row is not None and task in json.loads(row["capabilities_json"])

    @staticmethod
    def _report_lease_task(db, job_id: str, agent_id: str, lease_token: str, current: datetime) -> str | None:
        row = db.execute("""
            SELECT task FROM local_agent_jobs
            WHERE id=? AND agent_id=? AND target_agent_id=? AND lease_token=?
              AND status='LEASED' AND lease_expires_at>=?
              AND cancellation_requested=0
        """, (job_id, agent_id, agent_id, lease_token, utc_text(current))).fetchone()
        return row["task"] if row is not None else None

    def check_manual_artifact_lease(self, *, job_id: str, agent_id: str, lease_token: str) -> None:
        with self._connect() as db:
            if self._report_lease_task(db, job_id, agent_id, lease_token, utc_now()) not in MANUAL_SSW_ARTIFACT_TASKS:
                raise LookupError("Lease inválido para transferência.")

    def store_gce_report(self, *, job_id: str, agent_id: str, lease_token: str,
                         kind: str, digest: str, content: bytes) -> None:
        if kind not in (*GCE_REPORTS, MANUAL_ARTIFACT_KIND) or not 0 < len(content) <= GCE_MAX_REPORT_BYTES:
            raise ValueError("Relatório GCE vazio ou acima do limite permitido.")
        if not secrets.compare_digest(hashlib.sha256(content).hexdigest(), digest):
            raise ValueError("Integridade do relatório GCE inválida.")
        current = utc_now()
        with self._transaction(immediate=True) as db:
            eligible_tasks = MANUAL_SSW_ARTIFACT_TASKS if kind == MANUAL_ARTIFACT_KIND else {GCE_QUERY_TASK}
            if self._report_lease_task(db, job_id, agent_id, lease_token, current) not in eligible_tasks:
                raise LookupError("Lease inválido para transferência GCE.")
            # A tabela existente tem dois slots fixos. O resultado manual usa um
            # deles somente após validar a tarefa e o lease do job.
            if kind == MANUAL_ARTIFACT_KIND:
                kind = "op455"
            existing = db.execute(
                "SELECT digest FROM local_agent_gce_reports WHERE job_id=? AND kind=?",
                (job_id, kind),
            ).fetchone()
            if existing is not None:
                if existing["digest"] != digest:
                    raise ValueError("Relatório GCE já recebido com outro conteúdo.")
                return
            db.execute(
                "INSERT INTO local_agent_gce_reports VALUES (?, ?, ?, ?, ?)",
                (job_id, kind, digest, content, utc_text(current + timedelta(hours=2))),
            )

    def take_gce_reports(self, *, job_id: str, agent_id: str,
                         task: str = GCE_QUERY_TASK) -> dict[str, tuple[str, bytes]]:
        if task != GCE_QUERY_TASK and task not in MANUAL_SSW_ARTIFACT_TASKS:
            raise ValueError("Tarefa sem transferência de arquivos.")
        expected = {"op455"} if task in MANUAL_SSW_ARTIFACT_TASKS else set(GCE_REPORTS)
        with self._transaction(immediate=True) as db:
            rows = db.execute("""
                SELECT r.kind, r.digest, r.content FROM local_agent_gce_reports r
                JOIN local_agent_jobs j ON j.id=r.job_id
                WHERE r.job_id=? AND j.agent_id=? AND j.target_agent_id=?
                  AND j.task=? AND j.status='SUCCEEDED' AND r.expires_at>=?
            """, (job_id, agent_id, agent_id, task, utc_text(utc_now()))).fetchall()
            if {row["kind"] for row in rows} != expected:
                raise LookupError("Relatórios GCE indisponíveis ou já consumidos.")
            if task != "ssw.manual.incidentes_op930":
                db.execute("DELETE FROM local_agent_gce_reports WHERE job_id=?", (job_id,))
        if task in MANUAL_SSW_ARTIFACT_TASKS:
            return {MANUAL_ARTIFACT_KIND: (rows[0]["digest"], rows[0]["content"])}
        return {row["kind"]: (row["digest"], row["content"]) for row in rows}

    def acknowledge_op930_report(self, *, job_id: str, agent_id: str, digest: str) -> None:
        """Remove o BLOB somente depois da cópia durável verificada."""
        with self._transaction(immediate=True) as db:
            db.execute("""
                DELETE FROM local_agent_gce_reports WHERE job_id=? AND kind='op455' AND digest=?
                  AND EXISTS (SELECT 1 FROM local_agent_jobs WHERE id=? AND target_agent_id=?
                              AND task='ssw.manual.incidentes_op930' AND status='SUCCEEDED')
            """, (job_id, digest, job_id, agent_id))

    def request_cancel(self, job_id: str, *, now: datetime | None = None) -> str:
        timestamp = utc_text(now or utc_now())
        with self._transaction(immediate=True) as db:
            row = db.execute(
                "SELECT status, task, lease_expires_at, agent_id FROM local_agent_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise LookupError("Tarefa não encontrada.")
            if row["status"] == "QUEUED":
                db.execute("""
                    UPDATE local_agent_jobs
                    SET status='CANCELLED', cancellation_requested=1,
                        finished_at=?, updated_at=? WHERE id=?
                """, (timestamp, timestamp, job_id))
                return "CANCELLED"
            if row["status"] == "LEASED":
                if row["task"] == "ssw.manual.incidentes_op930":
                    db.execute("""UPDATE local_agent_jobs SET status='CANCELLED',
                                  cancellation_requested=1, finished_at=?, updated_at=?,
                                  lease_token=NULL, lease_expires_at=NULL WHERE id=?""",
                               (timestamp, timestamp, job_id))
                    db.execute("UPDATE local_agent_agents SET current_job_id=NULL WHERE agent_id=? AND current_job_id=?",
                               (row["agent_id"], job_id))
                    return "CANCELLED"
                db.execute("""
                    UPDATE local_agent_jobs
                    SET cancellation_requested=1, updated_at=? WHERE id=?
                """, (timestamp, job_id))
                return "CANCELLATION_REQUESTED"
            return str(row["status"])

    def get_job(self, job_id: str, *, log_limit: int = 200, include_log_ids: bool = False) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM local_agent_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            logs = db.execute("""
                SELECT id, created_at, event_at, level, message FROM local_agent_logs
                WHERE job_id=? ORDER BY id DESC LIMIT ?
            """, (job_id, max(1, min(log_limit, 1000)))).fetchall()
        result = dict(row)
        result["payload"] = decoded_object(result.pop("payload_json"))
        result["result"] = decoded_object(result.pop("result_json")) if result["result_json"] else None
        result["logs"] = [dict(item) for item in reversed(logs)]
        if not include_log_ids:
            for entry in result["logs"]:
                entry.pop("id")
        result.pop("lease_token", None)
        return result

    def list_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT id, task, status, priority, attempts, max_attempts, agent_id,
                       cancellation_requested, progress_current, progress_total,
                       created_at, started_at, finished_at, updated_at, error_message
                FROM local_agent_jobs ORDER BY created_at DESC LIMIT ?
            """, (max(1, min(limit, 200)),)).fetchall()
        return [dict(row) for row in rows]

    def list_agents(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT agent_id, capabilities_json, first_seen_at, last_seen_at, current_job_id
                FROM local_agent_agents ORDER BY agent_id
            """).fetchall()
        return [{
            **dict(row),
            "capabilities": json.loads(row["capabilities_json"]),
        } for row in rows]

    @staticmethod
    def _identity_key(value: str) -> str:
        parts = str(value or "").strip().casefold().split("/", 1)
        if (
            len(parts) != 2
            or not re.fullmatch(r"[a-z0-9_-]{1,32}", parts[0])
            or not re.fullmatch(r"[a-z0-9._-]{1,80}", parts[1])
        ):
            raise ValueError("Identidade de pareamento inválida.")
        return "/".join(parts)

    @classmethod
    def _allowed_identity(cls, value: str) -> str:
        identity = cls._identity_key(value)
        if not domain_allowed(identity.split("/", 1)[0]):
            raise ValueError("Domínio SSW não autorizado neste Nexus.")
        return identity

    def set_nexus_account_disabled(self, *, identity_key: str, disabled: bool,
                                   actor: str = "vps-admin") -> bool:
        identity = self._identity_key(identity_key)
        timestamp = utc_text(utc_now()) if disabled else None
        with self._transaction(immediate=True) as db:
            known = db.execute("""
                SELECT 1 FROM local_agent_identity_permissions WHERE identity_key=?
            """, (identity,)).fetchone()
            if known is None:
                return False
            # Contas legadas podem ter vínculos sem linha em nexus_accounts.
            db.execute("""
                INSERT OR IGNORE INTO local_agent_nexus_accounts
                    (identity_key,password_hash,created_at,disabled_at)
                VALUES (?, '', ?, NULL)
            """, (identity, utc_text(utc_now())))
            result = db.execute("""
                UPDATE local_agent_nexus_accounts SET disabled_at=? WHERE identity_key=?
            """, (timestamp, identity))
            if result.rowcount and disabled:
                db.execute("""
                    UPDATE local_agent_jobs SET status='CANCELLED', cancellation_requested=1,
                        finished_at=?, updated_at=?
                    WHERE status='QUEUED' AND target_agent_id IN (
                        SELECT agent_id FROM local_agent_identity_agents
                        WHERE identity_key=? AND revoked_at IS NULL
                    )
                """, (timestamp, timestamp, identity))
            if result.rowcount:
                db.execute("""
                    INSERT INTO local_agent_access_audit
                        (occurred_at,identity_key,agent_id,actor,action)
                    VALUES (?,?,NULL,?,?)
                """, (utc_text(utc_now()), identity, actor[:120],
                      "disable" if disabled else "enable"))
        return result.rowcount == 1

    def logout_dynamic_agent(self, agent_id: str) -> bool:
        with self._connect() as db:
            active = db.execute("""
                SELECT 1 FROM local_agent_jobs WHERE agent_id=? AND status='LEASED' LIMIT 1
            """, (agent_id,)).fetchone()
        if active:
            raise RuntimeError("Aguarde a conclusão da tarefa antes de sair.")
        return self.revoke_agent(agent_id, actor="local-agent")

    def active_job_count(self, agent_id: str, *, now: datetime | None = None) -> int:
        """Tarefas em execução ou pausadas que este agente ainda pode concluir."""
        current = now or utc_now()
        with self._connect() as db:
            return db.execute("""
                SELECT COUNT(*) FROM local_agent_jobs WHERE agent_id=? AND status='LEASED' AND (
                    lease_expires_at>=? OR (task='ssw.manual.incidentes_op930'
                                            AND cancellation_requested=0 AND started_at>=?))
            """, (agent_id, utc_text(current),
                  utc_text(current - timedelta(seconds=self._op930_ceiling())))).fetchone()[0]

    def issue_recovery_code(self, *, identity_key: str, tasks: frozenset[str], operator: str,
                            reason: str, ttl_seconds: int) -> str:
        """Código de uso único para recadastrar um computador de uma identidade já conhecida.

        Não concede permissões: a identidade volta com a política que já tinha. Um código
        anterior ainda não usado deixa de valer.
        """
        identity = self._allowed_identity(identity_key)
        operator, reason = str(operator).strip()[:80], " ".join(str(reason).split())[:200]
        if not operator or len(reason) < 10:
            raise ValueError("Informe o operador e um motivo com ao menos 10 caracteres.")
        now = utc_text(utc_now())
        with self._connect() as db:
            known = db.execute("""
                SELECT a.disabled_at FROM local_agent_identity_permissions p
                LEFT JOIN local_agent_nexus_accounts a ON a.identity_key=p.identity_key
                WHERE p.identity_key=?
            """, (identity,)).fetchone()
        if known is None:
            raise LookupError("Identidade sem histórico de acesso neste Nexus.")
        if known["disabled_at"]:
            raise PermissionError("Identidade bloqueada no Access Center.")
        with self._transaction(immediate=True) as db:
            db.execute("""
                UPDATE local_agent_pairings SET used_at=?
                WHERE identity_key=? AND used_at IS NULL AND created_by LIKE 'recovery:%'
            """, (now, identity))
        code = self.create_pairing(identity_key=identity, tasks=tasks,
                                   created_by=f"{RECOVERY_PREFIX}{operator}"[:80], ttl_seconds=ttl_seconds)
        with self._transaction(immediate=True) as db:
            db.execute("""
                INSERT INTO local_agent_access_audit(occurred_at,identity_key,agent_id,actor,action)
                VALUES (?,?,NULL,?,?)
            """, (now, identity, operator, f"recovery-issued: {reason}"))
        return code

    def identity_status(self, identity_key: str) -> dict[str, Any]:
        identity = self._identity_key(identity_key)
        with self._connect() as db:
            policy = db.execute("""
                SELECT p.updated_at,a.disabled_at FROM local_agent_identity_permissions p
                LEFT JOIN local_agent_nexus_accounts a ON a.identity_key=p.identity_key
                WHERE p.identity_key=?
            """, (identity,)).fetchone()
            agents = db.execute("""
                SELECT m.agent_id,c.machine_name,c.revoked_at,s.last_seen_at
                FROM local_agent_identity_agents m
                JOIN local_agent_credentials c ON c.agent_id=m.agent_id
                LEFT JOIN local_agent_agents s ON s.agent_id=m.agent_id
                WHERE m.identity_key=? ORDER BY m.created_at
            """, (identity,)).fetchall()
        return {"identity": identity, "known": policy is not None,
                "disabled": bool(policy and policy["disabled_at"]), "agents": [dict(row) for row in agents]}

    def rotate_registration_key(self, *, actor: str) -> str:
        """Retorna o segredo uma única vez; apenas sal e hash ficam no banco."""
        key = secrets.token_urlsafe(48)
        salt = secrets.token_hex(16)
        digest = hashlib.scrypt(key.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
        with self._transaction(immediate=True) as db:
            db.execute("""
                INSERT INTO local_agent_registration_key(id,salt,key_hash,rotated_at,rotated_by)
                VALUES (1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    salt=excluded.salt,key_hash=excluded.key_hash,
                    rotated_at=excluded.rotated_at,rotated_by=excluded.rotated_by
            """, (salt, digest, utc_text(utc_now()), actor[:120]))
            db.execute("""
                INSERT INTO local_agent_access_audit
                    (occurred_at,identity_key,agent_id,actor,action)
                VALUES (?, '*', NULL, ?, 'rotate-registration-key')
            """, (utc_text(utc_now()), actor[:120]))
        return key

    def registration_key_configured(self) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM local_agent_registration_key WHERE id=1").fetchone() is not None

    def register_device(self, *, key: str, machine_name: str, source: str) -> dict[str, str]:
        machine = re.sub(r"[^A-Za-z0-9._-]", "-", str(machine_name).strip())[:64] or "windows"
        source = str(source or "unknown")[:80]
        now = utc_now()
        with self._transaction(immediate=True) as db:
            since_minute = utc_text(now - timedelta(minutes=1))
            since_hour = utc_text(now - timedelta(hours=1))
            if db.execute("SELECT COUNT(*) FROM local_agent_registration_attempts WHERE source=? AND occurred_at>=?",
                          (source, since_minute)).fetchone()[0] >= 5:
                raise BootstrapRateLimitError("Limite de cadastro atingido.")
            if db.execute("SELECT COUNT(*) FROM local_agent_registration_attempts WHERE occurred_at>=?",
                          (since_hour,)).fetchone()[0] >= 100:
                raise BootstrapRateLimitError("Limite de cadastro atingido.")
            row = db.execute("SELECT salt,key_hash FROM local_agent_registration_key WHERE id=1").fetchone()
            supplied = hashlib.scrypt(str(key).encode(), salt=bytes.fromhex(row["salt"]),
                                      n=2**14, r=8, p=1).hex() if row and 32 <= len(str(key)) <= 512 else ""
            valid = bool(row and secrets.compare_digest(supplied, row["key_hash"]))
            db.execute("INSERT INTO local_agent_registration_attempts(source,occurred_at,succeeded) VALUES (?,?,?)",
                       (source, utc_text(now), int(valid)))
            if valid:
                agent = "windows-" + secrets.token_hex(12)
                token = secrets.token_urlsafe(48)
                db.execute("""
                    INSERT INTO local_agent_credentials(agent_id,token_hash,tasks_json,machine_name,created_at)
                    VALUES (?,?,?,?,?)
                """, (agent, hashlib.sha256(token.encode()).hexdigest(), "[]", machine, utc_text(now)))
                db.execute("""
                    INSERT INTO local_agent_provisional_devices(agent_id,source,created_at)
                    VALUES (?,?,?)
                """, (agent, source, utc_text(now)))
                db.execute("""
                    INSERT INTO local_agent_access_audit(occurred_at,identity_key,agent_id,actor,action)
                    VALUES (?, '*', ?, 'registration-key', 'register-provisional')
                """, (utc_text(now), agent))
        if not valid:
            raise PermissionError("Chave de cadastro inválida.")
        return {"agent_id": agent, "token": token}

    def provisional_agent(self, *, agent_id: str, token: str) -> bool:
        supplied = hashlib.sha256(str(token).encode()).hexdigest()
        with self._connect() as db:
            row = db.execute("""
                SELECT c.token_hash FROM local_agent_credentials c
                JOIN local_agent_provisional_devices p ON p.agent_id=c.agent_id
                WHERE c.agent_id=? AND c.revoked_at IS NULL AND p.bound_at IS NULL
            """, (agent_id,)).fetchone()
        return bool(row and secrets.compare_digest(supplied, row["token_hash"]))

    def provisional_agent_id(self, agent_id: str) -> bool:
        with self._connect() as db:
            return db.execute("""
                SELECT 1 FROM local_agent_provisional_devices p
                JOIN local_agent_credentials c ON c.agent_id=p.agent_id
                WHERE p.agent_id=? AND p.bound_at IS NULL AND c.revoked_at IS NULL
            """, (agent_id,)).fetchone() is not None

    def touch_provisional_agent(self, agent_id: str) -> None:
        now = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            if db.execute("""
                SELECT 1 FROM local_agent_provisional_devices p
                JOIN local_agent_credentials c ON c.agent_id=p.agent_id
                WHERE p.agent_id=? AND p.bound_at IS NULL AND c.revoked_at IS NULL
            """, (agent_id,)).fetchone() is None:
                return
            db.execute("""
                INSERT INTO local_agent_agents(agent_id,capabilities_json,first_seen_at,last_seen_at)
                VALUES (?, '[]', ?, ?) ON CONFLICT(agent_id) DO UPDATE SET last_seen_at=excluded.last_seen_at
            """, (agent_id, now, now))

    def bind_provisional_agent(self, *, agent_id: str, token_identity: str,
                               ceiling: frozenset[str]) -> bool:
        identity = self._identity_key(token_identity)
        if not domain_allowed(identity.split("/", 1)[0]):
            raise PermissionError("Identidade SSW fora do domínio autorizado.")
        now = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            provisional = db.execute("""
                SELECT 1 FROM local_agent_provisional_devices p
                JOIN local_agent_credentials c ON c.agent_id=p.agent_id
                WHERE p.agent_id=? AND p.bound_at IS NULL AND c.revoked_at IS NULL
            """, (agent_id,)).fetchone()
            if provisional is None:
                return False
            account = db.execute("SELECT disabled_at FROM local_agent_nexus_accounts WHERE identity_key=?",
                                 (identity,)).fetchone()
            if account and account["disabled_at"]:
                raise PermissionError("Acesso da identidade bloqueado.")
            policy = db.execute("SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key=?",
                                (identity,)).fetchone()
            tasks = (frozenset(json.loads(policy["tasks_json"])) & ceiling) if policy else ceiling
            stored = json.dumps(sorted(tasks))
            db.execute("UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id=?", (stored, agent_id))
            db.execute("""
                INSERT OR IGNORE INTO local_agent_identity_permissions(identity_key,tasks_json,updated_at)
                VALUES (?,?,?)
            """, (identity, stored, now))
            db.execute("""
                INSERT INTO local_agent_identity_agents(identity_key,agent_id,created_at) VALUES (?,?,?)
            """, (identity, agent_id, now))
            db.execute("UPDATE local_agent_provisional_devices SET bound_at=? WHERE agent_id=?", (now, agent_id))
            db.execute("""
                INSERT INTO local_agent_access_audit(occurred_at,identity_key,agent_id,actor,action)
                VALUES (?,?,?,?, 'bind-after-ssw-auth')
            """, (now, identity, agent_id, "ssw-auth"))
        return True

    def request_enrollment(self, *, usuario, machine_name, token, source, dominio=DEFAULT_DOMAIN):
        identity = self._allowed_identity(f"{dominio}/{usuario}")
        machine = re.sub(r"[^A-Za-z0-9._-]", "-", machine_name)[:64] or "windows"
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = utc_now()
        with self._transaction(immediate=True) as db:
            if db.execute("SELECT COUNT(*) FROM local_agent_enrollment WHERE created_at>=?", (utc_text(now-timedelta(minutes=10)),)).fetchone()[0] >= 100:
                raise RuntimeError("Limite temporário de solicitações atingido.")
            if db.execute("SELECT COUNT(*) FROM local_agent_enrollment WHERE source=? AND created_at>=?", (source, utc_text(now-timedelta(minutes=10)))).fetchone()[0] >= 20:
                raise RuntimeError("Limite temporário de solicitações atingido.")
            ref = secrets.token_hex(12)
            db.execute("INSERT INTO local_agent_enrollment (id,identity_key,machine_name,token_hash,created_at,expires_at,state,source) VALUES (?,?,?,?,?,?,?,?)", (ref,identity,machine,digest,utc_text(now),utc_text(now+timedelta(minutes=15)),"PENDING",source))
        return ref

    def decide_enrollment(self, ref, *, approve, actor):
        now = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            row = db.execute("SELECT * FROM local_agent_enrollment WHERE id=? AND state='PENDING' AND expires_at>=?", (ref,now)).fetchone()
            if row is None:
                raise LookupError("Solicitação indisponível.")
            db.execute("UPDATE local_agent_enrollment SET state=?, decided_by=?, decided_at=? WHERE id=?", ("APPROVED" if approve else "REJECTED",actor[:80],now,ref))

    def collect_enrollment(self, ref, *, token, tasks):
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            row = db.execute("SELECT * FROM local_agent_enrollment WHERE id=? AND token_hash=?", (ref,digest)).fetchone()
            if row is None:
                raise LookupError("Solicitação indisponível.")
            if row['state'] == 'ISSUED':
                cred = db.execute("SELECT tasks_json FROM local_agent_credentials WHERE agent_id=? AND revoked_at IS NULL", (row['agent_id'],)).fetchone()
                if cred is None:
                    return {"state":"REVOKED"}
                return {"state":"ISSUED","agent_id":row['agent_id'],"tasks":json.loads(cred['tasks_json']),"identity":row['identity_key']}
            if row['expires_at'] < now:
                return {"state":"EXPIRED"}
            if row['state'] != 'APPROVED':
                return {"state":row['state']}
            checked = sorted({checked_task(t) for t in tasks})
            if not checked:
                raise RuntimeError("Nenhuma tarefa autorizada.")
            agent = 'windows-' + secrets.token_hex(12)
            policy = db.execute("SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key=?",
                                (row['identity_key'],)).fetchone()
            effective = json.loads(policy['tasks_json']) if policy else checked
            db.execute("INSERT INTO local_agent_credentials (agent_id,token_hash,tasks_json,machine_name,created_at) VALUES (?,?,?,?,?)", (agent,digest,json.dumps(effective),row['machine_name'],now))
            db.execute("INSERT OR IGNORE INTO local_agent_user_bindings (identity_key,agent_id,created_at) VALUES (?,?,?)", (row['identity_key'],agent,now))
            db.execute("INSERT OR IGNORE INTO local_agent_identity_permissions (identity_key,tasks_json,updated_at) VALUES (?,?,?)", (row['identity_key'], json.dumps(checked), now))
            db.execute("INSERT INTO local_agent_identity_agents (identity_key,agent_id,created_at) VALUES (?,?,?)", (row['identity_key'],agent,now))
            db.execute("UPDATE local_agent_enrollment SET state='ISSUED',agent_id=? WHERE id=?", (agent,ref))
            return {"state":"ISSUED","agent_id":agent,"tasks":effective,"identity":row['identity_key']}

    def enrollment_overview(self):
        with self._connect() as db:
            requests = db.execute("SELECT id,identity_key,machine_name,created_at,expires_at,state,decided_by,decided_at FROM local_agent_enrollment ORDER BY created_at DESC LIMIT 200").fetchall()
            agents = db.execute("""
                SELECT c.agent_id, c.machine_name, c.revoked_at, c.tasks_json,
                       COALESCE(m.identity_key,b.identity_key) AS identity_key,
                       n.disabled_at,
                       a.last_seen_at, a.capabilities_json, a.agent_version, a.permission_ack
                FROM local_agent_credentials c
                LEFT JOIN local_agent_identity_agents m ON m.agent_id=c.agent_id
                LEFT JOIN local_agent_user_bindings b ON b.agent_id=c.agent_id
                LEFT JOIN local_agent_nexus_accounts n
                    ON n.identity_key=COALESCE(m.identity_key,b.identity_key)
                LEFT JOIN local_agent_agents a ON a.agent_id=c.agent_id
                ORDER BY c.created_at DESC LIMIT 200
            """).fetchall()
            granted = self._financial_write_identities(db)
        effective = []
        for row in agents:
            item = dict(row)
            if item["identity_key"] not in granted:
                item["tasks_json"] = json.dumps(sorted(set(json.loads(item["tasks_json"])) - {OP380_WRITE}))
            effective.append(item)
        return [dict(r) for r in requests], effective

    @staticmethod
    def _financial_write_identities(db: sqlite3.Connection) -> frozenset[str]:
        """Identidades cuja última decisão auditada para a gravação financeira é uma concessão."""
        rows = db.execute("""
            SELECT pa.identity_key FROM local_agent_permission_audit pa
            WHERE pa.task=? AND pa.action='grant' AND pa.id=(
                SELECT MAX(last.id) FROM local_agent_permission_audit last
                WHERE last.identity_key=pa.identity_key AND last.task=pa.task)
        """, (OP380_WRITE,)).fetchall()
        return frozenset(row["identity_key"] for row in rows)

    @staticmethod
    def _active_binding(db: sqlite3.Connection, agent_id: str) -> sqlite3.Row | None:
        domains = [domain.casefold() for domain in allowed_domains()]
        return db.execute(f"""
            SELECT COALESCE(p.tasks_json,c.tasks_json) AS tasks_json,
                   c.token_hash, COALESCE(m.identity_key,b.identity_key) AS identity_key,
                   (SELECT pa.action FROM local_agent_permission_audit pa
                     WHERE pa.identity_key=COALESCE(m.identity_key,b.identity_key) AND pa.task=?
                     ORDER BY pa.id DESC LIMIT 1) AS op380_write_action
            FROM local_agent_credentials c
            LEFT JOIN local_agent_identity_agents m
                ON m.agent_id=c.agent_id AND m.revoked_at IS NULL
            LEFT JOIN local_agent_user_bindings b
                ON b.agent_id=c.agent_id AND b.revoked_at IS NULL
            LEFT JOIN local_agent_identity_permissions p
                ON p.identity_key=COALESCE(m.identity_key,b.identity_key)
            LEFT JOIN local_agent_nexus_accounts a
                ON a.identity_key=COALESCE(m.identity_key,b.identity_key)
            WHERE c.agent_id=? AND c.revoked_at IS NULL
              AND (c.expires_at IS NULL OR c.expires_at>=?)
              AND (m.agent_id IS NOT NULL OR b.agent_id IS NOT NULL)
              AND substr(COALESCE(m.identity_key,b.identity_key), 1,
                         instr(COALESCE(m.identity_key,b.identity_key), '/') - 1)
                  IN ({",".join("?" for _ in domains)})
              AND (a.identity_key IS NULL OR a.disabled_at IS NULL)
        """, (OP380_WRITE, agent_id, utc_text(utc_now()), *domains)).fetchone()

    @staticmethod
    def _effective_tasks(row, ceiling: frozenset[str]) -> frozenset[str]:
        tasks = individual_task_grants(frozenset(json.loads(row["tasks_json"]))) & ceiling
        # A gravação financeira só vale com a última decisão auditada do Access Center igual a
        # "grant". Registro, pareamento ou perfil herdado nunca a concedem implicitamente.
        if "op380_write_action" not in row.keys() or row["op380_write_action"] != "grant":
            tasks -= {OP380_WRITE}
        return tasks

    def permission_state(self, agent_id: str, ceiling: frozenset[str]) -> dict[str, Any] | None:
        with self._connect() as db, db:
            db.execute("BEGIN")
            binding = self._active_binding(db, agent_id)
            if binding is None:
                return None
            agent = db.execute("""
                SELECT capabilities_json, agent_version, permission_ack
                FROM local_agent_agents WHERE agent_id=?
            """, (agent_id,)).fetchone()
            tasks = self._effective_tasks(binding, ceiling)
        return {
            "identity_key": binding["identity_key"],
            "permissions": tasks,
            "capabilities": frozenset(json.loads(agent["capabilities_json"])) if agent else frozenset(),
            "version": agent["agent_version"] if agent else None,
            "synchronized": bool(agent and agent["permission_ack"] == permission_revision(tasks)),
        }

    def sync_operational_profile(self, agent_id: str, ceiling: frozenset[str]) -> None:
        """Completa grants operacionais; a última remoção explícita prevalece."""
        if not ceiling:
            return

        def planned(db):
            binding = self._active_binding(db, agent_id)
            if binding is None:
                return None
            identity = binding["identity_key"]
            current = frozenset(json.loads(binding["tasks_json"]))
            audit = db.execute("""
                SELECT task, action FROM local_agent_permission_audit
                WHERE identity_key=? ORDER BY id DESC
            """, (identity,)).fetchall()
            latest = {}
            for row in audit:
                latest.setdefault(row["task"], row["action"])
            denied = {task for task, action in latest.items() if action == "remove"}
            # Escrita financeira exige concessão explícita no Access Center.
            allowed = ceiling - denied - {OP380_WRITE}
            updated = (current - denied - {OP380_WRITE}) | allowed
            if latest.get(OP380_WRITE) == "grant" and OP380_WRITE in ceiling:
                updated |= {OP380_WRITE}
            return identity, current, updated

        # A maioria das chamadas do agente não altera permissões. Evita tomar
        # o slot de escrita (inclusive em heartbeat/logs) nesses casos.
        uri = self.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=_LOCK_SLICE_MS / 1000)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            plan = planned(reader)
        if plan is None or plan[1] == plan[2]:
            return

        with self._transaction(immediate=True) as db:
            plan = planned(db)  # Reconfere revogação e remoções sob o lock.
            if plan is None or plan[1] == plan[2]:
                return
            identity, _, updated = plan
            now = utc_text(utc_now())
            serialized = json.dumps(sorted(updated))
            db.execute("""
                INSERT INTO local_agent_identity_permissions(identity_key,tasks_json,updated_at)
                VALUES (?,?,?) ON CONFLICT(identity_key) DO UPDATE SET
                    tasks_json=excluded.tasks_json, updated_at=excluded.updated_at
            """, (identity, serialized, now))
            db.execute("""
                UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id IN (
                    SELECT agent_id FROM local_agent_identity_agents WHERE identity_key=? AND revoked_at IS NULL
                    UNION SELECT agent_id FROM local_agent_user_bindings WHERE identity_key=? AND revoked_at IS NULL
                ) AND revoked_at IS NULL
            """, (serialized, identity, identity))
            db.execute("""
                INSERT INTO local_agent_access_audit(occurred_at,identity_key,agent_id,actor,action)
                VALUES (?,?,?,?, 'sync-operational-profile')
            """, (now, identity, agent_id, "profile"))

    def change_permission(self, *, agent_id: str, identity_key: str, actor: str,
                          task: str, grant: bool, ceiling: frozenset[str]) -> bool:
        checked_task(task)
        if grant and task not in ceiling:
            raise ValueError("Tarefa fora das allowlists para agentes individuais.")
        identity_key = self._identity_key(identity_key)
        timestamp = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            binding = self._active_binding(db, agent_id)
            if binding is None or binding["identity_key"] != identity_key:
                raise LookupError("O agente não pertence à identidade indicada.")
            stored = frozenset(json.loads(binding["tasks_json"]))
            present = task in individual_task_grants(stored)
            if task == OP380_WRITE and present:
                present = binding["op380_write_action"] == "grant"
            if present == grant:
                return False
            updated = set(stored)
            if grant:
                updated.add(task)
            else:
                updated.discard(task)
                if task == GCE_QUERY_TASK:
                    updated.discard(GCE_PIPELINE_TASK)
            updated_json = json.dumps(sorted(updated))
            db.execute("""
                INSERT INTO local_agent_identity_permissions (identity_key,tasks_json,updated_at)
                VALUES (?,?,?) ON CONFLICT(identity_key) DO UPDATE SET
                    tasks_json=excluded.tasks_json, updated_at=excluded.updated_at
            """, (identity_key, updated_json, timestamp))
            # Keep legacy 0.2.7 credentials in sync during the transition.
            db.execute("""
                UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id IN (
                    SELECT agent_id FROM local_agent_identity_agents WHERE identity_key=? AND revoked_at IS NULL
                    UNION SELECT agent_id FROM local_agent_user_bindings WHERE identity_key=? AND revoked_at IS NULL
                )
            """, (updated_json, identity_key, identity_key))
            db.execute("""
                INSERT INTO local_agent_permission_audit (occurred_at, agent_id, identity_key, actor, task, action)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (timestamp, agent_id, identity_key, actor[:120], task, "grant" if grant else "remove"))
            if not grant:
                db.execute("""
                    UPDATE local_agent_jobs
                    SET status='CANCELLED', cancellation_requested=1, finished_at=?, updated_at=?,
                        error_message='Permissão removida no Agent Manager.'
                    WHERE status='QUEUED' AND task=? AND target_agent_id IN (
                        SELECT agent_id FROM local_agent_identity_agents WHERE identity_key=? AND revoked_at IS NULL
                        UNION SELECT agent_id FROM local_agent_user_bindings WHERE identity_key=? AND revoked_at IS NULL
                    )
                """, (timestamp, timestamp, task, identity_key, identity_key))
        return True

    def change_identity_permission(self, *, identity_key: str, actor: str,
                                   task: str, grant: bool, ceiling: frozenset[str]) -> bool:
        identity_key = self._allowed_identity(identity_key) if grant else self._identity_key(identity_key)
        checked_task(task)
        if grant and task not in ceiling:
            raise ValueError("Tarefa fora das allowlists para agentes individuais.")
        timestamp = utc_text(utc_now())
        with self._transaction(immediate=True) as db:
            row = db.execute("""
                SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key=?
            """, (identity_key,)).fetchone()
            if row is None:
                raise LookupError("Identidade Nexus desconhecida.")
            tasks = set(json.loads(row["tasks_json"]))
            present = task in tasks
            if task == OP380_WRITE and present:
                # Escopo herdado sem decisão auditada não conta como concedido.
                latest = db.execute("""
                    SELECT action FROM local_agent_permission_audit WHERE identity_key=? AND task=?
                    ORDER BY id DESC LIMIT 1
                """, (identity_key, task)).fetchone()
                present = bool(latest) and latest["action"] == "grant"
            if present == grant:
                return False
            if grant:
                tasks.add(task)
            else:
                tasks.discard(task)
                if task == GCE_QUERY_TASK:
                    tasks.discard(GCE_PIPELINE_TASK)
            updated = json.dumps(sorted(tasks))
            db.execute("""
                UPDATE local_agent_identity_permissions SET tasks_json=?,updated_at=?
                WHERE identity_key=?
            """, (updated, timestamp, identity_key))
            db.execute("""
                UPDATE local_agent_credentials SET tasks_json=? WHERE agent_id IN (
                    SELECT agent_id FROM local_agent_identity_agents WHERE identity_key=? AND revoked_at IS NULL
                    UNION SELECT agent_id FROM local_agent_user_bindings WHERE identity_key=? AND revoked_at IS NULL
                )
            """, (updated, identity_key, identity_key))
            db.execute("""
                INSERT INTO local_agent_permission_audit
                    (occurred_at,agent_id,identity_key,actor,task,action)
                VALUES (?, '*', ?, ?, ?, ?)
            """, (timestamp, identity_key, actor[:120], task, "grant" if grant else "remove"))
            if not grant:
                db.execute("""
                    UPDATE local_agent_jobs SET status='CANCELLED',cancellation_requested=1,
                        finished_at=?,updated_at=?,error_message='Permissão removida no Access Center.'
                    WHERE status='QUEUED' AND task=? AND target_agent_id IN (
                        SELECT agent_id FROM local_agent_identity_agents WHERE identity_key=? AND revoked_at IS NULL
                        UNION SELECT agent_id FROM local_agent_user_bindings WHERE identity_key=? AND revoked_at IS NULL
                    )
                """, (timestamp, timestamp, task, identity_key, identity_key))
        return True

    def identity_access_overview(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT p.identity_key,p.tasks_json,p.updated_at,a.disabled_at,
                       (a.identity_key IS NOT NULL) AS has_account,
                       COUNT(DISTINCT m.agent_id) AS agent_count
                FROM local_agent_identity_permissions p
                LEFT JOIN local_agent_identity_agents m
                    ON m.identity_key=p.identity_key AND m.revoked_at IS NULL
                LEFT JOIN local_agent_nexus_accounts a ON a.identity_key=p.identity_key
                GROUP BY p.identity_key ORDER BY p.identity_key
            """).fetchall()
            granted = self._financial_write_identities(db)
        result = []
        for row in rows:
            permissions = json.loads(row["tasks_json"])
            if row["identity_key"] not in granted:
                # Escopo herdado sem concessão auditada não é exibido como permissão efetiva.
                permissions = [task for task in permissions if task != OP380_WRITE]
            result.append({**dict(row), "tasks_json": json.dumps(permissions), "permissions": permissions})
        return result

    def access_audit(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT occurred_at,identity_key,agent_id,actor,action
                FROM local_agent_access_audit ORDER BY id DESC LIMIT 100
            """).fetchall()
        return [dict(row) for row in rows]

    def registration_audit(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT source,occurred_at,succeeded FROM local_agent_registration_attempts
                ORDER BY id DESC LIMIT 100
            """).fetchall()
        return [dict(row) for row in rows]

    def save_web_remote_session(self, session_id: str, *, dominio: str, usuario: str,
                                unidade: str, agent_id: str, session_binding: str,
                                ttl_seconds: int) -> None:
        now = utc_now()
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        with self._transaction(immediate=True) as db:
            db.execute("""
                INSERT INTO nexus_web_remote_sessions
                    (session_hash,dominio,usuario,unidade,agent_id,session_binding,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?,?)
            """, (digest, dominio, usuario, unidade, agent_id, session_binding,
                  utc_text(now), utc_text(now + timedelta(seconds=ttl_seconds))))

    def load_web_remote_session(self, session_id: str) -> dict[str, str] | None:
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        with self._connect() as db:
            row = db.execute("""
                SELECT dominio,usuario,unidade,agent_id,session_binding,created_at
                FROM nexus_web_remote_sessions
                WHERE session_hash=? AND expires_at>?
            """, (digest, utc_text(utc_now()))).fetchone()
        return dict(row) if row else None

    def delete_web_remote_session(self, session_id: str) -> None:
        digest = hashlib.sha256(session_id.encode()).hexdigest()
        with self._transaction(immediate=True) as db:
            db.execute("DELETE FROM nexus_web_remote_sessions WHERE session_hash=?", (digest,))

    def permission_audit(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT occurred_at, agent_id, identity_key, actor, task, action
                FROM local_agent_permission_audit ORDER BY id DESC LIMIT 100
            """).fetchall()
        return [dict(row) for row in rows]

    def create_pairing(
        self,
        *,
        identity_key: str,
        tasks: frozenset[str],
        created_by: str,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> str:
        identity_key = self._allowed_identity(identity_key)
        checked_tasks = sorted({checked_task(task) for task in tasks})
        if not checked_tasks:
            raise ValueError("Pareamento sem tarefas autorizadas.")
        current = now or utc_now()
        code = f"{secrets.token_hex(6).upper()}-{secrets.token_hex(6).upper()}"
        code_hash = hashlib.sha256(code.encode("ascii")).hexdigest()
        with self._transaction(immediate=True) as db:
            db.execute("""
                INSERT INTO local_agent_pairings (
                    code_hash, identity_key, tasks_json, created_by, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (
                code_hash, identity_key,
                json.dumps(checked_tasks, separators=(",", ":")),
                str(created_by or "admin")[:80], utc_text(current),
                utc_text(current + timedelta(seconds=ttl_seconds)),
            ))
        return code

    def redeem_pairing(
        self,
        *,
        code: str,
        machine_name: str,
        grant_ceiling: frozenset[str] | None = None,
        recovery_only: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        normalized = str(code or "").strip().upper()
        if not re.fullmatch(r"[0-9A-F]{12}-[0-9A-F]{12}", normalized):
            raise LookupError("Código de pareamento inválido ou expirado.")
        machine = re.sub(r"[^A-Za-z0-9._-]", "-", str(machine_name or "windows").strip())[:64]
        machine = machine or "windows"
        current = now or utc_now()
        timestamp = utc_text(current)
        code_hash = hashlib.sha256(normalized.encode("ascii")).hexdigest()
        token = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._transaction(immediate=True) as db:
            pairing = db.execute("""
                SELECT identity_key, tasks_json, created_by FROM local_agent_pairings
                WHERE code_hash=? AND used_at IS NULL AND expires_at>=?
            """, (code_hash, timestamp)).fetchone()
            recovery = pairing is not None and pairing["created_by"].startswith(RECOVERY_PREFIX)
            if pairing is None or (recovery_only and not recovery):
                raise LookupError("Código de pareamento inválido, expirado ou já utilizado.")
            tasks = frozenset(json.loads(pairing["tasks_json"]))
            if grant_ceiling is not None:
                tasks &= grant_ceiling
            existing_policy = db.execute("""
                SELECT tasks_json FROM local_agent_identity_permissions WHERE identity_key=?
            """, (pairing["identity_key"],)).fetchone()
            if existing_policy is not None:
                tasks = frozenset(json.loads(existing_policy["tasks_json"]))
                if grant_ceiling is not None:
                    tasks &= grant_ceiling
            slug = re.sub(r"[^a-z0-9]+", "-", machine.casefold()).strip("-")[:32] or "windows"
            agent_id = f"{slug}-{secrets.token_hex(4)}"
            if not agent_id[0].isalpha():
                agent_id = "windows-" + agent_id
            db.execute("""
                INSERT INTO local_agent_credentials (
                    agent_id, token_hash, tasks_json, machine_name, created_at
                ) VALUES (?, ?, ?, ?, ?)
            """, (agent_id, token_hash, json.dumps(sorted(tasks)), machine, timestamp))
            db.execute("""
                INSERT OR IGNORE INTO local_agent_user_bindings (
                    identity_key, agent_id, created_at
                ) VALUES (?, ?, ?)
            """, (pairing["identity_key"], agent_id, timestamp))
            db.execute("""
                INSERT OR IGNORE INTO local_agent_identity_permissions
                    (identity_key,tasks_json,updated_at) VALUES (?,?,?)
            """, (pairing["identity_key"], json.dumps(sorted(tasks)), timestamp))
            db.execute("""
                INSERT INTO local_agent_identity_agents (identity_key,agent_id,created_at)
                VALUES (?,?,?)
            """, (pairing["identity_key"], agent_id, timestamp))
            db.execute(
                "UPDATE local_agent_pairings SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                (timestamp, code_hash),
            )
            if recovery:
                db.execute("""
                    INSERT INTO local_agent_access_audit(occurred_at,identity_key,agent_id,actor,action)
                    VALUES (?,?,?,?, 'recovery-redeemed')
                """, (timestamp, pairing["identity_key"], agent_id,
                      pairing["created_by"][len(RECOVERY_PREFIX):]))
        return {"agent_id": agent_id, "token": token, "tasks": sorted(tasks),
                "identity": pairing["identity_key"]}

    def authenticate_dynamic_agent(self, *, agent_id: str, token: str) -> frozenset[str] | None:
        with self._connect() as db:
            row = self._active_binding(db, agent_id)
        if row is None:
            return None
        supplied = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        if not secrets.compare_digest(supplied, str(row["token_hash"])):
            return None
        tasks = frozenset(json.loads(row["tasks_json"]))
        return tasks if row["op380_write_action"] == "grant" else tasks - {OP380_WRITE}

    def agent_access_active(self, agent_id: str) -> bool:
        with self._connect() as db:
            return self._active_binding(db, agent_id) is not None

    def agent_revoked_or_disabled(self, *, agent_id: str, token: str) -> bool:
        if not token:
            return False
        supplied = hashlib.sha256(token.encode()).hexdigest()
        with self._connect() as db:
            row = db.execute("""
                SELECT c.token_hash,c.revoked_at,a.disabled_at
                FROM local_agent_credentials c
                LEFT JOIN local_agent_identity_agents m ON m.agent_id=c.agent_id
                LEFT JOIN local_agent_user_bindings b ON b.agent_id=c.agent_id
                LEFT JOIN local_agent_nexus_accounts a
                    ON a.identity_key=COALESCE(m.identity_key,b.identity_key)
                WHERE c.agent_id=?
            """, (agent_id,)).fetchone()
        return bool(row and secrets.compare_digest(supplied, row["token_hash"])
                    and (row["revoked_at"] or row["disabled_at"]))

    def authenticate_existing_lease(self, *, agent_id: str, token: str,
                                    job_id: str, lease_token: str) -> bool:
        if not token or not lease_token:
            return False
        supplied = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connect() as db:
            row = db.execute("""
                SELECT c.token_hash,j.lease_token FROM local_agent_credentials c
                JOIN local_agent_jobs j ON j.agent_id=c.agent_id
                WHERE c.agent_id=? AND j.id=? AND j.status='LEASED'
                  AND j.lease_expires_at>=?
            """, (agent_id, job_id, utc_text(utc_now()))).fetchone()
        return bool(row and secrets.compare_digest(supplied, row["token_hash"])
                    and secrets.compare_digest(lease_token, row["lease_token"]))

    def dynamic_agent_proof_secret(self, agent_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT token_hash FROM local_agent_credentials
                WHERE agent_id=? AND revoked_at IS NULL
            """, (agent_id,)).fetchone()
        return f"sha256:{row['token_hash']}" if row is not None else None

    def dynamic_agent_tasks(
        self, *, agent_id: str
    ) -> frozenset[str] | None:
        import json

        with self._connect() as db:
            row = self._active_binding(db, agent_id)

        if row is None:
            return None

        try:
            tasks = json.loads(row["tasks_json"])
        except (TypeError, ValueError):
            return None

        if not isinstance(tasks, list):
            return None

        if not all(isinstance(task, str) for task in tasks):
            return None

        if row["op380_write_action"] != "grant":
            return frozenset(tasks) - {OP380_WRITE}
        return frozenset(tasks)

    def bound_agent(self, *, dominio: str, usuario: str) -> str | None:
        agents = self.bound_agents(dominio=dominio, usuario=usuario)
        return agents[0] if len(agents) == 1 else None

    def bound_agents(self, *, dominio: str, usuario: str) -> list[str]:
        if not domain_allowed(dominio):
            return []
        identity_key = self._identity_key(f"{dominio}/{usuario}")
        with self._connect() as db:
            rows = db.execute("""
                SELECT DISTINCT c.agent_id FROM local_agent_credentials c
                LEFT JOIN local_agent_identity_agents m
                    ON m.agent_id=c.agent_id AND m.revoked_at IS NULL
                LEFT JOIN local_agent_user_bindings b
                    ON b.agent_id=c.agent_id AND b.revoked_at IS NULL
                LEFT JOIN local_agent_nexus_accounts a
                    ON a.identity_key=COALESCE(m.identity_key,b.identity_key)
                WHERE COALESCE(m.identity_key,b.identity_key)=?
                  AND c.revoked_at IS NULL
                  AND (c.expires_at IS NULL OR c.expires_at>=?)
                  AND (a.identity_key IS NULL OR a.disabled_at IS NULL)
                ORDER BY c.agent_id
            """, (identity_key, utc_text(utc_now()))).fetchall()
        return [str(row["agent_id"]) for row in rows]

    def agent_domain(self, agent_id: str) -> str:
        """Domínio do vínculo do agente, inclusive revogado; vazio se nunca houve vínculo.

        O payload dos jobs manuais é apagado na conclusão e não serve para esta decisão.
        """
        with self._connect() as db:
            row = db.execute("""
                SELECT identity_key FROM local_agent_identity_agents WHERE agent_id=?
                UNION ALL SELECT identity_key FROM local_agent_user_bindings WHERE agent_id=? LIMIT 1
            """, (agent_id, agent_id)).fetchone()
        return row["identity_key"].split("/", 1)[0].upper() if row else ""

    def revoke_agent(self, agent_id: str, *, now: datetime | None = None,
                     actor: str | None = None) -> bool:
        timestamp = utc_text(now or utc_now())
        with self._transaction(immediate=True) as db:
            binding = self._active_binding(db, agent_id)
            updated = db.execute("""
                UPDATE local_agent_credentials SET revoked_at=?
                WHERE agent_id=? AND revoked_at IS NULL
            """, (timestamp, agent_id))
            if updated.rowcount != 1:
                return False
            if actor and binding:
                db.execute("""
                    INSERT INTO local_agent_access_audit
                        (occurred_at,identity_key,agent_id,actor,action)
                    VALUES (?,?,?,?, 'revoke-agent')
                """, (timestamp, binding["identity_key"], agent_id, actor[:120]))
            db.execute("""
                UPDATE local_agent_user_bindings SET revoked_at=?
                WHERE agent_id=? AND revoked_at IS NULL
            """, (timestamp, agent_id))
            db.execute("""
                UPDATE local_agent_identity_agents SET revoked_at=?
                WHERE agent_id=? AND revoked_at IS NULL
            """, (timestamp, agent_id))
            db.execute("""
                UPDATE local_agent_jobs
                SET status='CANCELLED', cancellation_requested=1, finished_at=?, updated_at=?,
                    error_message='Agente revogado pelo administrador.'
                WHERE target_agent_id=? AND status='QUEUED'
            """, (timestamp, timestamp, agent_id))
            db.execute("DELETE FROM local_agent_sessions WHERE agent_id=?", (agent_id,))
            db.execute("""
                UPDATE local_agent_jobs SET cancellation_requested=1, updated_at=?
                WHERE target_agent_id=? AND (task=? OR task GLOB 'ssw.manual.*') AND status='LEASED'
            """, (timestamp, agent_id, GCE_QUERY_TASK))
            db.execute("""
                DELETE FROM local_agent_gce_reports WHERE job_id IN (
                    SELECT id FROM local_agent_jobs WHERE target_agent_id=? AND (task=? OR task GLOB 'ssw.manual.*')
                )
            """, (agent_id, GCE_QUERY_TASK))
        return True

    def session_status(
        self,
        *,
        agent_id: str,
        session_binding: str,
        offline_seconds: int,
        now: datetime | None = None,
    ) -> dict[str, str]:
        current = now or utc_now()
        digest = hashlib.sha256(session_binding.encode("utf-8")).hexdigest()
        with self._connect() as db:
            agent = db.execute(
                "SELECT last_seen_at FROM local_agent_agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
            session = db.execute("""
                SELECT state, operation, observed_unit, last_seen_at
                FROM local_agent_sessions
                WHERE session_digest=? AND agent_id=?
            """, (digest, agent_id)).fetchone()
        if agent is None:
            return {"state": "offline", "message": "Agente deste computador ainda não se conectou.", "operation": "", "observed_unit": ""}
        last_seen = datetime.fromisoformat(str(agent["last_seen_at"]))
        if current - last_seen > timedelta(seconds=offline_seconds):
            return {"state": "offline", "message": "Agente deste computador está offline. Inicie o Nexus Local Agent.", "operation": "", "observed_unit": ""}
        if session is None:
            return {"state": "connecting", "message": "Confirmando a sessão SSW no agente deste computador.", "operation": "", "observed_unit": ""}
        state = str(session["state"])
        operation = str(session["operation"] or "")
        unit = str(session["observed_unit"] or "")
        if state == "reauthentication_required":
            message = "Sessão SSW expirada ou Chromium desconectado. Faça login novamente."
        elif state == "busy":
            message = f"Automação em andamento: {operation}." if operation else "Sessão SSW ocupada por outra automação."
        else:
            message = "Sessão SSW autenticada no agente deste computador."
        return {"state": state, "message": message, "operation": operation, "observed_unit": unit}

    def agent_online(
        self,
        agent_id: str,
        *,
        offline_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        with self._connect() as db:
            row = db.execute(
                "SELECT last_seen_at FROM local_agent_agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
        if row is None:
            return False
        last_seen = datetime.fromisoformat(str(row["last_seen_at"]))
        return (now or utc_now()) - last_seen <= timedelta(seconds=offline_seconds)
