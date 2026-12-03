"""Find open, unassigned, unlinked issues in watched repos."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from . import gh
from .util import parse_ts


def build_query(repo: str, labels: list[str], since: str) -> str:
    label_q = ",".join(f'"{l}"' for l in labels)
    return (
        f"repo:{repo} is:issue is:open no:assignee -linked:pr "
        f"label:{label_q} updated:>={since}"
    )


def find(repos: list[str], cfg: dict, now: datetime, search=gh.search_issues,
         sleep=time.sleep, skip_keys: set[str] = frozenset()) -> list[dict]:
    fc = cfg["finder"]
    since = (now - timedelta(days=fc["max_age_days"])).strftime("%Y-%m-%d")
    out: list[dict] = []
    for i, repo in enumerate(repos):
        if i:
            sleep(2.2)  # search API allows 30 requests/minute
        raw = search(build_query(repo, fc["labels"], since), per_page=30)
        rows = []
        for it in raw:
            key = f'{repo}#{it["number"]}'
            if key in skip_keys or "pull_request" in it:
                continue
            rows.append({
                "key": key, "repo": repo, "number": it["number"], "title": it["title"],
                "url": it["html_url"], "comments": it["comments"],
                "updated_at": it["updated_at"],
                "labels": [l["name"] for l in it.get("labels", [])],
            })
        # Untouched and recently active threads first; long threads usually mean claimed/complex.
        rows.sort(key=lambda r: (r["comments"] > 5, -parse_ts(r["updated_at"]).timestamp()))
        out.extend(rows[: fc["per_repo"]])
    return out
