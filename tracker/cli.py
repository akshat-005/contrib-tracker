from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from . import db, digest, finder, forks, gh, notify, sheet, stages, tick
from . import sync as syncmod
from .config import ConfigError, load_config, load_env
from .util import fmt_when, iso, now_utc

DEFAULT_WATCH = ["vacanza/holidays"]


def _ctx():
    load_env()
    cfg = load_config()
    conn = db.connect()
    if not db.repos(conn) and db.kv_get(conn, "seeded") is None:
        for r in DEFAULT_WATCH:
            db.add_repo(conn, r, iso(now_utc()))
        db.kv_set(conn, "seeded", "1")
    # config.toml is the shared watchlist (also read by GitHub Actions). Repos removed from it
    # are removed here too; repos added by hand with `watch add` are left alone.
    wanted = cfg["finder"].get("watch", [])
    previous = json.loads(db.kv_get(conn, "config_watch") or "[]")
    if os.environ.get("GITHUB_ACTIONS"):  # nobody runs `watch add` there: config is the whole list
        previous = db.repos(conn)
    for r in previous:
        if r not in wanted:
            db.remove_repo(conn, r)
    for r in wanted:
        db.add_repo(conn, r, iso(now_utc()))
    db.kv_set(conn, "config_watch", json.dumps(wanted))
    # In GitHub Actions the token belongs to the workflow, not to you, so the username comes
    # from TRACKER_USERNAME there; locally it falls back to your `gh` login.
    me = cfg.get("username") or os.environ.get("TRACKER_USERNAME") or db.kv_get(conn, "me")
    if not me:
        me = gh.whoami()
        db.kv_set(conn, "me", me)
    return cfg, conn, me


def _sheet_push():
    url, secret = os.environ.get("SHEET_WEBAPP_URL"), os.environ.get("SHEET_SECRET")
    if not (url and secret):
        return None
    return lambda tabs: sheet.push(tabs, url, secret)


def _extras(conn, now, notifier) -> list[str]:
    extras = notifier.extra_lines(conn, now)
    if os.environ.get("SHEET_VIEW_URL"):
        extras.append(f"📊 [Open the sheet]({os.environ['SHEET_VIEW_URL']})")
    return extras


def _suggestions(conn, cfg, now) -> list[dict]:
    """Newest open starter issues from the rotating scan (no extra GitHub calls)."""
    skip = {r["key"] for r in db.items(conn)}
    return [{"key": r["key"], "title": r["title"], "url": r["url"], "comments": r["comments"],
             "updated_at": r["updated_at"]}
            for r in db.open_starters(conn) if r["key"] not in skip]


def cmd_init(args):
    cfg, conn, me = _ctx()
    print(f"user: {me}\nwatching: {', '.join(db.repos(conn)) or '(nothing)'}")
    print("next: python -m tracker find")


def cmd_watch(args):
    cfg, conn, me = _ctx()
    if args.action == "add":
        print("added" if db.add_repo(conn, args.repo, iso(now_utc())) else "already watching")
    elif args.action == "rm":
        print("removed" if db.remove_repo(conn, args.repo) else "not in watchlist")
    else:
        print("\n".join(db.repos(conn)) or "(empty)")


