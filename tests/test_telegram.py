import os
import unittest
from unittest import mock

from tracker import db, notify
from tracker.config import DEFAULTS, ConfigError
from tracker.util import iso
from tests.fixtures import NOW

ENV = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42"}


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.calls = []
        self.fail = False

        def call(method, payload=None):
            if self.fail:
                raise notify.NotifyError("Telegram HTTP 403 - Forbidden: bot was blocked by the user")
            self.calls.append((method, payload))
            return {"ok": True, "result": []}
        self.n = notify.TelegramNotifier(env=ENV, call=call, sleep=lambda s: None)

    def test_missing_settings_are_a_clear_error(self):
        with self.assertRaises(ConfigError):
            notify.TelegramNotifier(env={})

    def test_html_formatting_and_escaping(self):
        out = notify.telegram_html("*Assigned to you*\nfix <b> & a*b tag\n_under_score_ repo")
        self.assertEqual(out, "<b>Assigned to you</b>\nfix &lt;b&gt; &amp; a*b tag\n_under_score_ repo")

    def test_links_become_tappable(self):
        out = notify.telegram_html("🔗 [PR #10](https://github.com/o/r/pull/10?a=1&b=2) · [Repo](https://github.com/o/r)")
        self.assertEqual(out, '🔗 <a href="https://github.com/o/r/pull/10?a=1&amp;b=2">PR #10</a> · '
                              '<a href="https://github.com/o/r">Repo</a>')
        from tracker.digest import render_plain
        self.assertEqual(render_plain("[Repo](https://github.com/o/r)"), "Repo: https://github.com/o/r")

    def test_deliver_sends_queued_first_and_clears(self):
        db.outbox_push(self.conn, "updates", "queued earlier", iso(NOW))
        self.assertEqual(self.n.deliver(self.conn, "*now*", NOW, "updates"), "sent")
        texts = [p["text"] for _, p in self.calls]
        self.assertEqual(texts, ["queued earlier", "<b>now</b>"])
        self.assertEqual(self.calls[0][1]["chat_id"], "42")
        self.assertEqual(self.calls[0][1]["parse_mode"], "HTML")
        self.assertEqual(db.outbox_all(self.conn), [])

    def test_long_message_is_split(self):
        self.n.deliver(self.conn, "\n".join("x" * 100 for _ in range(100)), NOW)
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(len(p["text"]) <= notify.TELEGRAM_LIMIT for _, p in self.calls))

    def test_failure_keeps_message_for_next_run(self):
        self.fail = True
        self.assertTrue(self.n.deliver(self.conn, "hello", NOW).startswith("failed"))
        self.assertEqual(len(db.outbox_all(self.conn)), 1)
        self.fail = False
        self.assertEqual(self.n.flush(self.conn, NOW), "sent 1 queued message(s)")

    def test_make_picks_telegram(self):
        with mock.patch.dict(os.environ, {**ENV, "TRACKER_CHANNEL": "telegram"}):
            self.assertEqual(notify.make(DEFAULTS).name, "telegram")

    def test_chat_discovery(self):
        updates = {"ok": True, "result": [
            {"message": {"chat": {"id": 42, "type": "private", "first_name": "Ak"}}},
            {"message": {"chat": {"id": 42, "type": "private", "first_name": "Ak"}}},
        ]}
        chats = notify.telegram_chats("t", call=lambda m, p=None: updates)
        self.assertEqual(chats, [{"id": 42, "type": "private", "name": "Ak"}])


if __name__ == "__main__":
    unittest.main()
