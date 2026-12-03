"""Normalize GitHub GraphQL nodes into flat dicts and derive a pipeline stage from them."""
from __future__ import annotations

import re

MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}

# Display order of stages in `list` and the digest summary line.
STAGE_ORDER = [
    "changes_requested", "pr_open", "approved", "assigned", "claimed",
    "following", "merged", "closed", "has_pr",
]

CLAIM_RE = re.compile(
    r"assign\w*\s+(this\s+|it\s+)?(to\s+)?me|please\s+assign|work(ing)?\s+on\s+(this|it)"
    r"|(take|pick)\s+(this|it)|(can|could|may)\s+i\s+(work|take|try|have|pick|fix)"
    r"|i.d\s+(like|love)\s+to\s+(work|take|try|fix|contribute|pick)"
    r"|i\s*(will|.ll)\s+(work|take|fix|handle|pick)|let\s+me\s+(work|take|try|fix|handle)"
    r"|interested\s+in\s+(working|fixing|taking|this)|i\s+want\s+to\s+(work|take|fix|contribute)",
    re.I,
)

SEARCH_FIELDS = """
  __typename
  ... on Issue {
    number title url state createdAt updatedAt closedAt
    repository { nameWithOwner }
    author { login __typename }
    assignees(first: 10) { nodes { login } }
    comments(last: 30) { nodes { author { login __typename } authorAssociation createdAt bodyText url } }
    timelineItems(last: 20, itemTypes: [ASSIGNED_EVENT, UNASSIGNED_EVENT]) {
      nodes {
        __typename
        ... on AssignedEvent { createdAt actor { login } assignee { ... on User { login } } }
        ... on UnassignedEvent { createdAt actor { login } assignee { ... on User { login } } }
      }
    }
  }
  ... on PullRequest {
    number title url state isDraft createdAt updatedAt closedAt mergedAt mergeable reviewDecision
    repository { nameWithOwner }
    author { login __typename }
    closingIssuesReferences(first: 5) { nodes { number repository { nameWithOwner } } }
    comments(last: 15) { nodes { author { login __typename } authorAssociation createdAt bodyText url } }
    reviews(last: 15) { nodes { author { login __typename } authorAssociation state submittedAt url } }
    commits(last: 1) { nodes { commit { committedDate oid statusCheckRollup { contexts(first: 40) { nodes {
      __typename
      ... on CheckRun { name conclusion completedAt detailsUrl }
      ... on StatusContext { context state createdAt targetUrl }
    } } } } } }
  }
"""

# CANCELLED and ACTION_REQUIRED (waiting for a maintainer to approve the run) are not failures.
FAILED_CHECKS = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE"}


