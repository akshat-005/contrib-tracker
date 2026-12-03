import unittest
from types import SimpleNamespace
from unittest import mock

from tracker import gh


def proc(code, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class GhRetryTests(unittest.TestCase):
    @mock.patch("tracker.gh.time.sleep")
    @mock.patch("tracker.gh.subprocess.run")
    def test_retries_transient_502_then_succeeds(self, run, sleep):
        run.side_effect = [proc(1, err="gh: HTTP 502"), proc(0, out='{"login": "x"}')]
        self.assertEqual(gh.whoami(), "x")
        self.assertEqual(run.call_count, 2)

    @mock.patch("tracker.gh.time.sleep")
    @mock.patch("tracker.gh.subprocess.run")
    def test_does_not_retry_rate_limit(self, run, sleep):
        run.return_value = proc(1, err="gh: You have exceeded a secondary rate limit (HTTP 403)")
        with self.assertRaises(gh.GhError):
            gh.whoami()
        self.assertEqual(run.call_count, 1)

    @mock.patch("tracker.gh.time.sleep")
    @mock.patch("tracker.gh.subprocess.run")
    def test_gives_up_after_retries(self, run, sleep):
        run.return_value = proc(1, err="gh: HTTP 503")
        with self.assertRaises(gh.GhError):
            gh.whoami()
        self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
