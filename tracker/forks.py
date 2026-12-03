"""Track your forks and flag the ones you created but never acted on.

A fork counts as "acted on" when you opened a PR to its upstream, created a branch, or committed
to its default branch. `pushedAt` alone is not trusted: GitHub's "Sync fork" button bumps it.
Forks created before `forks.since` (default: your first run) are listed but never nagged about.
"""
from __future__ import annotations

from datetime import datetime

from . import db, gh
from .events import Event
from .rules import Alert, elapsed_days, reminder
from .util import iso, parse_ts

FORK_QUERY = """query($login: String!) { user(login: $login) { repositories(first: 100, isFork: true, ownerAffiliations: OWNER,
  orderBy: {field: CREATED_AT, direction: DESC}) { nodes {
    nameWithOwner url createdAt pushedAt
    defaultBranchRef { name }
    parent { nameWithOwner defaultBranchRef { name } }
    refs(refPrefix: "refs/heads/", first: 1) { totalCount }
} } } }"""

ACTED = {"pr_opened", "branch_created", "commits"}


def normalize_fork(n: dict) -> dict:
    parent = n.get("parent") or {}
    return {
        "name": n["nameWithOwner"],
        "url": n["url"],
        "created_at": n["createdAt"],
        "pushed_at": n.get("pushedAt"),
        "branch": (n.get("defaultBranchRef") or {}).get("name"),
        "parent": parent.get("nameWithOwner"),
        "parent_branch": (parent.get("defaultBranchRef") or {}).get("name"),
        "branches": (n.get("refs") or {}).get("totalCount", 0),
    }


def classify(fork: dict, my_pr_repos: set[str], since: datetime, now: datetime,
             idle_days: int, compare) -> str:
    if parse_ts(fork["created_at"]) < since:
        return "pre_existing"
    if fork["parent"] and fork["parent"] in my_pr_repos:
        return "pr_opened"
    if fork["branches"] > 1:
        return "branch_created"
    if elapsed_days(fork["created_at"], now) < idle_days:
        return "new"
    if fork["parent"] and fork["branch"] and fork["parent_branch"]:
        upstream_owner = fork["parent"].split("/")[0]
        my_owner = fork["name"].split("/")[0]
        ahead = compare(fork["parent"], f"{upstream_owner}:{fork['parent_branch']}",
                        f"{my_owner}:{fork['branch']}")
        if ahead:
            return "commits"
    return "idle"


def sync_forks(conn, me: str, cfg: dict, now: datetime, items: list[dict],
               graphql=gh.graphql, compare=gh.compare_ahead) -> list[dict]:
    data = graphql(FORK_QUERY, login=me)
    nodes = [n for n in ((data.get("user") or {}).get("repositories") or {}).get("nodes", []) if n]
    since = parse_ts(cfg["forks"]["since"] or db.kv_get(conn, "baseline_at") or iso(now))
    my_pr_repos = {it["repo"] for it in items
                   if it["kind"] == "pr" and it["author"].lower() == me.lower()}
    out = []
    for n in nodes:
        f = normalize_fork(n)
        f["status"] = classify(f, my_pr_repos, since, now, cfg["thresholds"]["fork_idle_days"], compare)
        db.upsert_fork(conn, f, iso(now))
        out.append(f)
    return out


def fork_events(forks: list[dict], me: str) -> list[Event]:
    return [
        Event("FORKED", f"fork:{f['name']}", f["name"], None, f"Fork of {f['parent']}", f["url"],
              f["created_at"], me, f"from {f['parent']}")
        for f in forks if f["status"] != "pre_existing"
    ]


def fork_alerts(forks: list[dict], cfg: dict, now: datetime) -> list[Alert]:
    th = cfg["thresholds"]
    out = []
    for f in forks:
        if f["status"] != "idle":
            continue
        due = reminder("fork_idle", elapsed_days(f["created_at"], now),
                       th["fork_idle_days"], th["max_reminders"])
        if due:
            out.append(Alert("fork_idle", 2, f"fork:{f['name']}", f"Fork of {f['parent']}",
                             f["url"], due[1], f["created_at"], "", due[0]))
    return out
