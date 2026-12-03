import unittest
from datetime import timedelta

from tracker import db, digest, finder, notify, rules, stages
from tracker import sync as syncmod
from tracker.config import DEFAULTS, ConfigError
from tracker.util import iso
from tests.fixtures import ME, NOW, comment, day, issue, pr, review


class FinderTests(unittest.TestCase):
    def test_query_excludes_assigned_and_linked(self):
        q = finder.build_query("vacanza/holidays", ["good first issue", "help wanted"], "2026-11-01")
        for part in ("repo:vacanza/holidays", "is:issue is:open", "no:assignee", "-linked:pr",
                     'label:"good first issue","help wanted"', "updated:>=2026-11-01"):
            self.assertIn(part, q)

    def test_ranking_skips_prs_and_tracked_keys(self):
        def raw(n, comments, upd, pull=False):
            d = {"number": n, "title": f"t{n}", "html_url": f"u{n}", "comments": comments,
                 "updated_at": upd, "labels": [{"name": "good first issue"}]}
            if pull:
                d["pull_request"] = {}
            return d
        fake = lambda q, per_page=30: [
            raw(1, 9, "2026-12-09T00:00:00Z"), raw(2, 0, "2026-12-01T00:00:00Z"),
            raw(3, 1, "2026-12-08T00:00:00Z"), raw(4, 0, "2026-12-09T00:00:00Z", pull=True),
            raw(5, 0, "2026-12-09T00:00:00Z")]
        out = finder.find(["a/b"], DEFAULTS, NOW, search=fake, sleep=lambda s: None,
                          skip_keys={"a/b#5"})
        self.assertEqual([r["number"] for r in out], [3, 2, 1])  # long thread last, tracked/PR gone

    def test_sleeps_between_repos(self):
        slept = []
        finder.find(["a/b", "c/d"], DEFAULTS, NOW, search=lambda q, per_page=30: [],
                    sleep=slept.append)
        self.assertEqual(slept, [2.2])


class SyncAndDigestTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        nodes = [
            issue(number=1, comments=[comment(ME, day(2), body="Can I work on this?")]),
            pr(number=10, created=day(1), last_commit=day(1), closes=[2]),
            issue(number=2, assignees=[ME], assigned={ME.lower(): day(0)}),
        ]
        self.graphql = lambda query, **v: {"search": {"nodes": nodes + [None]}}

    def test_sync_stores_stages_and_digest_lists_actions(self):
        counts = syncmod.sync(self.conn, ME, NOW, graphql=self.graphql)
        self.assertEqual(counts, {"claimed": 1, "pr_open": 1, "has_pr": 1})
        import json
        items = [json.loads(r["data"]) for r in db.items(self.conn)]
        closed = stages.pr_closed_issues(items, ME)
        alerts = []
        for it in items:
            alerts += rules.evaluate(it, ME, DEFAULTS, NOW, closed)
        actions = rules.collapse(alerts)
        self.assertEqual({a.item_key for a in actions},
                         {"vacanza/holidays#1", "vacanza/holidays#10"})  # #2 covered by my PR
        text = digest.build(actions, db.items(self.conn), [], NOW, DEFAULTS)
        self.assertIn("Do today (2)", text)
        self.assertIn("*In flight:* 1 pr_open, 1 claimed", text)

    def test_resync_keeps_note_and_first_seen(self):
        syncmod.sync(self.conn, ME, NOW, graphql=self.graphql)
        db.set_field(self.conn, "vacanza/holidays#1", "note", "waiting on maintainer")
        syncmod.sync(self.conn, ME, NOW + timedelta(days=1), graphql=self.graphql)
        row = db.get_item(self.conn, "vacanza/holidays#1")
        self.assertEqual(row["note"], "waiting on maintainer")
        self.assertEqual(row["first_seen"], iso(NOW))

    def test_empty_state_guides_the_user(self):
        text = digest.build([], [], [], NOW, DEFAULTS)
        self.assertIn("Nothing tracked yet", text)

    def test_chunks_respect_limit(self):
        text = "\n".join(f"line {i} " + "x" * 80 for i in range(60))
        parts = digest.chunks(text, 500)
        self.assertTrue(all(len(p) <= 500 for p in parts))
        self.assertEqual("\n".join(parts), text)

    def test_sent_dedupe(self):
        a = rules.Alert("reply_needed", 3, "r#1", "t", "u", "m", "2026-12-09T00:00:00Z")
        self.assertFalse(db.was_sent(self.conn, a.dedupe))
        db.mark_sent(self.conn, [a.dedupe], iso(NOW))
        self.assertTrue(db.was_sent(self.conn, a.dedupe))


