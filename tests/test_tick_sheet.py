import copy
import json
import unittest
from datetime import timedelta

from tracker import db, forks, notify, sheet, tick
from tracker.config import DEFAULTS
from tracker.digest import chunks
from tracker.util import iso, parse_ts
from tests.fixtures import ME, NOW, assign, comment, day, fork, issue, pr, review


class FakeNotifier:
    name = "fake"

    def __init__(self):
        self.sent = []

    def prepare(self, conn, now):
        pass

    def extra_lines(self, conn, now):
        return []

    def deliver(self, conn, text, now, kind="digest"):
        self.sent.append(text)
        return "sent"


class ForkTests(unittest.TestCase):
    SINCE = parse_ts("2026-12-01")

    def status(self, f, prs=(), ahead=0, now=NOW):
        return forks.classify(forks.normalize_fork(f), set(prs), self.SINCE, now, 3,
                              lambda repo, base, head: ahead)

    def test_classification(self):
        self.assertEqual(self.status(fork("me-dev/a", "up/a", "2026-11-20T00:00:00Z")), "pre_existing")
        self.assertEqual(self.status(fork("me-dev/a", "up/a", day(1)), prs={"up/a"}), "pr_opened")
        self.assertEqual(self.status(fork("me-dev/a", "up/a", day(1), branches=2)), "branch_created")
        self.assertEqual(self.status(fork("me-dev/a", "up/a", day(8))), "new")
        self.assertEqual(self.status(fork("me-dev/a", "up/a", day(1)), ahead=2), "commits")
        self.assertEqual(self.status(fork("me-dev/a", "up/a", day(1))), "idle")

    def test_compare_uses_cross_repo_refs(self):
        seen = []
        forks.classify(forks.normalize_fork(fork("me-dev/a", "up/a", day(1))), set(), self.SINCE,
                       NOW, 3, lambda repo, base, head: seen.append((repo, base, head)) or 0)
        self.assertEqual(seen, [("up/a", "up:main", "me-dev:main")])

    def test_idle_fork_reminder_repeats(self):
        f = {**forks.normalize_fork(fork("me-dev/a", "up/a", day(0))), "status": "idle"}
        a = forks.fork_alerts([f], DEFAULTS, NOW)[0]  # 9 days old, threshold 3 -> 3rd reminder
        self.assertEqual((a.kind, a.nth), ("fork_idle", 3))
        self.assertIn("Delete it", a.message)


class TickTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.nodes = [
            issue(number=1, comments=[comment(ME, day(1), body="can I work on this")]),
            pr(number=10, closes=[1], created=day(2), last_commit=day(2)),
        ]
        self.forks = [fork("me-dev/holidays", "vacanza/holidays", day(1)),
                      fork("me-dev/other", "up/other", day(9))]

        def graphql(query, **v):
            if "user(login" in query:
                assert v == {"login": ME}
                return {"user": {"repositories": {"nodes": self.forks}}}
            return {"search": {"nodes": self.nodes}}
        self.graphql = graphql
        self.pushed = []
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["forks"]["since"] = "2026-12-01"

    def run_tick(self, now, dry_run=False):
        n = FakeNotifier()
        status = tick.run(self.conn, self.cfg, ME, now, n, graphql=self.graphql,
                          compare=lambda *a: 0, sheet_push=self.pushed.append,
                          dry_run=dry_run, log=lambda *a: None)
        return status, n.sent

    def test_end_to_end(self):
        # First run: history is silent, but a due reminder (PR unreviewed 8d) still goes out.
        status, sent = self.run_tick(NOW)
        self.assertEqual(status, "sent")
        self.assertIn("Reminder 1/3", sent[0])
        self.assertEqual(len(self.pushed), 1)

        # Maintainer requests changes an hour later.
        later = NOW + timedelta(hours=1)
        self.nodes[1]["reviews"]["nodes"].append(review("maint", iso(NOW + timedelta(minutes=30)),
                                                        "CHANGES_REQUESTED"))
        self.nodes[1]["reviewDecision"] = "CHANGES_REQUESTED"
        status, sent = self.run_tick(later)
        self.assertIn("Changes requested", sent[0])
        self.assertIn("by [maint](https://github.com/maint)", sent[0])
        self.assertIn("[Files](https://github.com/vacanza/holidays/pull/10/files)", sent[0])
        self.assertIn("[Repo](https://github.com/vacanza/holidays)", sent[0])
        self.assertIn("➡️ Push fixes by", sent[0])
        self.assertIn("https://github.com/vacanza/holidays/pull/10", sent[0])

        # Nothing new: no message.
        status, sent = self.run_tick(later + timedelta(minutes=30))
        self.assertEqual((status, sent), ("no new updates", []))

    def test_dry_run_marks_nothing(self):
        self.run_tick(NOW, dry_run=True)
        status, sent = self.run_tick(NOW)
        self.assertEqual(status, "sent")  # the reminder was still pending after the dry run
        self.assertEqual(self.pushed and len(self.pushed), 1)  # dry run did not push the sheet

    def test_fork_statuses(self):
        self.run_tick(NOW)
        # holidays fork has my PR upstream; the other one is a day old, so not nagged yet.
        self.assertEqual([f["status"] for f in db.forks(self.conn)], ["pr_opened", "new"])

    def test_message_groups_replies_and_fits_whatsapp(self):
        self.run_tick(NOW)
        later = NOW + timedelta(hours=3)
        for i in range(3):
            self.nodes[0]["comments"]["nodes"].append(
                comment("maint", iso(NOW + timedelta(hours=1, minutes=i)), assoc="MEMBER",
                        url=f"https://github.com/vacanza/holidays/issues/1#issuecomment-{i}"))
        status, sent = self.run_tick(later)
        self.assertIn("3 new replies", sent[0])
        self.assertIn("latest from [maint](https://github.com/maint) (maintainer)", sent[0])
        # The newest comment's own link comes first, so one tap lands on it.
        self.assertIn("🔗 [Comment](https://github.com/vacanza/holidays/issues/1#issuecomment-2)", sent[0])
        self.assertTrue(all(len(c) <= 1500 for c in chunks(sent[0])))


