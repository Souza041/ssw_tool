"""Durable, per-job OP930 state. Only the OP930 executor uses this directory."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from modules.local_agent.profiles import profile_directory
from modules.local_agent.windows_credentials import protect_token, unprotect_token


class OP930Workspace:
    def __init__(self, job_id: str, *, base: Path | None = None):
        self.job_id = str(UUID(job_id))
        self.root = (base or profile_directory() / "op930-workspaces") / self.job_id
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.root / "state.sqlite3"
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE, level TEXT NOT NULL,
                    message TEXT NOT NULL, event_at TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    name TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
                    digest TEXT NOT NULL, size INTEGER NOT NULL, count INTEGER
                );
            """)
        if os.name != "nt":
            self.db_path.chmod(0o600)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def exclusive(self):
        """Fence duplicate local workers, including separate Windows sessions."""
        lock_path = self.root / "workspace.lock"
        with lock_path.open("a+b") as handle:
            if lock_path.stat().st_size == 0:
                handle.write(b"\0")
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BlockingIOError("Outro processo já está executando este job OP930.") from exc
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def put(self, name: str, value: str, *, private: bool = False) -> None:
        stored = protect_token(value) if private and os.name == "nt" else value
        with self._connect() as db:
            db.execute("INSERT INTO state(name,value) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                       (name, stored))

    def get(self, name: str, *, private: bool = False) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
        return unprotect_token(row["value"]) if row and private and os.name == "nt" else row["value"] if row else None

    def initialize(self, payload: dict, lease_token: str, agent_id: str) -> None:
        scope = [agent_id, *(str(payload.get(key) or "") for key in
                             ("dominio", "usuario", "unidade", "session_binding", "data_inicial", "data_final"))]
        fingerprint = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
        previous = self.get("scope")
        if previous is not None and previous != fingerprint:
            raise ValueError("Escopo OP930 divergente do workspace original.")
        encoded_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if os.name == "nt":
            encoded_payload = protect_token(encoded_payload)
            lease_token = protect_token(lease_token)
        with self._connect() as db:
            db.executemany("""INSERT INTO state(name,value) VALUES (?,?)
                              ON CONFLICT(name) DO UPDATE SET value=excluded.value""",
                           [("scope", fingerprint), ("payload", encoded_payload),
                            ("lease_token", lease_token), ("status", "executando")])

    def payload(self) -> dict:
        return json.loads(self.get("payload", private=True) or "{}")

    def lease_token(self) -> str:
        return self.get("lease_token", private=True) or ""

    def add_log(self, level: str, message: str) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO outbox(event_id,level,message,event_at) VALUES (?,?,?,?)",
                       (uuid4().hex, level, message, datetime.now(timezone.utc).isoformat()))

    def pending_logs(self, limit: int = 100) -> list[dict[str, str]]:
        with self._connect() as db:
            rows = db.execute("SELECT event_id,level,message,event_at FROM outbox WHERE acknowledged=0 ORDER BY id LIMIT ?",
                              (limit,)).fetchall()
        return [dict(row) for row in rows]

    def acknowledge_logs(self, event_ids: list[str]) -> None:
        if not event_ids:
            return
        with self._connect() as db:
            db.executemany("UPDATE outbox SET acknowledged=1 WHERE event_id=?", [(item,) for item in event_ids])

    def record_artifact(self, name: str, path: Path, *, count: int | None = None) -> None:
        path = path.resolve()
        if not path.is_relative_to(self.root.resolve()) or not path.is_file() or not path.stat().st_size:
            raise ValueError("Artefato OP930 fora do workspace ou vazio.")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with self._connect() as db:
            db.execute("""INSERT INTO artifacts(name,relative_path,digest,size,count)
                          VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                          relative_path=excluded.relative_path,digest=excluded.digest,
                          size=excluded.size,count=excluded.count""",
                       (name, str(path.relative_to(self.root.resolve())), digest, path.stat().st_size, count))

    def artifact(self, name: str) -> tuple[Path, int | None] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM artifacts WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        path = (self.root / row["relative_path"]).resolve()
        if not path.is_relative_to(self.root.resolve()) or not path.is_file() or path.stat().st_size != row["size"]:
            return None
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != row["digest"]:
                return None
        return path, row["count"]

    @classmethod
    def pending(cls, *, base: Path | None = None):
        root = base or profile_directory() / "op930-workspaces"
        if not root.is_dir():
            return []
        result = []
        for path in root.iterdir():
            if not path.is_dir() or not (path / "state.sqlite3").is_file():
                continue
            try:
                workspace = cls(path.name, base=root)
                if (workspace.get("status") not in {"concluido", "falhou", "cancelado", "bloqueado"}
                        and workspace.get("payload") and workspace.get("lease_token")):
                    result.append(workspace)
            except (ValueError, OSError, sqlite3.DatabaseError):
                continue
        return result
