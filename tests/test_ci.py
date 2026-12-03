"""Behaviour that matters when the tracker runs in GitHub Actions."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from tracker import cli, db, notify
from tracker.config import DEFAULTS


class CiTests(unittest.TestCase):
    def test_channel_can_be_switched_by_env(self):
        env = {"TRACKER_CHANNEL": "twilio_whatsapp", "TWILIO_ACCOUNT_SID": "AC1",
               "TWILIO_AUTH_TOKEN": "t", "TWILIO_WHATSAPP_FROM": "whatsapp:+1",
               "TWILIO_WHATSAPP_TO": "whatsapp:+2"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(notify.make(DEFAULTS).name, "twilio_whatsapp")
        with mock.patch.dict(os.environ, {"TRACKER_CHANNEL": ""}):
            self.assertEqual(notify.make(DEFAULTS).name, "console")

    def test_whatsapp_numbers_any_format(self):
        for raw in ("+1 415 523 8886", "14155238886", "whatsapp:+14155238886", "+1-415-523-8886"):
            self.assertEqual(notify.wa_number(raw), "whatsapp:+14155238886")

    def test_template_fallback_when_plain_text_refused(self):
        calls = []

        def call(method, url, params=None, data=None, json_body=None):
            calls.append((method, url, data, json_body))
            if url.endswith("/Messages.json") and data and "Body" in data:
                raise notify.NotifyError("Twilio HTTP 400 - 21654: ContentSid Required")
            if method == "GET":
                return {"contents": []}
            if json_body:
                return {"sid": "HX123"}
            return {"sid": "SM1"}
        env = {"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t",
               "TWILIO_WHATSAPP_FROM": "+1 555 0100", "TWILIO_WHATSAPP_TO": "+91 99999 00000"}
        t = notify.TwilioWhatsApp(DEFAULTS, env=env, call=call)
        t._send("line one\nline two")
        t._send("again")  # template is created once, then reused
        sends = [c for c in calls if c[2] and "ContentSid" in c[2]]
        self.assertEqual(len(sends), 2)
        self.assertEqual(json.loads(sends[0][2]["ContentVariables"]), {"1": "line one\nline two"})
        self.assertEqual(sum(1 for c in calls if c[3]), 1)

    def test_username_from_env_skips_gh_login(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        with mock.patch.dict(os.environ, {"TRACKER_USERNAME": "someone"}), \
                mock.patch.object(cli.db, "connect", return_value=conn), \
                mock.patch.object(cli, "load_env"), \
                mock.patch.object(cli.gh, "whoami", side_effect=AssertionError("no gh login in CI")):
            _, _, me = cli._ctx()
        self.assertEqual(me, "someone")

    def test_pulled_copy_refuses_to_send(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        db.kv_set(conn, "local_copy_of_ci", "1")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}):
            self.assertTrue(cli._refuse_on_ci_copy(conn, SimpleNamespace(force=False)))
            self.assertFalse(cli._refuse_on_ci_copy(conn, SimpleNamespace(force=True)))
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertFalse(cli._refuse_on_ci_copy(conn, SimpleNamespace(force=False)))


if __name__ == "__main__":
    unittest.main()
