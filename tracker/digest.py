"""Turn alerts, stage counts and suggestions into short messages (WhatsApp-friendly)."""
from __future__ import annotations

import re
from datetime import datetime

from .events import BY_ACTOR, KINDS
from .rules import Alert
from .stages import STAGE_ORDER
from .util import ago, parse_ts

CHUNK = 1500  # Twilio's WhatsApp body limit is 1600 chars; stay under it.
HIDDEN_STAGES = {"closed", "has_pr"}
GH = "https://github.com"

# Messages carry links as [label](url). Telegram turns them into tappable links; plain channels
# (console, WhatsApp) get "label: url" via render_plain.
LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
GOOD_FIRST = "issues?q=is%3Aopen+is%3Aissue+no%3Aassignee+label%3A%22good+first+issue%22"


def link(label: str, url: str | None) -> str:
    return f"[{label}]({url})" if url else label


def user_link(login: str | None) -> str:
    return link(login, f"{GH}/{login}") if login else ""


def render_plain(text: str) -> str:
    return LINK_RE.sub(lambda m: f"{m.group(1)}: {m.group(2)}", text)


def _item_label(url: str, number) -> str:
    return f"{'PR' if '/pull/' in (url or '') else 'Issue'} #{number}"


def _links_line(parts: list[str]) -> str:
    return "🔗 " + " · ".join(p for p in parts if p)


def effective_stage(row) -> str:
    return row["override"] or row["stage"]


def flight_line(rows) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        s = effective_stage(r)
        if s not in HIDDEN_STAGES:
            counts[s] = counts.get(s, 0) + 1
    parts = [f"{counts[s]} {s}" for s in STAGE_ORDER if s in counts]
    return ", ".join(parts)


def _action_lines(actions: list[Alert], limit: int) -> list[str]:
    lines = []
    for i, a in enumerate(actions[:limit], 1):
        lines.append(f"{i}. {link(a.item_key, a.url)}: {a.message}")
    if len(actions) > limit:
        lines.append(f"...and {len(actions) - limit} more (run `digest`)")
    return lines


def build(actions: list[Alert], rows, suggestions: list[dict], now: datetime,
          cfg: dict, extras: list[str] = ()) -> str:
    out = [f"*Contrib digest · {now.astimezone().strftime('%a %d %b')}*"]
    out += list(extras)
    if not rows:
        out.append("Nothing tracked yet. Pick an issue below, comment to claim it, then run `sync`.")
    elif actions:
        out.append(f"*Do today ({len(actions)})*")
        out += _action_lines(actions, cfg["digest"]["max_actions"])
    else:
        out.append("Nothing needs action. Pick up a new issue.")
    flight = flight_line(rows)
    if flight:
        out.append(f"*In flight:* {flight}")
    if suggestions:
        out.append("*Try next*")
        for s in suggestions[: cfg["digest"]["max_suggestions"]]:
            out.append(
                f"- {link(s['key'], s['url'])} {s['title'][:60]} "
                f"({s['comments']} comments, {ago(parse_ts(s['updated_at']), now)} ago)"
            )
    return "\n".join(out)


def _block(icon: str, head: str, line2: str, meta: str, next_step: str, links: list[str]) -> str:
    lines = [f"{icon} *{head}*", line2]
    if meta:
        lines.append(meta)
    if next_step:
        lines.append(f"➡️ {next_step}")
    lines.append(_links_line(links))
    return "\n".join(lines)


def _event_line2(e) -> str:
    title = (e["title"] or "")[:70]
    if e["number"] is None:  # forks have no number
        return title
    return f"{e['repo']} #{e['number']} · {title}"


def _event_links(e) -> list[str]:
    """Item, the exact comment/review, related issues and the repo, most specific first."""
    repo_url = f"{GH}/{e['repo']}"
    item = link(_item_label(e["url"], e["number"]), e["url"])
    kind, specific = e["kind"], e["link"] if "link" in e.keys() else ""
    parts: list[str] = []
    if kind == "CI_FAILED":
        parts += [link("Failed check", specific), item, link("All checks", f"{e['url']}/checks")]
    elif kind == "BOT_COMMENT":
        parts += [link("Comment", specific), item]
    elif kind == "NEW_REPLY":
        parts += [link("Comment", specific), item]
    elif kind == "CLAIMED":
        parts += [link("Your comment", specific), item]
    elif kind in ("CHANGES_REQUESTED", "APPROVED"):
        parts += [link("Review", specific), item]
        if kind == "CHANGES_REQUESTED":
            parts.append(link("Files", f"{e['url']}/files"))
    elif kind == "PR_OPENED":
        parts += [item, link("Files", f"{e['url']}/files")]
        for n in re.findall(r"#(\d+)", e["detail"] or ""):
            parts.append(link(f"Issue #{n}", f"{repo_url}/issues/{n}"))
    else:
        parts.append(item)
    if kind in ("MERGED", "CLAIM_LOST", "UNASSIGNED", "ISSUE_CLOSED", "PR_CLOSED", "NEW_STARTER"):
        parts.append(link("Good first issues", f"{repo_url}/{GOOD_FIRST}"))
    parts.append(link("Repo", repo_url))
    return parts


