"""Builders for GraphQL-shaped nodes, so rules are tested offline against realistic input."""
from datetime import datetime, timezone

ME = "me-dev"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
REPO = "vacanza/holidays"


def day(n: int, hour: int = 12) -> str:
    """ISO timestamp n days after Dec 1 2026."""
    return f"2026-12-{n + 1:02d}T{hour:02d}:00:00Z"


def comment(login, at, assoc="NONE", body="", bot=False, url=""):
    return {"author": {"login": login, "__typename": "Bot" if bot else "User"},
            "authorAssociation": assoc, "createdAt": at, "bodyText": body, "url": url}


def review(login, at, state, assoc="MEMBER", url=""):
    return {"author": {"login": login, "__typename": "User"},
            "authorAssociation": assoc, "state": state, "submittedAt": at, "url": url}


def assign(login, at, by="maint", unassign=False):
    return {"__typename": "UnassignedEvent" if unassign else "AssignedEvent",
            "createdAt": at, "actor": {"login": by}, "assignee": {"login": login}}


def issue(number=1, author="reporter", state="OPEN", assignees=(), comments=(),
          assigned=None, timeline=(), created=day(0), updated=day(8), closed=None):
    events = [assign(l, t) for l, t in (assigned or {}).items()] + list(timeline)
    return {
        "__typename": "Issue", "number": number, "title": f"Issue {number}",
        "url": f"https://github.com/{REPO}/issues/{number}", "state": state,
        "createdAt": created, "updatedAt": updated, "closedAt": closed,
        "repository": {"nameWithOwner": REPO},
        "author": {"login": author, "__typename": "User"},
        "assignees": {"nodes": [{"login": a} for a in assignees]},
        "comments": {"nodes": list(comments)},
        "timelineItems": {"nodes": events},
    }


def pr(number=10, author=ME, state="OPEN", draft=False, decision=None, mergeable="MERGEABLE",
       comments=(), reviews=(), closes=(), last_commit=day(2), created=day(2), updated=day(8),
       merged=None, closed=None, checks=(), sha="abc123"):
    return {
        "__typename": "PullRequest", "number": number, "title": f"PR {number}",
        "url": f"https://github.com/{REPO}/pull/{number}", "state": state,
        "isDraft": draft, "createdAt": created, "updatedAt": updated,
        "mergedAt": merged, "closedAt": closed,
        "mergeable": mergeable, "reviewDecision": decision,
        "repository": {"nameWithOwner": REPO},
        "author": {"login": author, "__typename": "User"},
        "closingIssuesReferences": {"nodes": [
            {"number": n, "repository": {"nameWithOwner": REPO}} for n in closes]},
        "comments": {"nodes": list(comments)},
        "reviews": {"nodes": list(reviews)},
        "commits": {"nodes": [{"commit": {"committedDate": last_commit, "oid": sha,
                    "statusCheckRollup": {"contexts": {"nodes": list(checks)}} if checks else None}}]},
    }


def fork(name, parent, created, branches=1, pushed=None):
    return {"nameWithOwner": name, "url": f"https://github.com/{name}", "createdAt": created,
            "pushedAt": pushed or created, "defaultBranchRef": {"name": "main"},
            "parent": {"nameWithOwner": parent, "defaultBranchRef": {"name": "main"}},
            "refs": {"totalCount": branches}}


def check(name, conclusion, at=day(3)):
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion, "completedAt": at,
            "detailsUrl": f"https://github.com/o/r/runs/{name}"}
