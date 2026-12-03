import unittest
from datetime import timedelta

from tracker import db, events, rules
from tracker import sync as syncmod
from tracker.config import DEFAULTS
from tracker.stages import normalize
from tracker.util import iso, parse_ts
from tests.fixtures import ME, NOW, assign, comment, day, issue, pr, review


def derive(node, closed=frozenset(), override=None):
    return events.derive(normalize(node, ME), ME, DEFAULTS, set(closed), override)


def kinds(evs):
    return [e.kind for e in evs]


class DeriveTests(unittest.TestCase):
    def test_claim_and_plain_comment(self):
        evs = derive(issue(comments=[comment(ME, day(1), body="Which version?"),
                                     comment(ME, day(2), body="Can I work on this?")]))
        self.assertEqual(kinds(evs), ["COMMENTED", "CLAIMED"])
        claimed = evs[1]
        self.assertTrue(claimed.notify)
        self.assertIn("nudge", claimed.next_step)
        self.assertFalse(evs[0].notify)  # history only

    def test_wider_claim_phrases(self):
        for body in ("I'll take this one", "Please assign me", "Could I work on it?",
                     "I'm interested in working on this", "let me fix this"):
            evs = derive(issue(comments=[comment(ME, day(1), body=body)]))
            self.assertIn("CLAIMED", kinds(evs), body)

    def test_override_claimed_uses_first_comment(self):
        evs = derive(issue(comments=[comment(ME, day(1), body="hmm interesting")]), override="claimed")
        self.assertEqual(kinds(evs), ["CLAIMED"])

    def test_assigned_unassigned_and_actor(self):
        n = issue(comments=[comment(ME, day(1), body="can I work on this")],
                  timeline=[assign(ME, day(2), by="boss"), assign(ME, day(5), by="boss", unassign=True)])
        evs = derive(n)
        self.assertEqual(kinds(evs), ["CLAIMED", "ASSIGNED", "UNASSIGNED"])
        self.assertEqual(evs[1].actor, "boss")
        self.assertIn("Open a PR by", evs[1].next_step)

    def test_claim_lost_only_after_my_claim(self):
        early = issue(comments=[comment(ME, day(3), body="can I work on this")],
                      timeline=[assign("other", day(1))])
        self.assertNotIn("CLAIM_LOST", kinds(derive(early)))
        late = issue(comments=[comment(ME, day(1), body="can I work on this")],
                     timeline=[assign("other", day(3))])
        lost = [e for e in derive(late) if e.kind == "CLAIM_LOST"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0].actor, "other")

    def test_pr_lifecycle(self):
        n = pr(state="MERGED", closes=[7], created=day(1), last_commit=day(4), merged=day(6),
               reviews=[review("maint", day(2), "CHANGES_REQUESTED"),
                        review("maint", day(5), "APPROVED")])
        evs = derive(n)
        self.assertEqual(kinds(evs), ["PR_OPENED", "PUSHED", "CHANGES_REQUESTED", "APPROVED", "MERGED"])
        self.assertEqual(evs[0].detail, "Fixes #7")
        self.assertEqual(evs[-1].at, day(6))
        self.assertFalse(evs[1].notify)

    def test_pr_closed_unmerged(self):
        self.assertIn("PR_CLOSED", kinds(derive(pr(state="CLOSED", closed=day(5)))))

    def test_issue_closed_by_my_pr(self):
        n = issue(number=7, state="CLOSED", closed=day(6), assignees=[ME], assigned={ME: day(1)})
        closed = [e for e in derive(n, closed={"vacanza/holidays#7"}) if e.kind == "ISSUE_CLOSED"]
        self.assertEqual(closed[0].detail, "Closed by your PR")

    def test_replies(self):
        n = issue(comments=[
            comment("maint", day(0), assoc="MEMBER", body="before I joined"),
            comment(ME, day(1), body="can I work on this"),
            comment("bot", day(2), bot=True),
            comment("maint", day(3), assoc="MEMBER", body="sure"),
            comment("rando", day(4)),
        ])
        replies = [e for e in derive(n) if e.kind == "NEW_REPLY"]
        self.assertEqual([(e.actor, e.detail) for e in replies], [("maint", "maintainer"), ("rando", "")])

    def test_following_thread_only_maintainer_replies(self):
        n = issue(comments=[comment(ME, day(1), body="which version?"),
                            comment("rando", day(2)), comment("maint", day(3), assoc="OWNER")])
        replies = [e.actor for e in derive(n) if e.kind == "NEW_REPLY"]
        self.assertEqual(replies, ["maint"])


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.nodes = [issue(comments=[comment(ME, day(1), body="can I work on this")])]
        self.graphql = lambda query, **v: {"search": {"nodes": self.nodes}}

    def sync(self, now):
        syncmod.sync(self.conn, ME, now, graphql=self.graphql)
        return db.pending_events(self.conn)

    def test_first_sync_is_silent_history(self):
        self.assertEqual(self.sync(NOW), [])
        self.assertEqual(len(db.list_events(self.conn)), 1)  # CLAIMED stored as history

    def test_new_activity_after_baseline_notifies_once(self):
        self.sync(NOW)
        later = NOW + timedelta(hours=2)
        self.nodes[0]["comments"]["nodes"].append(
            comment("maint", iso(NOW + timedelta(hours=1)), assoc="MEMBER", body="go ahead"))
        self.nodes[0]["timelineItems"]["nodes"].append(assign(ME, iso(NOW + timedelta(hours=1))))
        pending = self.sync(later)
        self.assertEqual(sorted(e["kind"] for e in pending), ["ASSIGNED", "NEW_REPLY"])
        # Same snapshot again: nothing new.
        db.mark_events_sent(self.conn, [e["dedupe"] for e in pending])
        self.assertEqual(self.sync(later + timedelta(hours=1)), [])

    def test_new_item_after_baseline_notifies(self):
        self.sync(NOW)
        t = NOW + timedelta(hours=1)
        self.nodes.append(issue(number=2, comments=[comment(ME, iso(t), body="I'd like to work on this")]))
        pending = self.sync(t + timedelta(minutes=30))
        self.assertEqual([(e["kind"], e["item_key"]) for e in pending], [("CLAIMED", "vacanza/holidays#2")])

    def test_claim_not_repeated_when_first_comment_scrolls_away(self):
        self.nodes[0]["comments"]["nodes"].append(
            comment(ME, day(3), body="can I work on this? (bump)"))
        self.sync(NOW)
        del self.nodes[0]["comments"]["nodes"][0]  # oldest comment leaves the fetched window
        pending = self.sync(NOW + timedelta(hours=1))
        self.assertNotIn("CLAIMED", [e["kind"] for e in pending])


