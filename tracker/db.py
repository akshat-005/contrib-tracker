from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .config import ROOT

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos(name TEXT PRIMARY KEY, added_at TEXT);
CREATE TABLE IF NOT EXISTS items(
  key TEXT PRIMARY KEY, repo TEXT, number INTEGER, kind TEXT, title TEXT, url TEXT,
  state TEXT, stage TEXT, override TEXT, note TEXT DEFAULT '', data TEXT,
  first_seen TEXT, synced_at TEXT);
CREATE TABLE IF NOT EXISTS sent(dedupe TEXT PRIMARY KEY, sent_at TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, created_at TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS events(
  dedupe TEXT PRIMARY KEY, at TEXT, kind TEXT, item_key TEXT, repo TEXT, number INTEGER,
  title TEXT, url TEXT, actor TEXT, detail TEXT, next_step TEXT,
  notify INTEGER, sent INTEGER, detected_at TEXT, link TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS events_item ON events(item_key, at);
CREATE TABLE IF NOT EXISTS forks(name TEXT PRIMARY KEY, data TEXT, synced_at TEXT);
CREATE TABLE IF NOT EXISTS starters(
  key TEXT PRIMARY KEY, repo TEXT, number INTEGER, title TEXT, url TEXT, labels TEXT,
  comments INTEGER, created_at TEXT, updated_at TEXT, first_seen TEXT, last_seen TEXT,
  open INTEGER);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    if path is None:
        path = ROOT / "data" / "tracker.db"
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # Databases from before event links existed (e.g. the one saved by GitHub Actions).
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
    if "link" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN link TEXT DEFAULT ''")
        conn.commit()
    return conn


# --- watchlist -------------------------------------------------------------
def add_repo(conn, name: str, now: str) -> bool:
    cur = conn.execute("INSERT OR IGNORE INTO repos VALUES (?, ?)", (name, now))
    conn.commit()
    return cur.rowcount == 1


def remove_repo(conn, name: str) -> bool:
    cur = conn.execute("DELETE FROM repos WHERE name = ?", (name,))
    conn.commit()
    return cur.rowcount == 1


def repos(conn) -> list[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM repos ORDER BY name")]


# --- items -----------------------------------------------------------------
def upsert_item(conn, item: dict, stage: str, now: str) -> None:
    conn.execute(
        """INSERT INTO items(key, repo, number, kind, title, url, state, stage, data,
                             first_seen, synced_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(key) DO UPDATE SET title=excluded.title, url=excluded.url,
             state=excluded.state, stage=excluded.stage, data=excluded.data,
             synced_at=excluded.synced_at""",
        (item["key"], item["repo"], item["number"], item["kind"], item["title"],
         item["url"], item["state"], stage, json.dumps(item), now, now),
    )
    conn.commit()


def items(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM items ORDER BY synced_at DESC, key").fetchall()


def get_item(conn, key: str):
    return conn.execute("SELECT * FROM items WHERE key = ?", (key,)).fetchone()


def set_field(conn, key: str, field: str, value: str) -> bool:
    assert field in ("note", "override")
    cur = conn.execute(f"UPDATE items SET {field} = ? WHERE key = ?", (value, key))
    conn.commit()
    return cur.rowcount == 1


# --- sent-alert dedupe -----------------------------------------------------
def was_sent(conn, dedupe: str) -> bool:
    return conn.execute("SELECT 1 FROM sent WHERE dedupe = ?", (dedupe,)).fetchone() is not None


def mark_sent(conn, dedupes: list[str], now: str) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO sent VALUES (?, ?)", [(d, now) for d in dedupes]
    )
    conn.commit()


# --- key/value -------------------------------------------------------------
def kv_get(conn, k: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
    return row["v"] if row else default


def kv_set(conn, k: str, v: str) -> None:
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (k, v))
    conn.commit()


# --- outbox (messages waiting for the WhatsApp window to open) --------------
def outbox_push(conn, kind: str, text: str, now: str) -> None:
    if kind == "digest":  # a newer digest supersedes queued ones
        conn.execute("DELETE FROM outbox WHERE kind = 'digest'")
    conn.execute("INSERT INTO outbox(kind, created_at, text) VALUES (?,?,?)", (kind, now, text))
    conn.commit()


def outbox_all(conn) -> list[tuple[str, str]]:
    return [(r["kind"], r["text"]) for r in conn.execute("SELECT kind, text FROM outbox ORDER BY id")]


def outbox_clear(conn) -> None:
    conn.execute("DELETE FROM outbox")
    conn.commit()


# --- events (history + notification queue) -----------------------------------
def insert_event(conn, ev, notify: bool, now: str) -> bool:
    """Store an event once. Returns True only the first time this dedupe key is seen."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO events(dedupe, at, kind, item_key, repo, number, title, url,
             actor, detail, next_step, notify, sent, detected_at, link)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ev.dedupe, ev.at, ev.kind, ev.item_key, ev.repo, ev.number, ev.title, ev.url,
         ev.actor, ev.detail, ev.next_step, int(notify), 0 if notify else 1, now, ev.link),
    )
    return cur.rowcount == 1


def pending_events(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM events WHERE notify = 1 AND sent = 0 ORDER BY at, dedupe"
    ).fetchall()


def mark_events_sent(conn, dedupes: list[str]) -> None:
    conn.executemany("UPDATE events SET sent = 1 WHERE dedupe = ?", [(d,) for d in dedupes])
    conn.commit()


def list_events(conn, item_key: str | None = None, limit: int = 500) -> list[sqlite3.Row]:
    if item_key:
        return conn.execute(
            "SELECT * FROM events WHERE item_key = ? ORDER BY at DESC LIMIT ?", (item_key, limit)
        ).fetchall()
    return conn.execute("SELECT * FROM events ORDER BY at DESC LIMIT ?", (limit,)).fetchall()


# --- forks -----------------------------------------------------------------
def upsert_fork(conn, fork: dict, now: str) -> None:
    conn.execute("INSERT OR REPLACE INTO forks VALUES (?, ?, ?)",
                 (fork["name"], json.dumps(fork), now))
    conn.commit()


def forks(conn) -> list[dict]:
    return [json.loads(r["data"]) for r in conn.execute("SELECT data FROM forks ORDER BY name")]


# --- starter issues found by the rotating scan ---------------------------------
def upsert_starter(conn, key: str, repo: str, it: dict, labels: list[str], now: str) -> bool:
    """Record a starter issue seen in a scan. True when it is new, or open again after being gone."""
    row = conn.execute("SELECT open FROM starters WHERE key = ?", (key,)).fetchone()
    vals = (it["title"], it["html_url"], json.dumps(labels), it["comments"], it["created_at"],
            it["updated_at"], now)
    if row is None:
        conn.execute("INSERT INTO starters VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
                     (key, repo, it["number"], *vals[:6], now, now))
    else:
        conn.execute("""UPDATE starters SET title=?, url=?, labels=?, comments=?, created_at=?,
                        updated_at=?, last_seen=?, open=1 WHERE key=?""", (*vals, key))
    conn.commit()
    return row is None or row["open"] == 0


def close_missing_starters(conn, repo: str, seen: set[str]) -> None:
    """Issues no longer returned (assigned, linked to a PR, closed) stop being open."""
    rows = conn.execute("SELECT key FROM starters WHERE repo = ? AND open = 1", (repo,)).fetchall()
    gone = [r["key"] for r in rows if r["key"] not in seen]
    conn.executemany("UPDATE starters SET open = 0 WHERE key = ?", [(k,) for k in gone])
    conn.commit()


def open_starters(conn, limit: int = 500) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM starters WHERE open = 1 ORDER BY first_seen DESC, created_at DESC LIMIT ?",
        (limit,)).fetchall()