def cmd_sync(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    counts = syncmod.sync(conn, me, now, cfg=cfg)
    print("synced: " + (", ".join(f"{n} {s}" for s, n in counts.items()) or "nothing involving you yet"))
    try:
        fl = forks.sync_forks(conn, me, cfg, now, tick.load_items(conn))
        syncmod.record(conn, forks.fork_events(fl, me), now)
        print(f"forks: {len(fl)}")
    except gh.GhError as e:
        print(f"(forks skipped: {e})", file=sys.stderr)
    print(f"new events waiting to be sent: {len(db.pending_events(conn))} (run `tick` to send)")


def cmd_list(args):
    cfg, conn, me = _ctx()
    rows = db.items(conn)
    if not rows:
        print("nothing tracked yet")
        return
    order = {s: i for i, s in enumerate(stages.STAGE_ORDER)}
    for r in sorted(rows, key=lambda r: (order.get(digest.effective_stage(r), 99), r["key"])):
        if digest.effective_stage(r) == "closed" and not args.all:
            continue
        note = f"  # {r['note']}" if r["note"] else ""
        print(f"{digest.effective_stage(r):<18} {r['key']:<32} {r['title'][:50]}{note}")


def cmd_find(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    skip = {r["key"] for r in db.items(conn)}
    if args.live:
        rows = finder.find(db.repos(conn), cfg, now, skip_keys=skip)
    else:
        rows = _suggestions(conn, cfg, now)
        print(f"{len(rows)} open starter issues from the last scans "
              f"(watching {len(db.repos(conn))} repos; --live searches all now)\n")
    if not rows:
        print("no open, unassigned, unlinked issues matching your labels")
    for s in rows:
        print(f"{s['key']}  {s['title'][:70]}  [{s['comments']} comments]  {s['url']}")
    if rows:
        print("\nRead the whole thread before claiming. Comment once, then wait for a reply.")


def _digest_text(conn, cfg, me, now, notifier, sync: bool, find: bool) -> str:
    if sync:
        syncmod.sync(conn, me, now, cfg=cfg)
    actions = tick.all_alerts(conn, cfg, me, now)
    sugg = _suggestions(conn, cfg, now) if find else []
    return digest.build(actions, db.items(conn), sugg, now, cfg, _extras(conn, now, notifier))


def cmd_digest(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    print(_digest_text(conn, cfg, me, now, notify.ConsoleNotifier(), not args.no_sync, not args.no_find))


def cmd_notify(args):
    """Daily digest via the configured channel."""
    cfg, conn, me = _ctx()
    if _refuse_on_ci_copy(conn, args):
        return 1
    now = now_utc()
    notifier = notify.make(cfg)
    if not args.dry_run:
        notifier.prepare(conn, now)
    text = _digest_text(conn, cfg, me, now, notifier, not args.no_sync, not args.no_find)
    if args.dry_run:
        print(f"[dry run via {notifier.name}]\n{text}")
        return
    print(f"{notifier.name}: {notifier.deliver(conn, text, now, 'digest')}")


def _refuse_on_ci_copy(conn, args) -> bool:
    """A pulled copy of the GitHub Actions database must not send: you'd get every message twice."""
    if db.kv_get(conn, "local_copy_of_ci") and not os.environ.get("GITHUB_ACTIONS") and not args.force:
        print("This is a copy of the GitHub Actions database (from `pull-state`). Sending from here "
              "would duplicate messages. Use --force if you really mean it.")
        return True
    return False


def cmd_pull_state(args):
    """Copy the database that the GitHub Actions runs keep (branch tracker-state) into data/."""
    from .config import ROOT

    def git(*a):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True)

    fetched = git("fetch", "--depth=1", "origin", "tracker-state")
    if fetched.returncode:
        print("could not fetch tracker-state: " + fetched.stderr.decode(errors="replace").strip())
        return 1
    blob = git("show", "FETCH_HEAD:tracker.db")
    if blob.returncode:
        print("tracker-state has no tracker.db yet")
        return 1
    path = ROOT / "data" / "tracker.db"
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        path.replace(path.with_name("tracker.db.bak"))
    path.write_bytes(blob.stdout)
    conn = db.connect(path)
    db.kv_set(conn, "local_copy_of_ci", "1")
    conn.close()
    print(f"pulled {len(blob.stdout)} bytes into data/tracker.db. Read it with list, history, "
          "forks or sheet --dry-run; tick and notify stay off here so nothing is sent twice.")


def cmd_tick(args):
    """Scheduled run: sync, record events, update the sheet, send new events and reminders."""
    cfg, conn, me = _ctx()
    if _refuse_on_ci_copy(conn, args):
        return 1
    now = now_utc()
    notifier = notify.make(cfg)
    if not args.dry_run:
        notifier.prepare(conn, now)
    push = None if args.no_sheet else _sheet_push()
    status = tick.run(conn, cfg, me, now, notifier, sheet_push=push, dry_run=args.dry_run)
    print(f"{notifier.name}: {status}")


def cmd_forks(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    fl = forks.sync_forks(conn, me, cfg, now, tick.load_items(conn))
    syncmod.record(conn, forks.fork_events(fl, me), now)
    if not fl:
        print("no forks")
    for f in fl:
        print(f"{f['status']:<15} {f['name']:<40} <- {f['parent']}  (forked {fmt_when(f['created_at'])})")


def cmd_history(args):
    cfg, conn, me = _ctx()
    rows = db.list_events(conn, args.key, args.limit)
    if not rows:
        print("no events yet")
    for e in rows:
        who = f" by {e['actor']}" if e["actor"] and e["actor"].lower() != me.lower() else ""
        detail = f" ({e['detail']})" if e["detail"] else ""
        print(f"{fmt_when(e['at'])}  {e['kind']:<17} {e['item_key']}{who}{detail}")


def cmd_sheet(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    tabs = tick.build_tabs(conn, cfg, me, now)
    push = _sheet_push()
    if args.dry_run or not push:
        if not push:
            print("SHEET_WEBAPP_URL / SHEET_SECRET not set in .env: showing what would be written")
        for name, table in tabs.items():
            print(f"\n== {name}: {len(table) - 1} rows")
            for row in table[:4]:
                print(" | ".join(str(c).replace("\n", " / ")[:28] for c in row))
        return
    push(tabs)
    print("sheet updated")


def cmd_note(args):
    cfg, conn, me = _ctx()
    print("saved" if db.set_field(conn, args.key, "note", " ".join(args.text)) else "unknown item key")


def cmd_stage(args):
    cfg, conn, me = _ctx()
    if args.stage not in stages.STAGE_ORDER:
        print(f"stage must be one of: {', '.join(stages.STAGE_ORDER)}")
        return 1
    print("saved" if db.set_field(conn, args.key, "override", args.stage) else "unknown item key")


def cmd_nudge(args):
    cfg, conn, me = _ctx()
    now = now_utc()
    for a in tick.all_alerts(conn, cfg, me, now):
        if a.item_key == args.key:
            print(f"{a.item_key}: {a.message}\n{a.url}\n")
            print(a.draft or "(no draft for this alert; reply to the thread directly)")
            return
    print("no alert for that item right now")


def cmd_telegram_setup(args):
    """Find your chat id after you've sent your bot a message, then send a test message."""
    load_env()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print("Put TELEGRAM_BOT_TOKEN=<token from @BotFather> in .env first.")
        return 1
    chats = notify.telegram_chats(token)
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start (or send 'hi'), then run this again.")
        return 1
    for c in chats:
        print(f"chat id {c['id']}  ({c['type']}, {c['name']})")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or str(chats[-1]["id"])
    n = notify.TelegramNotifier(env={"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id})
    n._send_all(["*contrib-tracker*\nTelegram works. Updates will arrive here."])
    print(f"\nSent a test message to chat {chat_id}.")
    if not os.environ.get("TELEGRAM_CHAT_ID"):
        print(f"Add this line to .env:  TELEGRAM_CHAT_ID={chat_id}")


def cmd_joined(args):
    cfg, conn, me = _ctx()
    db.kv_set(conn, "twilio_joined_at", iso(now_utc()))
    print("recorded sandbox join time as now")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tracker", description="Open-source contribution tracker")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    w = sub.add_parser("watch")
    w.add_argument("action", choices=["add", "rm", "list"])
    w.add_argument("repo", nargs="?")
    w.set_defaults(fn=cmd_watch)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    ls.set_defaults(fn=cmd_list)
    fd = sub.add_parser("find")
    fd.add_argument("--live", action="store_true", help="search every watched repo now (slow)")
    fd.set_defaults(fn=cmd_find)
    d = sub.add_parser("digest")
    d.add_argument("--no-sync", action="store_true")
    d.add_argument("--no-find", action="store_true")
    d.set_defaults(fn=cmd_digest)
    n = sub.add_parser("notify", help="send the daily digest")
    n.add_argument("--no-sync", action="store_true")
    n.add_argument("--no-find", action="store_true")
    n.add_argument("--dry-run", action="store_true")
    n.add_argument("--force", action="store_true", help="send even from a pulled CI copy")
    n.set_defaults(fn=cmd_notify)
    t = sub.add_parser("tick", help="scheduled run: sync, sheet, send new events")
    t.add_argument("--dry-run", action="store_true", help="print the message, mark nothing sent")
    t.add_argument("--no-sheet", action="store_true")
    t.add_argument("--force", action="store_true", help="send even from a pulled CI copy")
    t.set_defaults(fn=cmd_tick)
    sub.add_parser("pull-state", help="copy the GitHub Actions database here, read-only use") \
        .set_defaults(fn=cmd_pull_state)
    sub.add_parser("forks").set_defaults(fn=cmd_forks)
    h = sub.add_parser("history")
    h.add_argument("key", nargs="?")
    h.add_argument("--limit", type=int, default=30)
    h.set_defaults(fn=cmd_history)
    sh = sub.add_parser("sheet", help="push the Google Sheet now")
    sh.add_argument("--dry-run", action="store_true")
    sh.set_defaults(fn=cmd_sheet)
    nt = sub.add_parser("note")
    nt.add_argument("key")
    nt.add_argument("text", nargs="+")
    nt.set_defaults(fn=cmd_note)
    st = sub.add_parser("stage")
    st.add_argument("key")
    st.add_argument("stage")
    st.set_defaults(fn=cmd_stage)
    nu = sub.add_parser("nudge")
    nu.add_argument("key")
    nu.set_defaults(fn=cmd_nudge)
    sub.add_parser("joined").set_defaults(fn=cmd_joined)
    sub.add_parser("telegram-setup", help="find your chat id and send a test message") \
        .set_defaults(fn=cmd_telegram_setup)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if args.cmd == "watch" and args.action != "list" and not args.repo:
        print("watch add/rm needs owner/repo")
        return 1
    try:
        return args.fn(args) or 0
    except (gh.GhError, notify.NotifyError, sheet.SheetError, ConfigError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
