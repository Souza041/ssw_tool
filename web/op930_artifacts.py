"""Retenção privada dos dois arquivos de uma OP930 parcial recuperável."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from uuid import UUID

_lock = threading.Lock()
_NAMES = ("incidentes_op930_parcial.xlsx", "volume_ctrcs_op930.xlsx")


def _root() -> Path:
    from modules.local_agent.config import load_server_settings

    configured = os.getenv("NEXUS_OP930_RESULT_DIR")
    root = Path(configured) if configured else load_server_settings().database_path.parent / "op930-results"
    if not root.is_absolute():
        raise RuntimeError("Diretório de resultados OP930 deve ser absoluto.")
    if root.is_symlink():
        raise RuntimeError("Diretório de resultados OP930 não pode ser link simbólico.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    return root.resolve()


def _limits():
    hours = max(1, min(int(os.getenv("NEXUS_OP930_RESULT_RETENTION_HOURS", "72")), 720))
    cap = max(128, min(int(os.getenv("NEXUS_OP930_RESULT_STORE_MAX_MIB", "1024")), 10240)) * 1024 * 1024
    return hours * 3600, cap


def _metadata(path: Path):
    try:
        data = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        if data.get("version") != 1 or data.get("files") != list(_NAMES):
            return None
        if time.time() >= float(data["expires_at"]):
            return None
        if not isinstance(data.get("digests"), list) or len(data["digests"]) != 2:
            return None
        for index, digest in enumerate(data["digests"]):
            file = path / str(index)
            if not file.is_file() or file.is_symlink():
                return None
            with file.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    return None
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load(job_id: str):
    try:
        UUID(job_id)
    except (TypeError, ValueError):
        return None
    path = _root() / job_id
    if path.is_symlink() or not path.is_dir():
        return None
    data = _metadata(path)
    return (path, data) if data else None


def _cleanup(root: Path):
    # Não apaga dados corrompidos ainda dentro da retenção: ficam indisponíveis
    # para recuperação, mas preservados para investigação.
    for path in root.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        if not path.resolve().is_relative_to(root):
            continue
        if path.name.startswith(".op930-") and time.time() - path.stat().st_mtime > 3600:
            shutil.rmtree(path)
            continue
        try:
            UUID(path.name)
        except ValueError:
            continue
        try:
            expires = float(json.loads((path / "metadata.json").read_text(encoding="utf-8"))["expires_at"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if time.time() >= expires:
            shutil.rmtree(path)


def cleanup_expired() -> None:
    with _lock:
        _cleanup(_root())


def save(job, source: Path):
    root = _root()
    retention, cap = _limits()
    with _lock:
        _cleanup(root)
        size = sum((source / str(index)).stat().st_size for index in range(2))
        occupied = sum(file.stat().st_size for directory in root.iterdir() if directory.is_dir()
                       for file in directory.iterdir() if file.is_file())
        if not 0 < size <= cap or occupied + size > cap:
            raise RuntimeError("Espaço reservado a resultados OP930 esgotado.")
        final = root / job.id
        if final.exists():
            raise RuntimeError("Resultado OP930 já persistido.")
        staging = Path(tempfile.mkdtemp(prefix=".op930-", dir=root))
        try:
            digests = []
            for index in range(2):
                target = staging / str(index)
                shutil.copyfile(source / str(index), target)
                os.chmod(target, 0o600)
                with target.open("r+b") as stream:
                    os.fsync(stream.fileno())
                    stream.seek(0)
                    digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
            identity = {key: job.manual_identity[key] for key in ("dominio", "usuario", "unidade")}
            metadata = {
                "version": 1, "files": list(_NAMES), "digests": digests,
                "created_at": time.time(), "expires_at": time.time() + retention,
                "remote_id": job.remote_id, "agent_id": job.agent_id,
                "identity": identity, "params": job.manual_params,
                "started_at": job.started_at, "finished_at": job.finished_at,
                "progress": job.progress, "total": job.total,
                "recoverable": bool(job.recoverable),
            }
            meta = staging / "metadata.json"
            meta.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
            os.chmod(meta, 0o600)
            with meta.open("r+b") as stream:
                os.fsync(stream.fileno())
            os.replace(staging, final)
            if os.name != "nt":
                descriptor = os.open(root, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            return final, metadata
        finally:
            if staging.exists() and not staging.is_symlink() and staging.resolve().is_relative_to(root):
                shutil.rmtree(staging)
