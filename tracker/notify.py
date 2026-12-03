"""Notification channels. `console` prints; `twilio_whatsapp` uses the Twilio WhatsApp sandbox.

WhatsApp rules this module is built around (Twilio docs, checked Dec 2026):
  * Free-form text is only allowed within 24h of YOUR last message to the number.
    Outside that window only fixed templates work, so messages are queued instead.
  * The sandbox join expires 3 days after joining; you re-send `join <code>` to renew.
  * Auth goes in an HTTP header, never in the URL.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from . import db
from .config import ConfigError
from .digest import chunks
from .util import iso, parse_ts


class NotifyError(RuntimeError):
    pass


class ConsoleNotifier:
    name = "console"

    def prepare(self, conn, now: datetime) -> None:
        pass

    def extra_lines(self, conn, now: datetime) -> list[str]:
        return []

    def deliver(self, conn, text: str, now: datetime, kind: str = "digest") -> str:
        print(text)
        return "sent"

    def flush(self, conn, now: datetime) -> str | None:
        return None


def _http(method: str, url: str, user: str, password: str,
          params: dict | None = None, data: dict | None = None) -> dict:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8"))
            msg = f"{d.get('code')}: {d.get('message')}"
        except Exception:
            msg = "no detail"
        raise NotifyError(f"Twilio HTTP {e.code} - {msg}") from None
    except urllib.error.URLError as e:
        raise NotifyError(f"network error: {e.reason}") from None


def wa_number(raw: str) -> str:
    """Accept '+1 415 523 8886', '14155238886' or 'whatsapp:+14155238886'; return the last form."""
    digits = "".join(ch for ch in raw.removeprefix("whatsapp:") if ch.isdigit())
    return f"whatsapp:+{digits}"


class TwilioWhatsApp:
    name = "twilio_whatsapp"
    REQUIRED = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
                "TWILIO_WHATSAPP_FROM", "TWILIO_WHATSAPP_TO")

    def __init__(self, cfg: dict, env=os.environ, call=None, sleep=time.sleep):
        missing = [k for k in self.REQUIRED if not env.get(k)]
        if missing:
            raise ConfigError(f"missing: {', '.join(missing)} (.env locally, repo secrets in "
                              "GitHub Actions; see README)")
        sid, token = env["TWILIO_ACCOUNT_SID"], env["TWILIO_AUTH_TOKEN"]
        self.from_, self.to = wa_number(env["TWILIO_WHATSAPP_FROM"]), wa_number(env["TWILIO_WHATSAPP_TO"])
        self.base = f"https://api.twilio.com/2010-04-01/Accounts/{sid}"
        self.cfg = cfg["notify"]
        self._sleep = sleep
        self._call = call or (lambda m, u, params=None, data=None: _http(m, u, sid, token, params, data))

    # -- inbound tracking: tells us whether the 24h window is open and when you last joined
    def prepare(self, conn, now: datetime) -> None:
        try:
            res = self._call("GET", f"{self.base}/Messages.json",
                             params={"From": self.to, "To": self.from_, "PageSize": 50})
        except NotifyError:
            return  # fall back to cached values
        last = joined = None
        for m in res.get("messages", []):
            stamp = m.get("date_sent") or m.get("date_created")
            if not stamp:
                continue
            t = parsedate_to_datetime(stamp)
            last = t if last is None or t > last else last
            if (m.get("body") or "").strip().lower().startswith("join "):
                joined = t if joined is None or t > joined else joined
        if last:
            db.kv_set(conn, "twilio_last_inbound", iso(last))
        if joined:
            db.kv_set(conn, "twilio_joined_at", iso(joined))

    def window_open(self, conn, now: datetime) -> bool:
        last = db.kv_get(conn, "twilio_last_inbound")
        return bool(last) and now - parse_ts(last) < timedelta(hours=self.cfg["window_hours"])

    def extra_lines(self, conn, now: datetime) -> list[str]:
        joined = db.kv_get(conn, "twilio_joined_at")
        if not joined:
            return []
        left = parse_ts(joined) + timedelta(days=self.cfg["session_days"]) - now
        # The join code itself is never put in a message: queued messages are stored in the
        # tracker's state, which is public when it runs in a public GitHub repo.
        how = "re-send your 'join ...' message to the sandbox number"
        if left <= timedelta(0):
            return [f"!! WhatsApp sandbox join EXPIRED: {how} to renew."]
        if left <= timedelta(hours=self.cfg["warn_hours"]):
            hours = int(left.total_seconds() // 3600)
            return [f"!! WhatsApp sandbox join expires in ~{hours}h: {how} to renew."]
        return []

    def _send(self, body: str) -> None:
        self._call("POST", f"{self.base}/Messages.json",
                   data={"From": self.from_, "To": self.to, "Body": body})

    def deliver(self, conn, text: str, now: datetime, kind: str = "digest") -> str:
        if not self.window_open(conn, now):
            db.outbox_push(conn, kind, text, iso(now))
            return "queued (24h window closed: message the bot to flush it)"
        queued = [t for k, t in db.outbox_all(conn) if not (kind == "digest" and k == "digest")]
        try:
            for i, part in enumerate(c for t in queued + [text] for c in chunks(t)):
                if i:
                    self._sleep(3.1)  # sandbox: one message per 3 seconds
                self._send(part)
        except NotifyError as e:
            db.outbox_push(conn, kind, text, iso(now))
            return f"failed: {e}"
        db.outbox_clear(conn)
        return "sent"

    def flush(self, conn, now: datetime) -> str | None:
        """Send queued messages as soon as the window is open, even when nothing new happened."""
        queued = db.outbox_all(conn)
        if not queued or not self.window_open(conn, now):
            return None
        try:
            for i, part in enumerate(c for _, t in queued for c in chunks(t)):
                if i:
                    self._sleep(3.1)
                self._send(part)
        except NotifyError as e:
            return f"flush failed: {e}"
        db.outbox_clear(conn)
        return f"sent {len(queued)} queued message(s)"


def make(cfg: dict):
    channel = os.environ.get("TRACKER_CHANNEL") or cfg["notify"]["channel"]
    if channel == "console":
        return ConsoleNotifier()
    if channel == "twilio_whatsapp":
        return TwilioWhatsApp(cfg)
    raise ConfigError(f"unknown notify channel: {channel}")