class TwilioTests(unittest.TestCase):
    ENV = {"TWILIO_ACCOUNT_SID": "ACxxx", "TWILIO_AUTH_TOKEN": "tok",
           "TWILIO_WHATSAPP_FROM": "whatsapp:+14155238886", "TWILIO_WHATSAPP_TO": "whatsapp:+910000000000",
           }

    def make(self, messages):
        self.sent = []

        def call(method, url, params=None, data=None):
            if method == "GET":
                return {"messages": messages}
            self.sent.append(data["Body"])
            return {"sid": "SM1"}
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        return notify.TwilioWhatsApp(DEFAULTS, env=self.ENV, call=call, sleep=lambda s: None)

    def test_missing_env_is_a_clear_error(self):
        with self.assertRaises(ConfigError):
            notify.TwilioWhatsApp(DEFAULTS, env={})

    def test_window_open_sends_and_flushes_queue(self):
        msgs = [{"date_sent": "Thu, 10 Dec 2026 08:00:00 +0000", "body": "hi"}]
        t = self.make(msgs)
        db.outbox_push(self.conn, "urgent", "queued urgent", iso(NOW))
        t.prepare(self.conn, NOW)
        self.assertTrue(t.window_open(self.conn, NOW))
        self.assertEqual(t.deliver(self.conn, "the digest", NOW), "sent")
        self.assertEqual(self.sent, ["queued urgent", "the digest"])
        self.assertEqual(db.outbox_all(self.conn), [])

    def test_window_closed_queues_instead_of_sending(self):
        msgs = [{"date_sent": "Tue, 08 Dec 2026 08:00:00 +0000", "body": "hi"}]
        t = self.make(msgs)
        t.prepare(self.conn, NOW)
        self.assertTrue(t.deliver(self.conn, "digest", NOW).startswith("queued"))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(db.outbox_all(self.conn)), 1)

    def test_no_inbound_ever_means_closed(self):
        t = self.make([])
        t.prepare(self.conn, NOW)
        self.assertFalse(t.window_open(self.conn, NOW))

    def test_new_digest_supersedes_queued_digest(self):
        t = self.make([])
        t.deliver(self.conn, "old digest", NOW)
        t.deliver(self.conn, "new digest", NOW)
        self.assertEqual(db.outbox_all(self.conn), [("digest", "new digest")])

    def test_join_detection_and_expiry_warning(self):
        msgs = [{"date_sent": "Mon, 07 Dec 2026 18:00:00 +0000", "body": "join blue-cat"},
                {"date_sent": "Thu, 10 Dec 2026 08:00:00 +0000", "body": "hi"}]
        t = self.make(msgs)
        t.prepare(self.conn, NOW)
        # joined Dec 7 18:00 + 3d = Dec 10 18:00; at Dec 10 12:00 that's 6h left (< 24h warn)
        lines = t.extra_lines(self.conn, NOW)
        self.assertEqual(len(lines), 1)
        self.assertIn("expires in ~6h", lines[0])
        self.assertIn("re-send your 'join ...' message", lines[0])
        self.assertNotIn("blue-cat", lines[0])  # the code never goes into stored messages
        self.assertIn("EXPIRED", t.extra_lines(self.conn, NOW + timedelta(days=1))[0])

    def test_no_warning_when_far_from_expiry(self):
        msgs = [{"date_sent": "Wed, 09 Dec 2026 18:00:00 +0000", "body": "join blue-cat"}]
        t = self.make(msgs)
        t.prepare(self.conn, NOW)
        self.assertEqual(t.extra_lines(self.conn, NOW), [])

    def test_send_failure_requeues(self):
        msgs = [{"date_sent": "Thu, 10 Dec 2026 08:00:00 +0000", "body": "hi"}]
        t = self.make(msgs)
        t.prepare(self.conn, NOW)

        def boom(method, url, params=None, data=None):
            if method == "GET":
                return {"messages": msgs}
            raise notify.NotifyError("Twilio HTTP 400 - 63015: not joined")
        t._call = boom
        self.assertTrue(t.deliver(self.conn, "d", NOW).startswith("failed"))
        self.assertEqual(len(db.outbox_all(self.conn)), 1)


if __name__ == "__main__":
    unittest.main()
