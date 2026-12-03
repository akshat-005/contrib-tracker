"""Behaviour that matters when the tracker runs in GitHub Actions."""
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