def _reminder_links(a: Alert) -> list[str]:
    if a.item_key.startswith("fork:"):
        upstream = a.title.removeprefix("Fork of ").strip()
        return [link("Your fork", a.url), link("Upstream", f"{GH}/{upstream}" if upstream else "")]
    repo, _, number = a.item_key.rpartition("#")
    parts = [link(_item_label(a.url, number), a.url)]
    if a.kind in ("changes_idle", "merge_conflict"):
        parts.append(link("Files", f"{a.url}/files"))
    if a.kind == "claim_stale" and a.nth >= 3:
        parts.append(link("Good first issues", f"{GH}/{repo}/{GOOD_FIRST}"))
    parts.append(link("Repo", f"{GH}/{repo}"))
    return parts


def updates_message(events, reminders: list[Alert], now: datetime, extras: list[str] = (),
                    max_reminders: int = 3, limit: int = 15) -> str:
    """One structured message for everything new since the last run.

    `events` are rows from the events table (newest last); `reminders` are due follow-ups.
    Several new replies on the same item collapse into one block. Every block ends with a
    links line: the exact comment or review, the issue/PR, related issues and the repo.
    """
    blocks: list[str] = []
    replies: dict[str, list] = {}
    order: list[tuple[str, object]] = []
    for e in events:
        if e["kind"] in ("NEW_REPLY", "BOT_COMMENT"):
            group_key = (e["kind"], e["item_key"])
            if group_key not in replies:
                replies[group_key] = []
                order.append(("replies", group_key))
            replies[group_key].append(e)
        else:
            order.append(("event", e))
    for typ, x in order:
        if typ == "replies":
            group = replies[x]
            last = group[-1]
            if last["kind"] == "BOT_COMMENT":
                icon = "🤖"
                head = "Bot comment" if len(group) == 1 else f"{len(group)} bot comments"
                who = ", ".join(dict.fromkeys(g["actor"] for g in group))
            else:
                icon = "💬"
                head = "New reply" if len(group) == 1 else f"{len(group)} new replies"
                who = user_link(last["actor"]) + (" (maintainer)" if last["detail"] == "maintainer" else "")
                who = who if len(group) == 1 else f"latest from {who}"
            meta = f"{'from ' if len(group) == 1 or last['kind'] == 'BOT_COMMENT' else ''}{who} · {ago(parse_ts(last['at']), now)} ago"
            blocks.append(_block(icon, head, _event_line2(last), meta, last["next_step"],
                                 _event_links(last)))
            continue
        e = x
        icon, head, _ = KINDS[e["kind"]]
        meta = [e["detail"]] if e["detail"] else []
        if e["kind"] in BY_ACTOR and e["actor"]:
            meta.append(f"by {user_link(e['actor'])}")
        if e["kind"] == "CLAIM_LOST" and e["actor"]:
            meta = [f"Given to {user_link(e['actor'])}"]
        meta.append(f"{ago(parse_ts(e['at']), now)} ago")
        blocks.append(_block(icon, head, _event_line2(e), " · ".join(meta), e["next_step"],
                             _event_links(e)))
    for a in reminders:
        head = f"Reminder {a.nth}/{max_reminders}" if a.nth else "Heads up"
        line2 = a.title[:70] if a.item_key.startswith("fork:") else f"{a.item_key} · {a.title[:60]}"
        nxt = f"Draft reply: python -m tracker nudge {a.item_key}" if a.draft else ""
        blocks.append(_block("⏰", head, line2, a.message, nxt, _reminder_links(a)))

    out = [f"*GitHub update · {now.astimezone().strftime('%a %d %b, %H:%M')}*"]
    out += list(extras)
    shown = blocks[:limit]
    out.append("\n\n".join(shown))
    if len(blocks) > limit:
        out.append(f"...and {len(blocks) - limit} more. See the sheet or run `history`.")
    return "\n\n".join(out)


def chunks(text: str, limit: int = CHUNK) -> list[str]:
    """Split on line boundaries so each message fits the channel body limit."""
    parts, cur = [], ""
    for line in text.split("\n"):
        line = line[:limit]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts
