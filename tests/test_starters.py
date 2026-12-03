import unittest
from datetime import timedelta

from tracker import db, digest, starters
from tracker import sync as syncmod
from tracker.config import DEFAULTS
from tracker.util import iso
from tests.fixtures import NOW


def raw(n, created="2026-12-09T00:00:00Z", comments=0, pull=False):
    d = {"number": n, "title": f"Starter {n}", "html_url": f"https://github.com/o/r/issues/{n}",
         "comments": comments, "created_at": created, "updated_at": created,
         "labels": [{"name": "good first issue"}], "user": {"login": "maint"}}
    if pull:
        d["pull_request"] = {}
    return d


class StarterTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        for r in ("o/r", "o/s", "o/t"):
            db.add_repo(self.conn, r, iso(NOW))
        self.results = {"o/r": [raw(1)], "o/s": [], "o/t": []}
        self.cfg = {**DEFAULTS, "finder": {**DEFAULTS["finder"], "scan_per_run": 3}}

    def search(self, q, per_page=50):
        repo = q.split()[0].removeprefix("repo:")
        return self.results[repo]

    def scan(self, now, skip=frozenset()):
        return starters.scan(self.conn, self.cfg, now, set(skip), search=self.search,
                             sleep=lambda s: None, log=lambda *a: None)

    def test_rotation(self):
        self.assertEqual(starters.next_batch(["a", "b", "c"], 0, 2), (["a", "b"], 2))
        self.assertEqual(starters.next_batch(["a", "b", "c"], 2, 2), (["c", "a"], 1))
        self.assertEqual(starters.next_batch([], 5, 2), ([], 0))

    def test_first_scan_is_silent_then_new_issue_alerts_once(self):
        self.assertEqual(self.scan(NOW), [])
        self.results["o/r"] = [raw(1), raw(2, comments=1)]
        found = self.scan(NOW + timedelta(minutes=20))
        self.assertEqual([e.item_key for e in found], ["o/r#2"])
        self.assertIn("good first issue", found[0].detail)
        self.assertEqual(self.scan(NOW + timedelta(minutes=40)), [])

    def test_taken_issue_drops_off_and_alerts_again_if_freed(self):
        self.scan(NOW)
        self.results["o/r"] = []
        self.scan(NOW + timedelta(minutes=20))
        self.assertEqual(db.open_starters(self.conn), [])
        self.results["o/r"] = [raw(1)]
        self.assertEqual([e.item_key for e in self.scan(NOW + timedelta(minutes=40))], ["o/r#1"])

    def test_rate_limit_stops_scan_and_retries_that_repo_next(self):
        from tracker import gh

        def limited(q, per_page=50):
            if "o/s" in q:
                raise gh.GhError("gh: You have exceeded a secondary rate limit (HTTP 403)")
            return []
        starters.scan(self.conn, self.cfg, NOW, set(), search=limited, sleep=lambda s: None,
                      log=lambda *a: None)
        self.assertEqual(db.kv_get(self.conn, "scan_cursor"), "1")  # o/s is next
        self.assertIsNone(db.kv_get(self.conn, "scanned:o/t"))      # never tried after the stop

    def test_skips_prs_and_items_you_already_track(self):
        self.scan(NOW)
        self.results["o/r"] = [raw(1), raw(3), raw(4, pull=True)]
        self.assertEqual(self.scan(NOW + timedelta(minutes=20), skip={"o/r#3"}), [])

    def test_alert_goes_through_event_pipeline_with_links(self):
        self.scan(NOW)
        self.results["o/r"] = [raw(1), raw(2)]
        later = NOW + timedelta(minutes=20)
        syncmod.record(self.conn, self.scan(later), later)
        pending = db.pending_events(self.conn)
        self.assertEqual([e["kind"] for e in pending], ["NEW_STARTER"])
        text = digest.updates_message(pending, [], later)
        self.assertIn("🆕 *New starter issue*", text)
        self.assertIn("[Issue #2](https://github.com/o/r/issues/2)", text)
        self.assertIn("[Good first issues](https://github.com/o/r/issues?q=", text)


if __name__ == "__main__":
    unittest.main()
