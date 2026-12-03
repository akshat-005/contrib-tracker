"""Derive contribution events (claimed, assigned, PR opened, replies, merged...) from a snapshot.

Events are re-derived from scratch on every sync. Each one has a stable dedupe key built from
GitHub's own timestamps, so storing them with INSERT OR IGNORE yields exactly the new ones, and
the stored rows double as your history of past actions.
"""
from __future__ import annotations

from dataclasses import dataclass

from .stages import MAINTAINER
from .util import due

# kind: (icon, headline, send a notification?)
KINDS = {
    "CLAIMED": ("📝", "You applied for this issue", True),
    "ASSIGNED": ("✅", "Assigned to you", True),
    "UNASSIGNED": ("⚠️", "You were unassigned", True),
    "CLAIM_LOST": ("❌", "Assigned to someone else", True),
    "PR_OPENED": ("🚀", "PR opened", True),
    "NEW_REPLY": ("💬", "New reply", True),
    "CHANGES_REQUESTED": ("🛠️", "Changes requested", True),
    "APPROVED": ("👍", "PR approved", True),
    "MERGED": ("🎉", "PR merged", True),
    "PR_CLOSED": ("🚫", "PR closed without merge", True),
    "ISSUE_CLOSED": ("📕", "Issue closed", True),
    "PUSHED": ("⬆️", "You pushed commits", False),
    "COMMENTED": ("🗨️", "You commented", False),
    "FORKED": ("🍴", "You forked a repo", False),
    "NEW_STARTER": ("🆕", "New starter issue", True),
    "CI_FAILED": ("❌", "CI failed on your PR", True),
    "BOT_COMMENT": ("🤖", "Bot comment", True),
}

# Kinds that can only happen once per item: dedupe on the item, not the timestamp, so an
# old comment scrolling out of the fetched window can never re-trigger them.
ONCE_PER_ITEM = {"CLAIMED", "PR_OPENED", "MERGED", "PR_CLOSED", "FORKED"}

# Kinds whose actor is someone else and worth naming ("by alice").
BY_ACTOR = {"ASSIGNED", "UNASSIGNED", "CHANGES_REQUESTED", "APPROVED"}


@dataclass
class Event:
    kind: str
    item_key: str
    repo: str
    number: int | None
    title: str
    url: str
    at: str
    actor: str = ""
    detail: str = ""
    next_step: str = ""
    link: str = ""  # the exact comment/review this event is about, when there is one
    ref: str = ""  # commit the event belongs to (CI): one alert per commit

    @property
    def dedupe(self) -> str:
        if self.ref:
            return f"ev:{self.kind}:{self.item_key}:{self.ref}"
        if self.kind in ONCE_PER_ITEM:
            return f"ev:{self.kind}:{self.item_key}"
        return f"ev:{self.kind}:{self.item_key}:{self.at}:{self.actor}"

    @property
    def notify(self) -> bool:
        return KINDS[self.kind][2]


def _me(login: str | None, me: str) -> bool:
    return (login or "").lower() == me.lower()


