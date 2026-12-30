"""Local search-result cache.

Repeated identical searches within the TTL are served from disk instead of
hitting the platform again. Legitimate personal use rarely needs the same
keyword re-fetched minutes later.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .constants import CONFIG_DIR_NAME

SEARCH_CACHE_FILE = "search_cache.json"
SEARCH_CACHE_TTL_S = 6 * 3600
_MAX_ENTRIES = 200


def get_search_cache_path() -> Path:
    config_dir = Path.home() / CONFIG_DIR_NAME
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / SEARCH_CACHE_FILE


def cache_key(keyword: str, sort: str, note_type: int, page: int) -> str:
    return f"{keyword}|{sort}|{note_type}|{page}"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def get_cached_search(key: str, path: Path | None = None, now: float | None = None) -> Any | None:
    entry = _load(path or get_search_cache_path()).get(key)
    if not isinstance(entry, dict):
        return None
    cached_at = float(entry.get("cached_at", 0) or 0)
    if (now if now is not None else time.time()) - cached_at > SEARCH_CACHE_TTL_S:
        return None
    return entry.get("result")


def put_cached_search(key: str, result: Any, path: Path | None = None, now: float | None = None) -> None:
    cache_path = path or get_search_cache_path()
    data = _load(cache_path)
    data[key] = {"cached_at": now if now is not None else time.time(), "result": result}
    if len(data) > _MAX_ENTRIES:
        oldest = sorted(data, key=lambda k: float(data[k].get("cached_at", 0) or 0))
        for stale in oldest[: len(data) - _MAX_ENTRIES]:
            del data[stale]
    cache_path.write_text(json.dumps(data, ensure_ascii=False))
    cache_path.chmod(0o600)
