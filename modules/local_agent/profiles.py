"""Perfis SSW do agente Windows: um dispositivo Nexus por identidade, no mesmo computador.

O pareamento anterior à 0.2.24 é o perfil "principal" e continua exatamente onde estava,
sem mover nem reescrever arquivos; por isso um rollback do instalador o encontra intacto.
Cada perfil novo tem pasta própria com token, histórico, checkpoints e log.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import secrets

from modules.local_agent import windows_credentials


PRINCIPAL = "principal"
_PROFILE_ID = re.compile(r"[0-9a-f]{12}")
_log = logging.getLogger(__name__)
_active_directory: Path | None = None


@dataclass(frozen=True)
class Profile:
    id: str
    directory: Path
    config_path: Path
    identity: str = ""
    agent_id: str = ""
    pending: bool = False
    readable: bool = True


def _root() -> Path:
    return windows_credentials.default_config_path().parent


def _selection_path() -> Path:
    return _root() / "profiles.json"


def _read(profile_id: str, directory: Path) -> Profile:
    path = directory / "config.json"
    try:
        config = windows_credentials.load_config(path)
    except (OSError, ValueError):
        return Profile(profile_id, directory, path, readable=False)
    return Profile(profile_id, directory, path, str(config.get("identity") or "").casefold(),
                   str(config["agent_id"]), bool(config.get("registration_pending")))


def list_profiles() -> list[Profile]:
    result = []
    root = _root()
    if (root / "config.json").is_file():
        result.append(_read(PRINCIPAL, root))
    folder = root / "profiles"
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if _PROFILE_ID.fullmatch(path.name) and not path.is_symlink() and (path / "config.json").is_file():
                result.append(_read(path.name, path))
    return result


def find(profile_id: str) -> Profile | None:
    return next((item for item in list_profiles() if item.id == profile_id), None)


def current() -> Profile | None:
    """Perfil escolhido por último; sem escolha válida, o primeiro legível."""
    items = list_profiles()
    try:
        saved = json.loads(_selection_path().read_text(encoding="utf-8"))
        chosen = saved.get("active") if isinstance(saved, dict) else None
    except (OSError, ValueError):
        chosen = None
    selected = next((item for item in items if item.id == chosen), None)
    if selected is not None and selected.readable:
        return selected
    fallback = next((item for item in items if item.readable), selected or (items[0] if items else None))
    if selected is not None and fallback is not selected:
        _log.warning("Perfil selecionado ilegível; usando outro perfil deste computador.")
    return fallback


def select(profile_id: str) -> None:
    windows_credentials.save_config(_selection_path(), {"active": profile_id})


def new_profile() -> Profile:
    """Reserva um identificador; a pasta só passa a existir quando o cadastro é salvo."""
    profile_id = secrets.token_hex(6)
    directory = _root() / "profiles" / profile_id
    return Profile(profile_id, directory, directory / "config.json", pending=True)


def external(config_path: Path) -> Profile:
    """--config explícito: perfil avulso, fora da lista e da seleção."""
    return Profile("", _root(), Path(config_path))


def activate(profile: Profile) -> None:
    global _active_directory
    _active_directory = profile.directory


def profile_directory() -> Path:
    """Pasta dos dados exclusivos do perfil em uso (histórico, checkpoints, retomadas, log)."""
    return _active_directory or _root()


def label(profile: Profile, items: list[Profile] = ()) -> str:
    if not profile.readable:
        return f"Perfil ilegível ({profile.id})"
    if not profile.identity:
        return f"Novo perfil · aguardando login ({profile.agent_id[-6:]})" if profile.pending else profile.agent_id
    domain, _, user = profile.identity.partition("/")
    text = f"{domain.upper()} · {user}"
    if sum(item.identity == profile.identity for item in items) > 1:
        text += f" ({profile.agent_id[-6:]})"
    return text
