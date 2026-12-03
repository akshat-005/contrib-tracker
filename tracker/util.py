from __future__ import annotations

from datetime import datetime, timedelta, timezone


def parse_ts(s: str) -> datetime:
    if "T" not in s:  # plain date, e.g. a config value
        s += "T00:00:00Z"
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ago(dt: datetime, now: datetime) -> str:
    secs = max(0, int((now - dt).total_seconds()))
    if secs >= 86400:
        return f"{secs // 86400}d"
    if secs >= 3600:
        return f"{secs // 3600}h"
    return f"{max(1, secs // 60)}m"


def fmt_day(dt: datetime) -> str:
    """Short local date for messages, e.g. 'Thu 10 Dec'."""
    return dt.astimezone().strftime("%a %d %b")


def fmt_when(value: str | datetime | None) -> str:
    """Local 'YYYY-MM-DD HH:MM' for the spreadsheet; '' for missing values."""
    if not value:
        return ""
    dt = parse_ts(value) if isinstance(value, str) else value
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def due(at: str, days: int) -> str:
    return fmt_day(parse_ts(at) + timedelta(days=days))
