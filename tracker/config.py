from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "username": "",
    "thresholds": {
        "claim_no_response_days": 4,
        "assigned_no_pr_days": 7,
        "pr_no_review_days": 7,
        "changes_idle_days": 2,
        "fork_idle_days": 3,
        "max_reminders": 3,
    },
    "forks": {"since": ""},  # ignore forks created before this date; "" = first run
    "sheet": {"events_rows": 500, "history_items": 5},
    "finder": {
        "labels": ["good first issue", "help wanted"],
        "max_age_days": 45,
        "per_repo": 5,
        "scan_per_run": 4,
        "watch": [],
    },
    "digest": {"max_actions": 8, "max_suggestions": 5},
    "notify": {
        "channel": "console",
        "window_hours": 24,
        "session_days": 3,
        "warn_hours": 24,
    },
}


class ConfigError(RuntimeError):
    pass


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.toml"
    if not path.exists():
        return copy.deepcopy(DEFAULTS)
    with open(path, "rb") as f:
        return _merge(DEFAULTS, tomllib.load(f))


def load_env(path: Path | None = None) -> None:
    """Load KEY=VALUE lines from .env into os.environ (existing vars win)."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))