def failed_checks(commit: dict) -> dict:
    """Failing CI checks on a PR's latest commit."""
    nodes = (((commit.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes")) or []
    failed = []
    for c in nodes:
        if not c:
            continue
        if c.get("__typename") == "StatusContext":
            if c.get("state") in ("FAILURE", "ERROR"):
                failed.append({"name": c.get("context") or "check", "url": c.get("targetUrl") or "",
                               "at": c.get("createdAt")})
        elif c.get("conclusion") in FAILED_CHECKS:
            failed.append({"name": c.get("name") or "check", "url": c.get("detailsUrl") or "",
                           "at": c.get("completedAt")})
    return {"sha": commit.get("oid") or "", "failed": failed}


SEARCH_QUERY = (
    "query($q: String!) { search(query: $q, type: ISSUE, first: 50) { nodes {"
    + SEARCH_FIELDS
    + "} } }"
)


SEARCH_QUERY_NO_CHECKS = SEARCH_QUERY[:SEARCH_QUERY.index(" statusCheckRollup")] + \
    SEARCH_QUERY[SEARCH_QUERY.index("} } }\n  }\n"):]


def _actor(node: dict | None) -> tuple[str, bool]:
    a = (node or {}).get("author") or {}
    login = a.get("login") or "ghost"
    return login, a.get("__typename") == "Bot" or login.endswith("[bot]")


def normalize(node: dict, me: str) -> dict:
    kind = "pr" if node["__typename"] == "PullRequest" else "issue"
    repo = node["repository"]["nameWithOwner"]
    author, _ = _actor(node)
    me_l = me.lower()

    events = []
    for c in (node.get("comments") or {}).get("nodes", []):
        if not c:
            continue
        login, bot = _actor(c)
        is_claim = login.lower() == me_l and bool(CLAIM_RE.search(c.get("bodyText") or ""))
        events.append({"type": "comment", "author": login, "bot": bot,
                       "assoc": c.get("authorAssociation"), "at": c["createdAt"],
                       "state": None, "claim": is_claim, "url": c.get("url") or ""})
    for r in (node.get("reviews") or {}).get("nodes", []):
        if not r or not r.get("submittedAt"):
            continue
        login, bot = _actor(r)
        events.append({"type": "review", "author": login, "bot": bot,
                       "assoc": r.get("authorAssociation"), "at": r["submittedAt"],
                       "state": r.get("state"), "claim": False, "url": r.get("url") or ""})
    events.sort(key=lambda e: e["at"])

    assigned_at, assign_events = {}, []
    for ev in (node.get("timelineItems") or {}).get("nodes", []):
        if not ev or not (ev.get("assignee") or {}).get("login"):
            continue
        login = ev["assignee"]["login"]
        typ = "unassigned" if ev.get("__typename") == "UnassignedEvent" else "assigned"
        assign_events.append({"login": login, "type": typ, "at": ev["createdAt"],
                              "by": (ev.get("actor") or {}).get("login") or ""})
        if typ == "assigned":
            assigned_at[login.lower()] = ev["createdAt"]
    assign_events.sort(key=lambda a: a["at"])

    commits = (node.get("commits") or {}).get("nodes", [])
    last_commit = commits[-1]["commit"]["committedDate"] if commits else None
    ci = failed_checks(commits[-1]["commit"]) if commits else {"sha": "", "failed": []}
    closes = [
        f'{n["repository"]["nameWithOwner"]}#{n["number"]}'
        for n in (node.get("closingIssuesReferences") or {}).get("nodes", [])
        if n
    ]
    return {
        "key": f'{repo}#{node["number"]}',
        "repo": repo,
        "number": node["number"],
        "kind": kind,
        "title": node["title"],
        "url": node["url"],
        "state": node["state"],  # OPEN | CLOSED | MERGED
        "draft": bool(node.get("isDraft")),
        "author": author,
        "assignees": [a["login"] for a in (node.get("assignees") or {}).get("nodes", []) if a],
        "assigned_at": assigned_at,
        "assign_events": assign_events,
        "created_at": node["createdAt"],
        "updated_at": node["updatedAt"],
        "closed_at": node.get("closedAt"),
        "merged_at": node.get("mergedAt"),
        "review_decision": node.get("reviewDecision"),
        "mergeable": node.get("mergeable"),
        "closes": closes,
        "last_commit_at": last_commit,
        "ci": ci,
        "events": events,
    }


def pr_closed_issues(items: list[dict], me: str) -> set[str]:
    """Issue keys that one of my open/merged PRs closes (so they are 'in progress')."""
    out: set[str] = set()
    for it in items:
        if it["kind"] == "pr" and it["author"].lower() == me.lower() and it["state"] in ("OPEN", "MERGED"):
            out.update(it["closes"])
    return out


def derive_stage(item: dict, me: str, closed_by_my_prs: set[str]) -> str:
    me_l = me.lower()
    mine = item["author"].lower() == me_l
    if item["kind"] == "pr":
        if item["state"] == "MERGED":
            return "merged"
        if item["state"] == "CLOSED":
            return "closed"
        if not mine:
            return "following"
        if item["draft"]:
            return "assigned"  # still being worked on
        rd = item["review_decision"]
        if rd == "CHANGES_REQUESTED":
            return "changes_requested"
        if rd == "APPROVED":
            return "approved"
        return "pr_open"
    if item["state"] == "CLOSED":
        return "closed"
    if me_l in [a.lower() for a in item["assignees"]]:
        return "has_pr" if item["key"] in closed_by_my_prs else "assigned"
    if any(e["claim"] for e in item["events"]):
        return "claimed"
    return "following"
