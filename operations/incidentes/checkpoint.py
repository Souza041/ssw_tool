"""Resultados OP101 já consultados, isolados por identidade e período no agente."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time


class OP101Checkpoint:
    MAX_AGE = 24 * 3600

    def __init__(self, root: Path, scope: tuple[str, ...]):
        key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        self.directory = root / key
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for file in self.directory.glob("*.json"):
            if time.time() - file.stat().st_mtime > self.MAX_AGE:
                file.unlink(missing_ok=True)

    def _path(self, ctrc):
        key = hashlib.sha256(ctrc.encode()).hexdigest()
        return self.directory / f"{key}.json"

    def load(self, ctrc):
        file = self._path(ctrc)
        try:
            if time.time() - file.stat().st_mtime > self.MAX_AGE:
                return None
            data = file.read_text(encoding="utf-8")
            if os.name == "nt":
                from modules.local_agent.windows_credentials import unprotect_token

                data = unprotect_token(data)
            record = json.loads(data)
        except (OSError, ValueError, RuntimeError):
            return None
        if isinstance(record, dict) and record.get("ctrc") == ctrc and isinstance(record.get("ocorrencias"), list):
            return record
        return None

    def save(self, ctrc, record):
        data = json.dumps(record, ensure_ascii=False)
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
