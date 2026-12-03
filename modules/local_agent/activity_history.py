"""Small local history with only task identifier, outcome and timestamp."""
from __future__ import annotations

import json
from pathlib import Path

from modules.local_agent.windows_credentials import default_config_path


def history_path() -> Path:
    return default_config_path().with_name("activity.json")


def load() -> list[dict]:
    try:
        rows = json.loads(history_path().read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return [row for row in rows[:30] if isinstance(row, dict)
                    and set(row) == {"at", "task", "state"}
                    and all(isinstance(value, str) for value in row.values())]
    except (OSError, ValueError):
        pass
    return []


def save(rows: list[dict]) -> None:
    path = history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(rows[:30], ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)
