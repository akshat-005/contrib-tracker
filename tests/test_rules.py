import unittest

from tracker import rules
from tracker.config import DEFAULTS
from tracker.stages import derive_stage, normalize, pr_closed_issues
from tests.fixtures import ME, NOW, comment, day, issue, pr, review

CFG = DEFAULTS


def alerts_for(node, closed=frozenset()):
    return rules.evaluate(normalize(node, ME), ME, CFG, NOW, set(closed))


def kinds(alerts):
    return {a.kind for a in alerts}


class StageTests(unittest.TestCase):
    def stage(self, node, closed=()):
        return derive_stage(normalize(node, ME), ME, set(closed))

    def test_issue_claimed_by_comment(self):
        n = issue(comments=[comment(ME, day(1), body="Hi, can I work on this?")])
        self.assertEqual(self.stage(n), "claimed")

    def test_plain_question_is_not_a_claim(self):
        n = issue(comments=[comment(ME, day(1), body="Which Python version is affected?")])
        self.assertEqual(self.stage(n), "following")

    def test_assigned_then_has_pr(self):
        n = issue(number=5, assignees=[ME])
        self.assertEqual(self.stage(n), "assigned")
        self.assertEqual(self.stage(n, closed={"vacanza/holidays#5"}), "has_pr")

    def test_pr_stages(self):
        self.assertEqual(self.stage(pr()), "pr_open")
        self.assertEqual(self.stage(pr(draft=True)), "assigned")
        self.assertEqual(self.stage(pr(decision="CHANGES_REQUESTED")), "changes_requested")
        self.assertEqual(self.stage(pr(decision="APPROVED")), "approved")
        self.assertEqual(self.stage(pr(state="MERGED")), "merged")
        self.assertEqual(self.stage(pr(state="CLOSED")), "closed")
        self.assertEqual(self.stage(pr(author="someone")), "following")

    def test_pr_closed_issues_only_counts_my_live_prs(self):
        items = [normalize(pr(closes=[7]), ME), normalize(pr(number=11, closes=[8], state="CLOSED"), ME),
                 normalize(pr(number=12, author="x", closes=[9]), ME)]
        self.assertEqual(pr_closed_issues(items, ME), {"vacanza/holidays#7"})


class RuleTests(unittest.TestCase):
    def test_reply_needed_when_maintainer_replies_after_my_comment(self):
        n = issue(comments=[comment(ME, day(5), body="I'd like to work on this"),
                            comment("maint", day(7), assoc="MEMBER", body="go ahead")])
        a = alerts_for(n)
        self.assertEqual(kinds(a), {"reply_needed"})
        self.assertIn("maintainer", a[0].message)
        self.assertEqual(a[0].severity, 3)

    def test_no_reply_needed_when_i_spoke_last(self):
        n = issue(comments=[comment("maint", day(5), assoc="MEMBER"), comment(ME, day(6))])
        self.assertNotIn("reply_needed", kinds(alerts_for(n)))

    def test_bots_are_ignored(self):
        n = issue(comments=[comment(ME, day(5), body="can I work on this"),
                            comment("github-actions", day(6), bot=True)])
        self.assertNotIn("reply_needed", kinds(alerts_for(n)))

    def test_following_thread_only_alerts_on_maintainers(self):
        n = issue(comments=[comment(ME, day(5), body="Which version?"),
                            comment("random", day(6), assoc="NONE")])
        self.assertEqual(alerts_for(n), [])

    def test_claim_stale_after_threshold(self):
        n = issue(comments=[comment(ME, day(2), body="Can I work on this?")])
        a = alerts_for(n)
        self.assertEqual(kinds(a), {"claim_stale"})
        self.assertTrue(a[0].draft)

    def test_claim_not_stale_yet(self):
        n = issue(comments=[comment(ME, day(8), body="Can I work on this?")])
        self.assertEqual(alerts_for(n), [])

    def test_claim_lost_when_someone_else_assigned(self):
        n = issue(assignees=["other"], comments=[comment(ME, day(2), body="Can I work on this?")])
        self.assertEqual(kinds(alerts_for(n)), {"claim_lost"})

    def test_assigned_no_pr_and_suppressed_by_linked_pr(self):
        n = issue(number=5, assignees=[ME], assigned={ME.lower(): day(1)})
        self.assertEqual(kinds(alerts_for(n)), {"assigned_no_pr"})
        self.assertEqual(alerts_for(n, closed={"vacanza/holidays#5"}), [])

    def test_assigned_recently_is_fine(self):
        n = issue(number=5, assignees=[ME], assigned={ME.lower(): day(8)})
        self.assertEqual(alerts_for(n), [])

    def test_pr_no_review(self):
        a = alerts_for(pr(created=day(1)))
        self.assertEqual(kinds(a), {"pr_no_review"})

    def test_draft_pr_never_pinged_for_review(self):
        self.assertEqual(alerts_for(pr(created=day(1), draft=True)), [])

    def test_changes_requested_idle(self):
        n = pr(decision="CHANGES_REQUESTED", last_commit=day(2), created=day(2),
               reviews=[review("maint", day(5), "CHANGES_REQUESTED")])
        self.assertIn("changes_idle", kinds(alerts_for(n)))

    def test_changes_requested_but_i_pushed_since(self):
        n = pr(decision="CHANGES_REQUESTED", last_commit=day(8), created=day(2),
               reviews=[review("maint", day(5), "CHANGES_REQUESTED")])
        self.assertNotIn("changes_idle", kinds(alerts_for(n)))

    def test_merge_conflict(self):
        n = pr(mergeable="CONFLICTING", created=day(8), last_commit=day(8))
        self.assertIn("merge_conflict", kinds(alerts_for(n)))

    def test_reviewer_comment_after_my_push_needs_reply(self):
        n = pr(created=day(2), last_commit=day(6),
               reviews=[review("maint", day(7), "COMMENTED")])
        self.assertIn("reply_needed", kinds(alerts_for(n)))

    def test_closed_and_merged_items_are_silent(self):
        self.assertEqual(alerts_for(pr(state="MERGED", created=day(0))), [])
        self.assertEqual(alerts_for(issue(state="CLOSED")), [])

    def test_collapse_keeps_most_urgent_per_item(self):
        n = pr(decision="CHANGES_REQUESTED", last_commit=day(2), created=day(2),
               reviews=[review("maint", day(5), "CHANGES_REQUESTED")])
        out = rules.collapse(alerts_for(n))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].kind, "reply_needed")


if __name__ == "__main__":
    unittest.main()
