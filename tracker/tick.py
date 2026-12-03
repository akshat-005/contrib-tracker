"""One scheduled run: sync GitHub, record new events, refresh the sheet, send what's new."""
from __future__ import annotations

import json
from datetime import datetime

from . import db, forks, gh, rules, sheet, stages, starters
from . import sync as syncmod
from .digest import updates_message
from .util import iso

# Reminders sent by `tick`. reply_needed and claim_lost are not here: the NEW_REPLY and
# CLAIM_LOST events already announce them the moment they happen.
REMINDER_KINDS = {"claim_stale", "assigned_no_pr", "pr_no_review", "changes_idle",
                  "merge_conflict", "fork_idle"}


def load_items(conn) -> list[dict]:
    out = []
    for r in db.items(conn):
        it = json.loads(r["data"])
        it["override"] = r["override"]
        out.append(it)
    return out


def all_alerts(conn, cfg: dict, me: str, now: datetime, items: list[dict] | None = None,
               fork_list: list[dict] | None = None) -> list[rules.Alert]:
    items = load_items(conn) if items is None else items
    fork_list = db.forks(conn) if fork_list is None else fork_list
    closed = stages.pr_closed_issues(items, me)
    alerts = []
    for it in items:
        alerts += rules.evaluate(it, me, cfg, now, closed)
    alerts += forks.fork_alerts(fork_list, cfg, now)
    return rules.collapse(alerts)


def build_tabs(conn, cfg: dict, me: str, now: datetime) -> dict:
    return sheet.build_tabs(db.items(conn), db.list_events(conn, limit=100000), db.forks(conn),
                            all_alerts(conn, cfg, me, now), me, cfg, now, db.open_starters(conn))


def run(conn, cfg: dict, me: str, now: datetime, notifier, *, graphql=gh.graphql,
        compare=gh.compare_ahead, sheet_push=None, dry_run: bool = False, log=print,
        scan_search=gh.search_issues, scan_sleep=None) -> str:
    import time
    scan_sleep = scan_sleep or time.sleep
    syncmod.sync(conn, me, now, cfg=cfg, graphql=graphql)
    items = load_items(conn)
    try:
        fork_list = forks.sync_forks(conn, me, cfg, now, items, graphql=graphql, compare=compare)
        syncmod.record(conn, forks.fork_events(fork_list, me), now)
    except gh.GhError as e:
        log(f"(forks skipped: {e})")
        fork_list = db.forks(conn)

    # A few watched repos per run: new starter issues become NEW_STARTER events.
    if scan_search is not None:
        new = starters.scan(conn, cfg, now, {it["key"] for it in items}, search=scan_search,
                            sleep=scan_sleep, log=log)
        syncmod.record(conn, new, now)

    # Messages queued while the WhatsApp window was closed go out as soon as it opens,
    # even if nothing new happened on GitHub since.
    flush = getattr(notifier, "flush", None)
    if flush and not dry_run:
        flushed = flush(conn, now)
        if flushed:
            log(flushed)

    alerts = all_alerts(conn, cfg, me, now, items, fork_list)
    if sheet_push and not dry_run:
        try:
            sheet_push(build_tabs(conn, cfg, me, now))
            log("sheet updated")
        except sheet.SheetError as e:
            log(f"(sheet skipped: {e})")

    pending = db.pending_events(conn)
    due = [a for a in alerts if a.kind in REMINDER_KINDS and not db.was_sent(conn, a.dedupe)]
    if not pending and not due:
        return "no new updates"
    text = updates_message(pending, due, now, notifier.extra_lines(conn, now),
                           cfg["thresholds"]["max_reminders"])
    if dry_run:
        log(text)
        return f"dry run: {len(pending)} events, {len(due)} reminders (nothing marked sent)"
    status = notifier.deliver(conn, text, now, "updates")
    if status == "sent" or status.startswith("queued"):
        db.mark_events_sent(conn, [e["dedupe"] for e in pending])
        db.mark_sent(conn, [a.dedupe for a in due], iso(now))
    return status
