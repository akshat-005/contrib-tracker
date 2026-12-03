"""Stale/needs-action rules. Pure functions over normalized item dicts: no I/O, easy to test.

Follow-up reminders repeat: the 1st fires after the threshold, the 2nd after twice the threshold,
and so on up to `max_reminders`, with the wording escalating each time. The reminder number is part
of the dedupe key, so each one is sent once.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .stages import MAINTAINER, derive_stage
from .util import ago, parse_ts

KIND_ORDER = [
    "reply_needed", "ci_failed", "changes_idle", "merge_conflict", "claim_lost",
    "assigned_no_pr", "claim_stale", "pr_no_review", "fork_idle",
]

# Escalating follow-up wording: index 0 = 1st reminder, 1 = 2nd, 2 = 3rd (last).
ESCALATE = {
    "claim_stale": [
        "No reply to your claim in {d}d. Nudge once.",
        "Still no reply after {d}d. 2nd nudge, or ask in the project chat.",
        "No reply after {d}d. Move on and pick another issue.",
    ],
    "assigned_no_pr": [
        "Assigned {d}d ago, no PR yet. Post a short progress update.",
        "Assigned {d}d ago, still no PR. Open a draft PR to show progress.",
        "Assigned {d}d ago with no PR. Finish it this week or hand it back.",
    ],
    "pr_no_review": [
        "No review after {d}d. Gentle ping.",
        "Still no review after {d}d. Ask in the project chat.",
        "No review after {d}d. Leave it open and work on something else meanwhile.",
    ],
    "changes_idle": [
        "Changes requested {d}d ago, no push yet.",
        "Changes requested {d}d ago. Push, or reply with your plan.",
        "Changes requested {d}d ago. The PR may get closed soon.",
    ],
    "fork_idle": [
        "Forked {d}d ago, no branch or PR yet. Create a branch and start.",
        "Forked {d}d ago, still untouched. Work on it, or delete the fork.",
        "Forked {d}d ago and unused. Delete it to keep your profile clean.",
    ],
}

DRAFTS = {
    "claim_stale": (
        "Hi! Just checking whether this issue is still available. I'm happy to take it "
        "and can start right away. If it's already being handled, no problem, I'll pick "
        "something else. Thanks!"
    ),
    "assigned_no_pr": (
        "Quick update: I'm still working on this and plan to open a PR soon. "
        "Let me know if the scope has changed."
    ),
    "pr_no_review": (
        "Hi! Gentle ping on this PR whenever you have time. Happy to adjust anything "
        "that needs changing. Thanks!"
    ),
    "changes_idle": (
        "Thanks for the review! I'm working through the requested changes and will "
        "push an update shortly."
    ),
}


@dataclass
class Alert:
    kind: str
    severity: int  # 3 = act today, 2 = nudge due, 1 = info
    item_key: str
    title: str
    url: str
    message: str
    anchor: str  # timestamp of the triggering event, used for dedupe
    draft: str = ""
    nth: int = 0  # reminder number for repeating follow-ups (0 = one-shot alert)

    @property
    def dedupe(self) -> str:
        return f"{self.kind}:{self.item_key}:{self.anchor}:{self.nth}"


def elapsed_days(since: str, now: datetime) -> float:
    return (now - parse_ts(since)).total_seconds() / 86400


def reminder(kind: str, days: float, threshold: float, cap: int) -> tuple[int, str] | None:
    """Which reminder is due (1..cap) after `days`, and its wording. None if not due yet."""
    nth = int(min(days // max(threshold, 0.25), cap))
    if nth < 1:
        return None
    lines = ESCALATE[kind]
    return nth, lines[min(nth, len(lines)) - 1].format(d=f"{int(days * 2) / 2:g}")


def _is_me(login: str, me: str) -> bool:
    return login.lower() == me.lower()


def _my_last_activity(item: dict, me: str) -> datetime | None:
    times = [parse_ts(e["at"]) for e in item["events"] if _is_me(e["author"], me)]
    if _is_me(item["author"], me):
        times.append(parse_ts(item["created_at"]))
        if item["kind"] == "pr" and item["last_commit_at"]:
            times.append(parse_ts(item["last_commit_at"]))
    return max(times) if times else None


def _humans_after(item: dict, me: str, after: datetime | None, maintainers_only: bool) -> list[dict]:
    out = []
    for e in item["events"]:
        if _is_me(e["author"], me) or e["bot"]:
            continue
        if after is not None and parse_ts(e["at"]) <= after:
            continue
        if maintainers_only and e["assoc"] not in MAINTAINER:
            continue
        out.append(e)
    return out


def evaluate(item: dict, me: str, cfg: dict, now: datetime, closed_by_my_prs: set[str]) -> list[Alert]:
    if item["state"] != "OPEN":
        return []
    th = cfg["thresholds"]
    cap = th["max_reminders"]
    stage = item.get("override") or derive_stage(item, me, closed_by_my_prs)
    mine = _is_me(item["author"], me)
    assigned_me = any(_is_me(a, me) for a in item["assignees"])
    alerts: list[Alert] = []

    def add(kind: str, sev: int, msg: str, anchor: str, nth: int = 0) -> None:
        alerts.append(Alert(kind, sev, item["key"], item["title"], item["url"],
                            msg, anchor, DRAFTS.get(kind, ""), nth))

    def follow_up(kind: str, sev: int, since: str, threshold: float) -> None:
        due = reminder(kind, elapsed_days(since, now), threshold, cap)
        if due:
            add(kind, sev, due[1], since, due[0])

    # 1. Someone replied after my last activity.
    last_me = _my_last_activity(item, me)
    if last_me is not None:
        involved = mine or assigned_me or stage == "claimed"
        replies = _humans_after(item, me, last_me, maintainers_only=not involved)
        if replies:
            r = replies[-1]
            tag = " (maintainer)" if r["assoc"] in MAINTAINER else ""
            what = "reviewed" if r["type"] == "review" else "replied"
            add("reply_needed", 3, f'{r["author"]}{tag} {what} {ago(parse_ts(r["at"]), now)} ago', r["at"])

    if item["kind"] == "pr" and mine:
        # 2. Changes requested and I haven't pushed since.
        if item["review_decision"] == "CHANGES_REQUESTED":
            reqs = [e for e in item["events"] if e["type"] == "review" and e["state"] == "CHANGES_REQUESTED"]
            if reqs:
                t = parse_ts(reqs[-1]["at"])
                lc = parse_ts(item["last_commit_at"]) if item["last_commit_at"] else None
                if lc is None or lc < t:
                    follow_up("changes_idle", 3, reqs[-1]["at"], th["changes_idle_days"])
        ci = item.get("ci") or {}
        if ci.get("failed"):
            add("ci_failed", 3, f'CI failing: {ci["failed"][0]["name"]}', ci.get("sha") or item["updated_at"])
        # 3. Merge conflict.
        if item["mergeable"] == "CONFLICTING":
            add("merge_conflict", 3, "PR has merge conflicts. Rebase or merge the base branch.",
                item["updated_at"])
        # 4. Nobody has reviewed it yet.
        if not item["draft"] and not _humans_after(item, me, None, False):
            follow_up("pr_no_review", 2, item["created_at"], th["pr_no_review_days"])

    if item["kind"] == "issue":
        # 5. Assigned to me but no PR yet.
        if assigned_me and item["key"] not in closed_by_my_prs:
            since = item["assigned_at"].get(me.lower()) or item["created_at"]
            follow_up("assigned_no_pr", 2, since, th["assigned_no_pr_days"])
        # 6. I claimed it and heard nothing, or someone else got it.
        if stage == "claimed":
            claims = [e for e in item["events"] if e["claim"]]
            if not claims:  # stage set by hand: treat my first comment as the claim
                claims = [e for e in item["events"] if _is_me(e["author"], me)][:1]
            if claims:
                claim = claims[-1]
                others = [a for a in item["assignees"] if not _is_me(a, me)]
                if others:
                    add("claim_lost", 2, f"Assigned to {others[0]}. Find another issue.", ",".join(others))
                elif not _humans_after(item, me, parse_ts(claim["at"]), False):
                    follow_up("claim_stale", 2, claim["at"], th["claim_no_response_days"])
    return alerts


def _rank(a: Alert) -> tuple:
    return (-a.severity, KIND_ORDER.index(a.kind), a.anchor)


def collapse(alerts: list[Alert]) -> list[Alert]:
    """One alert per item (the most urgent), sorted most urgent first."""
    best: dict[str, Alert] = {}
    for a in alerts:
        cur = best.get(a.item_key)
        if cur is None or _rank(a) < _rank(cur):
            best[a.item_key] = a
    return sorted(best.values(), key=_rank)
