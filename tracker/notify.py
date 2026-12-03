"""Notification channels: `console` prints, `telegram` uses a Telegram bot (free, no limits),
`twilio_whatsapp` uses Twilio's WhatsApp sandbox.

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
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from . import db
from .config import ConfigError
from .digest import LINK_RE, chunks, render_plain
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
        print(render_plain(text))
        return "sent"

    def flush(self, conn, now: datetime) -> str | None:
        return None


def _http(method: str, url: str, user: str, password: str,
          params: dict | None = None, data: dict | None = None, json_body: dict | None = None) -> dict:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    if json_body is not None:
        body = json.dumps(json_body).encode()
    else:
        body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    if json_body is not None:
        req.add_header("Content-Type", "application/json")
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
        self._call = call or (lambda m, u, params=None, data=None, json_body=None:
                              _http(m, u, sid, token, params, data, json_body))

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
        body = render_plain(body)  # WhatsApp has no link markup; it auto-links bare URLs
        try:
            self._call("POST", f"{self.base}/Messages.json",
                       data={"From": self.from_, "To": self.to, "Body": body})
        except NotifyError as e:
            # "Try out WhatsApp" senders refuse plain text (21654) and need a content template:
            # send the same text through a one-variable "{{1}}" template instead.
            if "21654" not in str(e):
                raise
            self._call("POST", f"{self.base}/Messages.json",
                       data={"From": self.from_, "To": self.to, "ContentSid": self._content_sid(),
                             "ContentVariables": json.dumps({"1": body})})

    CONTENT_URL = "https://content.twilio.com/v1/Content"
    CONTENT_NAME = "contrib_tracker_text"

    def _content_sid(self) -> str:
        """Find, or create once, the '{{1}}' text template in your Twilio account."""
        if getattr(self, "_csid", None):
            return self._csid
        res = self._call("GET", self.CONTENT_URL, params={"PageSize": 100})
        for c in res.get("contents", []):
            if c.get("friendly_name") == self.CONTENT_NAME:
                self._csid = c["sid"]
                return self._csid
        made = self._call("POST", self.CONTENT_URL, json_body={
            "friendly_name": self.CONTENT_NAME, "language": "en",
            "variables": {"1": "update"}, "types": {"twilio/text": {"body": "{{1}}"}}})
        self._csid = made["sid"]
        return self._csid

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


TELEGRAM_LIMIT = 4000  # Telegram's limit is 4096 characters per message


def telegram_html(text: str) -> str:
    """Messages use *bold* and [label](url); Telegram gets them as HTML, everything else escaped."""
    out = []
    for line in text.split("\n"):
        line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        line = LINK_RE.sub(lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', line)
        out.append(re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", line))
    return "\n".join(out)


def _telegram_call(token: str, method: str, payload: dict | None = None) -> dict:
    # The bot token is part of Telegram's URL by design; never print this URL.
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body else "GET")
    if body:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode("utf-8")).get("description", "no detail")
        except Exception:
            desc = "no detail"
        raise NotifyError(f"Telegram HTTP {e.code} - {desc}") from None
    except urllib.error.URLError as e:
        raise NotifyError(f"network error: {e.reason}") from None
    if not res.get("ok"):
        raise NotifyError(f"Telegram error - {res.get('description', 'no detail')}")
    return res


class TelegramNotifier:
    """Free, unlimited, no 24h window: messages always go straight out."""
    name = "telegram"

    def __init__(self, env=os.environ, call=None, sleep=time.sleep):
        missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not env.get(k)]
        if missing:
            raise ConfigError(f"missing: {', '.join(missing)} (.env locally, repo secrets in "
                              "GitHub Actions; see README)")
        token, self.chat_id = env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"]
        self._call = call or (lambda method, payload=None: _telegram_call(token, method, payload))
        self._sleep = sleep

    def prepare(self, conn, now: datetime) -> None:
        pass

    def extra_lines(self, conn, now: datetime) -> list[str]:
        return []

    def _send_all(self, texts: list[str]) -> None:
        for i, part in enumerate(c for t in texts for c in chunks(t, TELEGRAM_LIMIT)):
            if i:
                self._sleep(1.1)  # stay well under Telegram's per-chat rate limit
            self._call("sendMessage", {"chat_id": self.chat_id, "text": telegram_html(part),
                                       "parse_mode": "HTML", "disable_web_page_preview": True})

    def deliver(self, conn, text: str, now: datetime, kind: str = "digest") -> str:
        queued = [t for k, t in db.outbox_all(conn) if not (kind == "digest" and k == "digest")]
        try:
            self._send_all(queued + [text])
        except NotifyError as e:
            db.outbox_push(conn, kind, text, iso(now))
            return f"failed: {e}"
        db.outbox_clear(conn)
        return "sent"

    def flush(self, conn, now: datetime) -> str | None:
        queued = db.outbox_all(conn)
        if not queued:
            return None
        try:
            self._send_all([t for _, t in queued])
        except NotifyError as e:
            return f"flush failed: {e}"
        db.outbox_clear(conn)
        return f"sent {len(queued)} queued message(s)"


def telegram_chats(token: str, call=None) -> list[dict]:
    """Chats that have messaged the bot recently, to find your chat id during setup."""
    call = call or (lambda method, payload=None: _telegram_call(token, method, payload))
    seen, out = set(), []
    for u in call("getUpdates").get("result", []):
        chat = (u.get("message") or u.get("edited_message") or {}).get("chat") or {}
        if chat.get("id") is not None and chat["id"] not in seen:
            seen.add(chat["id"])
            out.append({"id": chat["id"], "type": chat.get("type"),
                        "name": chat.get("username") or chat.get("first_name") or chat.get("title") or ""})
    return out


def make(cfg: dict):
    channel = os.environ.get("TRACKER_CHANNEL") or cfg["notify"]["channel"]
    if channel == "console":
        return ConsoleNotifier()
    if channel == "telegram":
        return TelegramNotifier()
    if channel == "twilio_whatsapp":
        return TwilioWhatsApp(cfg)
    raise ConfigError(f"unknown notify channel: {channel}")