def derive(item: dict, me: str, cfg: dict, closed_by_my_prs: set[str],
           override: str | None = None) -> list[Event]:
    th = cfg["thresholds"]
    key = item["key"]
    out: list[Event] = []

    def add(kind: str, at: str | None, actor: str = "", detail: str = "", next_step: str = "",
            link: str = "") -> None:
        if at:
            out.append(Event(kind, key, item["repo"], item["number"], item["title"],
                             item["url"], at, actor or "", detail, next_step, link or ""))

    mine = _me(item["author"], me)
    is_issue = item["kind"] == "issue"
    my_comments = [e for e in item["events"] if _me(e["author"], me) and e["type"] == "comment"]

    # My own comments: the first claim becomes CLAIMED, the rest are history.
    claim = next((e for e in my_comments if e["claim"]), None)
    if claim is None and override == "claimed" and my_comments:
        claim = my_comments[0]  # regex missed it; you told us with `stage KEY claimed`
    claim_at = claim["at"] if (claim and is_issue) else None
    for e in my_comments:
        if claim_at and e is claim:
            add("CLAIMED", e["at"], me, "You asked to work on it",
                f"If no reply by {due(e['at'], th['claim_no_response_days'])}, nudge once",
                e.get("url"))
        else:
            add("COMMENTED", e["at"], me, link=e.get("url"))

    assigned_ever = False
    for a in item.get("assign_events", []):
        if _me(a["login"], me):
            if a["type"] == "assigned":
                assigned_ever = True
                add("ASSIGNED", a["at"], a.get("by"), "",
                    f"Open a PR by {due(a['at'], th['assigned_no_pr_days'])}")
            else:
                add("UNASSIGNED", a["at"], a.get("by"), "",
                    "Ask the maintainer why, or pick another issue")
        elif a["type"] == "assigned" and claim_at and a["at"] > claim_at:
            add("CLAIM_LOST", a["at"], a["login"], f"Given to {a['login']}",
                "Move on: run `find` for another issue")

    if item["kind"] == "pr" and mine:
        refs = ", ".join("#" + k.rsplit("#", 1)[1] for k in item["closes"])
        add("PR_OPENED", item["created_at"], me, f"Fixes {refs}" if refs else "",
            f"Wait for review; ping if silent by {due(item['created_at'], th['pr_no_review_days'])}")
        if item["last_commit_at"] and item["last_commit_at"] > item["created_at"]:
            add("PUSHED", item["last_commit_at"], me)
        for e in item["events"]:
            if e["type"] != "review" or e["bot"] or _me(e["author"], me):
                continue
            if e["state"] == "CHANGES_REQUESTED":
                add("CHANGES_REQUESTED", e["at"], e["author"], "",
                    f"Push fixes by {due(e['at'], th['changes_idle_days'])}", e.get("url"))
            elif e["state"] == "APPROVED":
                add("APPROVED", e["at"], e["author"], "", "Wait for merge, nothing to do",
                    e.get("url"))
        ci = item.get("ci") or {}
        if item["state"] == "OPEN" and ci.get("failed"):
            failed = ci["failed"]
            names = ", ".join(c["name"] for c in failed[:3])
            if len(failed) > 3:
                names += f" +{len(failed) - 3} more"
            at = max((c["at"] for c in failed if c["at"]), default=item["updated_at"])
            out.append(Event("CI_FAILED", key, item["repo"], item["number"], item["title"],
                             item["url"], at, "", names, "Open the failed check, fix and push",
                             failed[0]["url"], ci.get("sha") or at))
        if item["state"] == "MERGED":
            add("MERGED", item.get("merged_at") or item["updated_at"], "", "",
                "Thank the reviewers, then pick your next issue here")
        elif item["state"] == "CLOSED":
            add("PR_CLOSED", item.get("closed_at") or item["updated_at"], "", "",
                "Read why, and ask what would make it mergeable")

    if is_issue and item["state"] == "CLOSED" and (claim_at or assigned_ever or mine):
        by_me = key in closed_by_my_prs
        add("ISSUE_CLOSED", item.get("closed_at") or item["updated_at"], "",
            "Closed by your PR" if by_me else "",
            "Nice work" if by_me else "Pick another issue")

    # Replies from other people after I got involved. On threads I only follow, maintainers only.
    my_times = [e["at"] for e in item["events"] if _me(e["author"], me)]
    if mine:
        my_times.append(item["created_at"])
    first_me = min(my_times) if my_times else None
    involved = mine or claim_at is not None or assigned_ever
    if first_me:
        for e in item["events"]:
            if _me(e["author"], me) or e["at"] <= first_me:
                continue
            if e["bot"]:
                if involved:  # bots only on your own, claimed or assigned items
                    add("BOT_COMMENT", e["at"], e["author"], "", "Check whether it needs action",
                        e.get("url"))
                continue
            if e["type"] == "review" and e["state"] in ("CHANGES_REQUESTED", "APPROVED"):
                continue  # already its own event
            maint = e["assoc"] in MAINTAINER
            if not involved and not maint:
                continue
            add("NEW_REPLY", e["at"], e["author"], "maintainer" if maint else "", "Reply today",
                e.get("url"))
    return out