class FlushTests(unittest.TestCase):
    """A message queued while the 24h window was closed must go out once you say hi."""

    def test_queued_message_sent_when_window_opens_with_nothing_new(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        inbound, sent = [], []

        def call(method, url, params=None, data=None):
            if method == "GET":
                return {"messages": inbound}
            sent.append(data["Body"])
            return {"sid": "SM1"}
        env = {"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t",
               "TWILIO_WHATSAPP_FROM": "whatsapp:+1", "TWILIO_WHATSAPP_TO": "whatsapp:+2"}
        n = notify.TwilioWhatsApp(DEFAULTS, env=env, call=call, sleep=lambda s: None)
        empty = lambda query, **v: ({"user": {"repositories": {"nodes": []}}} if "user(login" in query
                                    else {"search": {"nodes": []}})

        db.outbox_push(conn, "updates", "maintainer replied overnight", iso(NOW))
        inbound.append({"date_sent": "Thu, 10 Dec 2026 13:00:00 +0000", "body": "hi"})
        later = NOW + timedelta(hours=2)
        n.prepare(conn, later)
        status = tick.run(conn, DEFAULTS, ME, later, n, graphql=empty, log=lambda *a: None)
        self.assertEqual(status, "no new updates")
        self.assertEqual(sent, ["maintainer replied overnight"])
        self.assertEqual(db.outbox_all(conn), [])


class SheetTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        nodes = [
            issue(number=1, comments=[comment(ME, day(1), body="can I work on this")],
                  assignees=[ME], timeline=[assign(ME, day(2))]),
            pr(number=10, closes=[1], created=day(3), last_commit=day(3)),
            issue(number=3, comments=[comment(ME, day(1), body="=HYPERLINK(\"x\") which version?")]),
        ]
        nodes[2]["title"] = "=cmd|' /C calc'!A0"
        from tracker import sync as syncmod
        syncmod.sync(self.conn, ME, NOW, graphql=lambda query, **v: {"search": {"nodes": nodes}})
        db.set_field(self.conn, "vacanza/holidays#1", "note", "talked to maint on discord")
        self.tabs = tick.build_tabs(self.conn, DEFAULTS, ME, NOW)

    def test_tabs_and_shapes(self):
        self.assertEqual(list(self.tabs), ["Items", "Events", "Forks", "Orgs", "Starter issues"])
        for name, table in self.tabs.items():
            width = len(table[0])
            self.assertTrue(all(len(r) == width for r in table), name)

    def test_item_row_content(self):
        header, *rows = self.tabs["Items"]
        row = dict(zip(header, next(r for r in rows if r[0] == "vacanza/holidays#1")))
        self.assertEqual(row["Org"], "vacanza")
        self.assertEqual(row["Status"], "has_pr")
        self.assertIn("#10 (open)", row["PR"])
        self.assertTrue(row["Claimed"] and row["Assigned"])
        self.assertIn("Assigned to you", row["History"])
        self.assertEqual(row["My notes"], "talked to maint on discord")

    def test_formula_injection_is_neutralised(self):
        titles = [r[5] for r in self.tabs["Items"][1:]]
        self.assertIn("'=cmd|' /C calc'!A0", titles)

    def test_orgs_tab(self):
        header, *rows = self.tabs["Orgs"]
        row = dict(zip(header, rows[0]))
        self.assertEqual((row["Org"], row["Issues claimed"], row["PRs opened"]), ("vacanza", 1, 1))

    def test_push_sends_secret_in_body_not_url(self):
        calls = []
        sheet.push(self.tabs, "https://script.google.com/macros/s/X/exec", "s3cret",
                   post=lambda url, body: calls.append((url, body)) or {"ok": True})
        url, body = calls[0]
        self.assertNotIn("s3cret", url)
        payload = json.loads(body)
        self.assertEqual(payload["secret"], "s3cret")
        self.assertEqual(payload["notes_col"], "My notes")

    def test_push_error_is_raised(self):
        with self.assertRaises(sheet.SheetError):
            sheet.push(self.tabs, "u", "s", post=lambda url, body: {"ok": False, "error": "bad secret"})


if __name__ == "__main__":
    unittest.main()
