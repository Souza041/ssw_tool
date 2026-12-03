"""Filesystem-backed, atomic release catalog for the Windows agent."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


VERSION = re.compile(r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$")
POLICIES = {"optional", "recommended", "required"}
MAX_INSTALLER = 512 * 1024 * 1024


class ReleaseStore:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or os.environ.get("NEXUS_AGENT_RELEASE_DIR", "/var/lib/nexus/agent-releases")).absolute()

    def _manifest_path(self, version: str) -> Path:
        if not VERSION.fullmatch(version):
            raise ValueError("Versão inválida.")
        return self.root / version / "manifest.json"

    def get(self, version: str) -> dict | None:
        path = self._manifest_path(version)
        if path.parent.is_symlink() or not path.is_file() or path.is_symlink():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def current(self) -> dict | None:
        pointer = self.root / "current.json"
        if not pointer.is_file() or pointer.is_symlink():
            return None
        version = json.loads(pointer.read_text(encoding="utf-8")).get("version", "")
        return self.get(version)

    def list(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        versions = [p.name for p in self.root.iterdir() if p.is_dir() and not p.is_symlink() and VERSION.fullmatch(p.name)]
        return [item for version in sorted(versions, key=lambda s: tuple(map(int, s.split("."))), reverse=True)
                if (item := self.get(version)) is not None]

    def _atomic_json(self, path: Path, value: dict) -> None:
        fd, name = tempfile.mkstemp(prefix=".release-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def publish(self, source, *, version: str, policy: str, minimum_version: str,
                changelog: str, actor: str) -> dict:
        self._manifest_path(version)
        if policy not in POLICIES or not VERSION.fullmatch(minimum_version):
            raise ValueError("Política ou versão mínima inválida.")
        if len(changelog) > 10000 or len(actor) > 120:
            raise ValueError("Metadados do release excedem o limite.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750)
        target = self.root / version
        target.mkdir(mode=0o750)  # Existing versions are immutable.
        digest = hashlib.sha256()
        size = 0
        try:
            with (target / "NexusAgentSetup.exe").open("xb") as output:
                while chunk := source.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_INSTALLER:
                        raise ValueError("Instalador excede 512 MiB.")
                    digest.update(chunk)
                    output.write(chunk)
            if size == 0:
                raise ValueError("Instalador vazio.")
            manifest = {"version": version, "sha256": digest.hexdigest(), "size": size,
                        "published_at": datetime.now(timezone.utc).isoformat(), "changelog": changelog,
                        "policy": policy, "minimum_version": minimum_version,
                        "platform": "Windows 10/11 x64", "published_by": actor}
            self._atomic_json(target / "manifest.json", manifest)
            self.activate(version, actor=actor)
            return manifest
        except BaseException:
            for child in target.iterdir():
                child.unlink()
            target.rmdir()
            raise

    def activate(self, version: str, *, actor: str) -> None:
        if self.get(version) is None:
            raise LookupError("Release inexistente.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750)
        previous = self.current()
        self._atomic_json(self.root / "current.json", {"version": version})
        with (self.root / "history.jsonl").open("a", encoding="utf-8") as history:
            history.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "version": version,
                                      "previous": previous["version"] if previous else None, "actor": actor}) + "\n")

    def installer(self, version: str) -> Path:
        manifest = self.get(version)
        if manifest is None:
            raise LookupError("Release inexistente.")
        path = self.root / version / "NexusAgentSetup.exe"
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size != manifest["size"]:
            raise LookupError("Instalador indisponível.")
        return path
