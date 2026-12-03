"""Build spreadsheet tabs from the local DB and push them to a Google Sheet.

The sheet is written by a small Apps Script web app (sheets/Code.gs) that you deploy from the
sheet itself. Every run rewrites the tabs in full, so the sheet always mirrors the DB. The one
thing you type in the sheet, the "My notes" column, is kept across rewrites (matched by Key).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta

from .digest import effective_stage
from .events import KINDS
from .rules import Alert
from .stages import MAINTAINER, STAGE_ORDER
from .util import fmt_when, parse_ts


class SheetError(RuntimeError):
    pass


ITEM_HEADER = ["Key", "Org", "Repo", "#", "Type", "Title", "Status", "Claimed", "Assigned", "PR",
               "Last reply", "My last action", "Next action", "Due", "Days idle", "Link",
               "History", "My notes"]
EVENT_HEADER = ["When", "Event", "Repo", "#", "Title", "Who", "Details", "Next step", "Link"]
FORK_HEADER = ["Fork", "Upstream", "Forked on", "Status", "Branches", "Last push", "Link"]
ORG_HEADER = ["Org", "Tracked items", "Issues claimed", "PRs opened", "PRs merged", "Open PRs",
              "Last activity"]

STARTER_HEADER = ["Repo", "#", "Title", "Labels", "Comments", "Opened", "First seen", "Link"]

MY_KINDS = {"CLAIMED", "COMMENTED", "PUSHED", "PR_OPENED"}


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return v
    s = str(v)
    # Sheets would treat these as formulas; a leading apostrophe forces plain text.
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def _table(header: list[str], rows: list[list]) -> list[list]:
    out = [list(header)]
    for r in rows:
        r = [_cell(c) for c in r][: len(header)]
        out.append(r + [""] * (len(header) - len(r)))
    return out


def _label(kind: str) -> str:
    return KINDS[kind][1] if kind in KINDS else kind


def _plus(at: str | None, days: int) -> str:
    return fmt_when(parse_ts(at) + timedelta(days=days))[:10] if at else ""


def _default_next(stage: str, item: dict, claimed: str | None, assigned: str | None, th: dict):
    if stage == "claimed":
        return "Wait for a reply, then nudge", _plus(claimed, th["claim_no_response_days"])
    if stage == "assigned":
        return "Open a PR", _plus(assigned or item["created_at"], th["assigned_no_pr_days"])
    if stage == "pr_open":
        return "Wait for review", _plus(item["created_at"], th["pr_no_review_days"])
    return {
        "changes_requested": ("Push the requested changes", ""),
        "approved": ("Wait for merge", ""),
        "merged": ("Done. Pick your next issue", ""),
        "has_pr": ("Track the linked PR", ""),
    }.get(stage, ("", ""))


def item_rows(rows, events_by_item: dict, alerts_by_item: dict, me: str, cfg: dict,
              now: datetime) -> list[list]:
    th = cfg["thresholds"]
    keep = cfg["sheet"]["history_items"]
    items = {r["key"]: json.loads(r["data"]) for r in rows}
    pr_links: dict[str, list[str]] = defaultdict(list)
    for it in items.values():
        if it["kind"] == "pr" and it["author"].lower() == me.lower():
            for k in it["closes"]:
                pr_links[k].append(f"#{it['number']} ({it['state'].lower()})")
    order = {s: i for i, s in enumerate(STAGE_ORDER)}
    out = []
    for r in sorted(rows, key=lambda r: (order.get(effective_stage(r), 99), r["key"])):
        it = items[r["key"]]
        stage = effective_stage(r)
        evs = events_by_item.get(r["key"], [])  # oldest first
        claimed = next((e["at"] for e in evs if e["kind"] == "CLAIMED"), None)
        assigned = next((e["at"] for e in reversed(evs) if e["kind"] == "ASSIGNED"), None)
        if it["kind"] == "pr":
            pr_cell = f"opened {fmt_when(it['created_at'])}"
        else:
            pr_cell = ", ".join(pr_links.get(r["key"], []))
        others = [e for e in it["events"] if e["author"].lower() != me.lower() and not e["bot"]]
        last_reply = ""
        if others:
            o = others[-1]
            tag = " (maintainer)" if o["assoc"] in MAINTAINER else ""
            last_reply = f"{o['author']}{tag} {fmt_when(o['at'])}"
        mine = [e for e in evs if e["kind"] in MY_KINDS]
        my_last = f"{_label(mine[-1]['kind'])} {fmt_when(mine[-1]['at'])}" if mine else ""
        alert: Alert | None = alerts_by_item.get(r["key"])
        if alert:
            next_action, due_on = alert.message, "now"
        else:
            next_action, due_on = _default_next(stage, it, claimed, assigned, th)
        latest = max([e["at"] for e in evs] + [it["updated_at"]])
        history = "\n".join(f"{fmt_when(e['at'])[:10]} {_label(e['kind'])}" for e in evs[-keep:])
        org, repo = it["repo"].split("/", 1)
        out.append([
            r["key"], org, repo, it["number"], "PR" if it["kind"] == "pr" else "Issue",
            it["title"], stage, fmt_when(claimed), fmt_when(assigned), pr_cell, last_reply,
            my_last, next_action, due_on, (now - parse_ts(latest)).days, it["url"], history,
            r["note"] or "",
        ])
    return out


def event_rows(events) -> list[list]:
    return [[fmt_when(e["at"]), _label(e["kind"]), e["repo"], e["number"] if e["number"] else "",
             e["title"], e["actor"], e["detail"], e["next_step"], e["url"]] for e in events]


def fork_rows(forks: list[dict]) -> list[list]:
    return [[f["name"], f["parent"], fmt_when(f["created_at"]), f["status"], f["branches"],
             fmt_when(f["pushed_at"]), f["url"]] for f in forks]


def org_rows(rows, all_events, me: str) -> list[list]:
    stats: dict[str, dict] = defaultdict(lambda: {"items": 0, "claimed": 0, "opened": 0,
                                                   "merged": 0, "open": 0, "last": ""})
    for r in rows:
        it = json.loads(r["data"])
        s = stats[it["repo"].split("/")[0]]
        s["items"] += 1
        if it["kind"] == "pr" and it["author"].lower() == me.lower():
            s["opened"] += 1
            s["merged"] += it["state"] == "MERGED"
            s["open"] += it["state"] == "OPEN"
    for e in all_events:
        if e["item_key"].startswith("fork:"):
            continue
        s = stats[e["repo"].split("/")[0]]
        s["claimed"] += e["kind"] == "CLAIMED"
        s["last"] = max(s["last"], e["at"])
    ranked = sorted(stats.items(), key=lambda kv: (-kv[1]["merged"], -kv[1]["opened"], kv[0]))
    return [[org, s["items"], s["claimed"], s["opened"], s["merged"], s["open"], fmt_when(s["last"])]
            for org, s in ranked]


def starter_rows(starters) -> list[list]:
    return [[s["repo"], s["number"], s["title"], ", ".join(json.loads(s["labels"] or "[]")),
             s["comments"], fmt_when(s["created_at"]), fmt_when(s["first_seen"]), s["url"]]
            for s in starters]


def build_tabs(rows, events_desc, forks: list[dict], alerts: list[Alert], me: str, cfg: dict,
               now: datetime, starters=()) -> dict[str, list[list]]:
    """`events_desc` is newest first (as stored queries return them)."""
    by_item: dict[str, list] = defaultdict(list)
    for e in reversed(events_desc):
        by_item[e["item_key"]].append(e)
    alerts_by_item = {a.item_key: a for a in alerts}
    return {
        "Items": _table(ITEM_HEADER, item_rows(rows, by_item, alerts_by_item, me, cfg, now)),
        "Events": _table(EVENT_HEADER, event_rows(events_desc[: cfg["sheet"]["events_rows"]])),
        "Forks": _table(FORK_HEADER, fork_rows(forks)),
        "Orgs": _table(ORG_HEADER, org_rows(rows, events_desc, me)),
        "Starter issues": _table(STARTER_HEADER, starter_rows(starters)),
    }


def _post(url: str, body: bytes) -> dict:
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        # Apps Script answers with a 302 to the result; urllib follows it with a GET, as intended.
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise SheetError(f"HTTP {e.code} from the sheet web app") from None
    except urllib.error.URLError as e:
        raise SheetError(f"network error: {e.reason}") from None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise SheetError("sheet web app did not return JSON. Check it is deployed with "
                         "'Who has access: Anyone' and that the URL ends in /exec") from None


def push(tabs: dict[str, list[list]], url: str, secret: str, post=_post) -> None:
    body = json.dumps({"secret": secret, "key_col": "Key", "notes_col": "My notes",
                       "tabs": tabs}).encode("utf-8")
    res = post(url, body)
    if not res.get("ok"):
        raise SheetError(res.get("error") or "sheet update failed")
