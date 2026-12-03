import unittest

from tracker import db, digest, events, rules
from tracker import sync as syncmod
from tracker.config import DEFAULTS
from tracker.stages import normalize
from tracker.util import parse_ts
from tests.fixtures import ME, NOW, check, comment, day, issue, pr


def derive(node):
    return events.derive(normalize(node, ME), ME, DEFAULTS, set())


def of(evs, kind):
    return [e for e in evs if e.kind == kind]


class CheckFailureTests(unittest.TestCase):
    def test_failed_checks_make_one_event_with_names_and_link(self):
        n = pr(checks=[check("tests", "FAILURE"), check("lint", "TIMED_OUT"), check("docs", "SUCCESS")])
        ev = of(derive(n), "CI_FAILED")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0].detail, "tests, lint")
        self.assertEqual(ev[0].link, "https://github.com/o/r/runs/tests")
        self.assertTrue(ev[0].notify)

    def test_passing_cancelled_pending_and_approval_waiting_are_not_failures(self):
        n = pr(checks=[check("a", "SUCCESS"), check("b", "CANCELLED"), check("c", None),
                       check("d", "ACTION_REQUIRED")])
        self.assertEqual(of(derive(n), "CI_FAILED"), [])

    def test_old_style_status_failure_counts(self):
        status = {"__typename": "StatusContext", "context": "ci/circle", "state": "FAILURE",
                  "createdAt": day(3), "targetUrl": "https://ci/1"}
        self.assertEqual(of(derive(pr(checks=[status])), "CI_FAILED")[0].detail, "ci/circle")

    def test_not_for_other_peoples_or_closed_prs(self):
        fail = [check("tests", "FAILURE")]
        self.assertEqual(of(derive(pr(author="someone", checks=fail)), "CI_FAILED"), [])
        self.assertEqual(of(derive(pr(state="CLOSED", checks=fail)), "CI_FAILED"), [])

    def test_once_per_commit_and_again_for_a_new_commit(self):
        first = of(derive(pr(sha="aaa", checks=[check("tests", "FAILURE", day(3))])), "CI_FAILED")[0]
        rerun = of(derive(pr(sha="aaa", checks=[check("tests", "FAILURE", day(5))])), "CI_FAILED")[0]
        newer = of(derive(pr(sha="bbb", checks=[check("tests", "FAILURE", day(6))])), "CI_FAILED")[0]
        self.assertEqual(first.dedupe, rerun.dedupe)
        self.assertNotEqual(first.dedupe, newer.dedupe)

    def test_shows_in_digest_alerts(self):
        item = normalize(pr(created=day(8), checks=[check("tests", "FAILURE")]), ME)
        kinds = [a.kind for a in rules.collapse(rules.evaluate(item, ME, DEFAULTS, NOW, set()))]
        self.assertEqual(kinds, ["ci_failed"])


class BotCommentTests(unittest.TestCase):
    def test_bot_on_my_pr_is_its_own_event_and_not_a_human_reply(self):
        n = pr(comments=[comment("codecov", day(4), bot=True, url="https://x/c1")])
        evs = derive(n)
        self.assertEqual([e.actor for e in of(evs, "BOT_COMMENT")], ["codecov"])
        self.assertEqual(of(evs, "NEW_REPLY"), [])
        # a bot must not count as a review for the "no review" reminder
        item = normalize(pr(created=day(0), comments=[comment("codecov", day(4), bot=True)]), ME)
        self.assertIn("pr_no_review", [a.kind for a in rules.evaluate(item, ME, DEFAULTS, NOW, set())])

    def test_no_bot_alerts_on_threads_you_only_follow(self):
        n = issue(comments=[comment(ME, day(1), body="which version?"), comment("stale", day(2), bot=True)])
        self.assertEqual(of(derive(n), "BOT_COMMENT"), [])

    def test_message_groups_bot_comments_with_links(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        n = pr(created=day(2), comments=[comment("coderabbitai", day(4), bot=True, url="https://x/1"),
                                         comment("codecov", day(5), bot=True, url="https://x/2")],
               checks=[check("tests", "FAILURE", day(5))])
        syncmod.record(conn, [], parse_ts(day(0)))
        syncmod.record(conn, derive(n), NOW)
        text = digest.updates_message(db.pending_events(conn), [], NOW)
        self.assertIn("🤖 *2 bot comments*", text)
        self.assertIn("from coderabbitai, codecov", text)
        self.assertIn("[Comment](https://x/2)", text)
        self.assertIn("❌ *CI failed on your PR*", text)
        self.assertIn("[Failed check](https://github.com/o/r/runs/tests)", text)
        self.assertIn("/pull/10/checks)", text)


if __name__ == "__main__":
    unittest.main()
