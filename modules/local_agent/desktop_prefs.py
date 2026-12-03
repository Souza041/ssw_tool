"""Non-secret, per-user desktop preferences."""
from __future__ import annotations

import json
import os
from pathlib import Path

from modules.local_agent.windows_credentials import default_config_path


DEFAULTS = {"theme": "system", "nexus_connection": "corporate", "custom_proxy": "",
            "ssw_connection": "corporate", "autostart": True, "notifications": True,
            "start_minimized": False, "dismissed_version": ""}


def path() -> Path:
    return default_config_path().with_name("desktop.json")


def load() -> dict:
    try:
        value = json.loads(path().read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return {**DEFAULTS, **{key: value[key] for key in DEFAULTS if key in value}}
    except (OSError, ValueError):
        pass
    return DEFAULTS.copy()


def save(value: dict) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps({key: value[key] for key in DEFAULTS}), encoding="utf-8")
    os.replace(temporary, target)


def set_autostart(enabled: bool) -> None:
    """Use the per-user Run key; remove the legacy Startup shortcut on change."""
    if os.name != "nt":
        return
    import sys
    import winreg
    if not getattr(sys, "frozen", False):
        return
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/Nexus Local Agent.lnk"
    startup.unlink(missing_ok=True)
    key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as handle:
        if enabled:
            winreg.SetValueEx(handle, "Nexus Local Agent", 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(handle, "Nexus Local Agent")
            except FileNotFoundError:
                pass
