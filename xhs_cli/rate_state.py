"""Persistent, cross-process rate-limit and verification-cooldown state.

This tool is for legitimate personal use. When the platform asks for
verification (HTTP 461/471), the right response is to stop, let the user
complete verification in their browser, and only then continue. Persisting
the cooldown on disk means separate CLI invocations cannot accidentally
hammer through it and burn the account/IP reputation.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .constants import CONFIG_DIR_NAME

RATE_STATE_FILE = "rate_state.json"
# Progressive cooldown after a verification challenge: 5m, 10m, 20m, ...
BASE_COOLDOWN_S = 300
MAX_COOLDOWN_S = 3600


def get_rate_state_path() -> Path:
    config_dir = Path.home() / CONFIG_DIR_NAME
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / RATE_STATE_FILE


def load_rate_state(path: Path | None = None) -> dict:
    state_path = path or get_rate_state_path()
    try:
        data = json.loads(state_path.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_rate_state(state: dict, path: Path | None = None) -> None:
    state_path = path or get_rate_state_path()
    state_path.write_text(json.dumps(state, indent=2))
    state_path.chmod(0o600)


def cooldown_remaining(state: dict, now: float | None = None) -> float:
    """Seconds left in verification cooldown (0 when clear)."""
    until = float(state.get("cooldown_until", 0) or 0)
    return max(0.0, until - (now if now is not None else time.time()))


def record_request(state: dict, now: float | None = None) -> dict:
    state["last_request_at"] = now if now is not None else time.time()
    return state


def record_verification(state: dict, now: float | None = None) -> dict:
    """Record a 461/471 challenge and arm the progressive cooldown."""
    current = now if now is not None else time.time()
    count = int(state.get("verify_count", 0) or 0) + 1
    cooldown = min(MAX_COOLDOWN_S, BASE_COOLDOWN_S * (2 ** (count - 1)))
    state["verify_count"] = count
    state["cooldown_until"] = current + cooldown
    state["last_request_at"] = current
    return state


def clear_verification(state: dict) -> dict:
    state["verify_count"] = 0
    state["cooldown_until"] = 0
    return state
