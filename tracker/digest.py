"""Turn alerts, stage counts and suggestions into short messages (WhatsApp-friendly)."""
from __future__ import annotations

from datetime import datetime

from .events import BY_ACTOR, KINDS
from .rules import Alert
from .stages import STAGE_ORDER
from .util import ago, parse_ts

CHUNK = 1500  # Twilio's WhatsApp body limit is 1600 chars; stay under it.
HIDDEN_STAGES = {"closed", "has_pr"}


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
        lines.append(f"{i}. {a.item_key}: {a.message}")
        lines.append(f"   {a.url}")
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
                f"- {s['key']} {s['title'][:60]} "
                f"({s['comments']} comments, {ago(parse_ts(s['updated_at']), now)} ago)"
            )
            out.append(f"  {s['url']}")
    return "\n".join(out)


def _block(icon: str, head: str, line2: str, meta: str, next_step: str, url: str) -> str:
    lines = [f"{icon} *{head}*", line2]
    if meta:
        lines.append(meta)
    if next_step:
        lines.append(f"➡️ {next_step}")
    lines.append(url)
    return "\n".join(lines)


def _event_line2(e) -> str:
    title = (e["title"] or "")[:70]
    if e["number"] is None:  # forks have no number
        return title
    return f"{e['repo']} #{e['number']} · {title}"


def updates_message(events, reminders: list[Alert], now: datetime, extras: list[str] = (),
                    max_reminders: int = 3, limit: int = 15) -> str:
    """One structured WhatsApp message for everything new since the last run.

    `events` are rows from the events table (newest last); `reminders` are due follow-ups.
    Several new replies on the same item collapse into one block.
    """
    blocks: list[str] = []
    replies: dict[str, list] = {}
    order: list[tuple[str, object]] = []
    for e in events:
        if e["kind"] == "NEW_REPLY":
            if e["item_key"] not in replies:
                replies[e["item_key"]] = []
                order.append(("replies", e["item_key"]))
            replies[e["item_key"]].append(e)
        else:
            order.append(("event", e))
    for typ, x in order:
        if typ == "replies":
            group = replies[x]
            last = group[-1]
            head = "New reply" if len(group) == 1 else f"{len(group)} new replies"
            who = last["actor"] + (" (maintainer)" if last["detail"] == "maintainer" else "")
            meta = f"{'from' if len(group) == 1 else 'latest from'} {who} · {ago(parse_ts(last['at']), now)} ago"
            blocks.append(_block("💬", head, _event_line2(last), meta, last["next_step"], last["url"]))
            continue
        e = x
        icon, head, _ = KINDS[e["kind"]]
        meta = [e["detail"]] if e["detail"] else []
        if e["kind"] in BY_ACTOR and e["actor"]:
            meta.append(f"by {e['actor']}")
        meta.append(f"{ago(parse_ts(e['at']), now)} ago")
        blocks.append(_block(icon, head, _event_line2(e), " · ".join(meta), e["next_step"], e["url"]))
    for a in reminders:
        head = f"Reminder {a.nth}/{max_reminders}" if a.nth else "Heads up"
        line2 = a.title[:70] if a.item_key.startswith("fork:") else f"{a.item_key} · {a.title[:60]}"
        nxt = f"Draft reply: python -m tracker nudge {a.item_key}" if a.draft else ""
        blocks.append(_block("⏰", head, line2, a.message, nxt, a.url))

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