class ReminderTests(unittest.TestCase):
    def claim_alerts(self, now):
        it = normalize(issue(comments=[comment(ME, day(0), body="can I work on this")]), ME)
        return rules.evaluate(it, ME, DEFAULTS, now, set())

    def test_reminders_repeat_escalate_and_cap(self):
        first = self.claim_alerts(parse_ts(day(4)))[0]
        second = self.claim_alerts(parse_ts(day(8)))[0]
        capped = self.claim_alerts(parse_ts(day(28)))[0]
        self.assertEqual((first.nth, second.nth, capped.nth), (1, 2, 3))
        self.assertNotEqual(first.dedupe, second.dedupe)
        self.assertIn("Nudge once", first.message)
        self.assertIn("Move on", capped.message)
        # Past the cap the dedupe key stops changing, so nothing more is sent.
        self.assertEqual(capped.dedupe, self.claim_alerts(parse_ts(day(29)))[0].dedupe)

    def test_fractional_threshold(self):
        self.assertIsNone(rules.reminder("changes_idle", 1.4, 1.5, 3))
        self.assertEqual(rules.reminder("changes_idle", 1.6, 1.5, 3)[0], 1)
        nth, text = rules.reminder("changes_idle", 4.6, 1.5, 3)
        self.assertEqual(nth, 3)
        self.assertIn("4.5d", text)

    def test_not_due_before_threshold(self):
        self.assertEqual(self.claim_alerts(parse_ts(day(3))), [])


if __name__ == "__main__":
    unittest.main()
