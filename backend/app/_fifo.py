"""Small JSON persistence helpers used by the Flow watchlist."""

from __future__ import annotations

import json
from pathlib import Path


def load_json(path: Path) -> list:
    """Load a JSON array from *path*, returning [] on failure."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_json(path: Path, data: object) -> None:
    """Write *data* as JSON, creating the parent directory."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
    except OSError:
        pass
