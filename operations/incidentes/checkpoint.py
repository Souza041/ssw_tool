"""Resultados OP101 já consultados, isolados por identidade e período no agente."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import zlib
from datetime import datetime
from zipfile import BadZipFile, ZipFile


_DATETIME_FIELDS = {"inclusao_dt", "data_hora_dt"}


def _checkpoint_value(value, *, field=None):
    """Converte somente os datetimes conhecidos do contrato OP101 para JSON."""
    if field in _DATETIME_FIELDS and isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _checkpoint_value(item, field=key) for key, item in value.items()}
    if isinstance(value, list):
        return [_checkpoint_value(item) for item in value]
    return value


def _restore_checkpoint_value(value, *, field=None):
    if field in _DATETIME_FIELDS and isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, dict):
        return {key: _restore_checkpoint_value(item, field=key) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_checkpoint_value(item) for item in value]
    return value


class OP101Checkpoint:
    MAX_AGE = 24 * 3600
    MAX_RECORD_BYTES = float('inf')

    def __init__(self, root: Path, scope: tuple[str, ...]):
        key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        self.on_read_error = None
        self.directory = root / key
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for file in self.directory.glob("*.json"):
            if time.time() - file.stat().st_mtime > self.MAX_AGE:
                file.unlink(missing_ok=True)

    def _path(self, ctrc):
        key = hashlib.sha256(ctrc.encode()).hexdigest()
        return self.directory / f"{key}.json"

    def _read(self, ctrc):
        file = self._path(ctrc)
        try:
            stat = file.stat()
            if time.time() - stat.st_mtime > self.MAX_AGE or stat.st_size > self.MAX_RECORD_BYTES:
                return None
            data = file.read_text(encoding="utf-8")
            if os.name == "nt":
                from modules.local_agent.windows_credentials import unprotect_token

                data = unprotect_token(data)
            record = _restore_checkpoint_value(json.loads(data))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RuntimeError) as exc:
            if self.on_read_error is not None:
                self.on_read_error(exc)
            return None
        return record

    def load(self, ctrc):
        record = self._read(ctrc)
        if isinstance(record, dict) and record.get("ctrc") == ctrc and isinstance(record.get("ocorrencias"), list):
            return record
        return None

    def save(self, ctrc, record):
        # Não use default=str: tipos inesperados precisam continuar visíveis como
        # defeito, em vez de serem persistidos com perda silenciosa de semântica.
        data = json.dumps(_checkpoint_value(record), ensure_ascii=False)
        if os.name == "nt":
            from modules.local_agent.windows_credentials import protect_token

            data = protect_token(data)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, self._path(ctrc))
        finally:
            temporary.unlink(missing_ok=True)

    def clear(self):
        for file in self.directory.glob("*.json"):
            file.unlink(missing_ok=True)

class XMLCheckpoint(OP101Checkpoint):
    """ZIPs de CT-e protegidos por DPAPI, no mesmo escopo do checkpoint OP101."""

    MAX_ZIP_BYTES = 2 * 1024 * 1024
    MAX_RECORD_BYTES = 5 * 1024 * 1024

    @classmethod
    def valid_zip(cls, data):
        if not data or len(data) > cls.MAX_ZIP_BYTES:
            return False
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                return (len(entries) <= 32 and sum(item.file_size for item in entries) <= 8 * 1024 * 1024
                        and any(item.filename.lower().endswith(".xml") for item in entries)
                        and archive.testzip() is None)
        except (BadZipFile, OSError, EOFError, RuntimeError, ValueError, zlib.error):
            return False

    @staticmethod
    def _identity(ctrc, sequencial):
        return json.dumps([ctrc, sequencial], separators=(",", ":"))

    def restore(self, ctrc, sequencial, output_dir):
        identity = self._identity(ctrc, sequencial)
        record = self._read(identity)
        if not isinstance(record, dict) or record.get("identity") != identity:
            return None
        try:
            data = base64.b64decode(record["zip"], validate=True)
        except (KeyError, TypeError, ValueError):
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest != record.get("sha256") or not self.valid_zip(data):
            return None
        path = Path(output_dir) / (hashlib.sha256(identity.encode()).hexdigest() + ".zip")
        path.write_bytes(data)
        return path

    def remember(self, ctrc, sequencial, path):
        path = Path(path)
        if path.stat().st_size > self.MAX_ZIP_BYTES:
            return
        data = path.read_bytes()
        if self.valid_zip(data):
            identity = self._identity(ctrc, sequencial)
            self.save(identity, {"identity": identity, "sha256": hashlib.sha256(data).hexdigest(),
                                 "zip": base64.b64encode(data).decode("ascii")})

    def discard(self, ctrc, sequencial):
        self._path(self._identity(ctrc, sequencial)).unlink(missing_ok=True)
