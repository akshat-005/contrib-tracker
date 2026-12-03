"""Rotating scan of watched repos for starter issues, with an alert when a new one appears.

Each run checks only the next few repos (`finder.scan_per_run`), so 20 repos are covered
about every 100 minutes while staying far below GitHub's search limits. The first scan of a
repo only records what is already open (no alerts); after that, every starter issue that
shows up is announced once. Issues that get assigned, linked to a PR or closed drop off the list.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from . import db, gh
from .events import Event
from .finder import build_query
from .util import ago, iso, parse_ts


def next_batch(repos: list[str], cursor: int, n: int) -> tuple[list[str], int]:
    if not repos:
        return [], 0
    n = min(n, len(repos))
    cursor %= len(repos)
    return [repos[(cursor + i) % len(repos)] for i in range(n)], (cursor + n) % len(repos)


def scan(conn, cfg: dict, now: datetime, skip_keys: set[str], search=gh.search_issues,
         sleep=time.sleep, log=print) -> list[Event]:
    fc = cfg["finder"]
    repos = db.repos(conn)
    batch, nxt = next_batch(repos, int(db.kv_get(conn, "scan_cursor") or 0), fc["scan_per_run"])
    since = (now - timedelta(days=fc["max_age_days"])).strftime("%Y-%m-%d")
    stamp = iso(now)
    found: list[Event] = []
    for i, repo in enumerate(batch):
        if i:
            sleep(10)  # GitHub's secondary (anti-burst) limit trips on closer search requests
        try:
            raw = search(build_query(repo, fc["labels"], since), per_page=50)
        except gh.GhError as e:
            if "rate limit" in str(e).lower():
                # Stop here; this repo is first in line next run.
                log(f"(scan paused at {repo}: GitHub rate limit, retrying next run)")
                nxt = repos.index(repo)
                break
            log(f"(scan of {repo} skipped: {str(e)[:120]})")
            continue
        first_scan = db.kv_get(conn, f"scanned:{repo}") is None
        seen: set[str] = set()
        for it in raw:
            if "pull_request" in it:
                continue
            key = f"{repo}#{it['number']}"
            seen.add(key)
            labels = [l["name"] for l in it.get("labels", [])]
            is_new = db.upsert_starter(conn, key, repo, it, labels, stamp)
            if is_new and not first_scan and key not in skip_keys:
                opened = ago(parse_ts(it["created_at"]), now)
                found.append(Event(
                    "NEW_STARTER", key, repo, it["number"], it["title"], it["html_url"], stamp,
                    (it.get("user") or {}).get("login", ""),
                    f"{', '.join(labels[:2])} · {it['comments']} comments · opened {opened} ago",
                    "Read the thread; if it fits, claim it today"))
        db.close_missing_starters(conn, repo, seen)
        db.kv_set(conn, f"scanned:{repo}", stamp)
    db.kv_set(conn, "scan_cursor", str(nxt))
    return found
