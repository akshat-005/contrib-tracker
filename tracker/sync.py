from __future__ import annotations

from datetime import datetime, timedelta

from . import db, gh
from .config import DEFAULTS
from .events import Event, derive
from .stages import SEARCH_QUERY, SEARCH_QUERY_NO_CHECKS, derive_stage, normalize, pr_closed_issues
from .util import iso, parse_ts


def ensure_baseline(conn, now: datetime) -> datetime:
    """The moment tracking started. Anything that happened before it is history, not news."""
    b = db.kv_get(conn, "baseline_at")
    if not b:
        b = iso(now)
        db.kv_set(conn, "baseline_at", b)
    return parse_ts(b)


def record(conn, events: list[Event], now: datetime) -> int:
    """Store derived events. Only events after the baseline are queued for notification."""
    baseline = ensure_baseline(conn, now)
    stamp = iso(now)
    new = 0
    for ev in events:
        notify = ev.notify and parse_ts(ev.at) >= baseline
        if db.insert_event(conn, ev, notify, stamp):
            new += 1
    conn.commit()
    return new


def sync(conn, me: str, now: datetime, cfg: dict = DEFAULTS, graphql=gh.graphql,
         days: int = 90) -> dict:
    """Pull every issue/PR I'm involved in (read-only), store snapshots, record new events."""
    ensure_baseline(conn, now)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    q = f"involves:{me} updated:>={since} sort:updated-desc"
    try:
        data = graphql(SEARCH_QUERY, q=q)
    except gh.GhError as e:
        # Check results make the query heavier (GitHub may answer 502) and some tokens can't
        # read them. Everything else still syncs; CI is picked up on a later run.
        if "rate limit" in str(e).lower():
            raise
        print(f"(CI results skipped this run: {str(e)[:120]})")
        data = graphql(SEARCH_QUERY_NO_CHECKS, q=q)
    nodes = [n for n in data["search"]["nodes"] if n and n.get("__typename") in ("Issue", "PullRequest")]
    items = [normalize(n, me) for n in nodes]
    closed = pr_closed_issues(items, me)
    overrides = {r["key"]: r["override"] for r in db.items(conn)}
    stamp = iso(now)
    counts: dict[str, int] = {}
    events: list[Event] = []
    for it in items:
        stage = derive_stage(it, me, closed)
        db.upsert_item(conn, it, stage, stamp)
        counts[stage] = counts.get(stage, 0) + 1
        events += derive(it, me, cfg, closed, overrides.get(it["key"]))
    record(conn, events, now)
    db.kv_set(conn, "last_sync", stamp)
    return counts
