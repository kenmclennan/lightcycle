import subprocess
import unittest
from unittest.mock import patch

from lightcycle.adapters.github import GitHubEventsAdapter
from lightcycle.ports.github import ReadFailure

PR = "https://github.com/acme/app/pull/7"


class TestClosePr(unittest.TestCase):
    def close(self, state, view_rc=0, close_rc=0):
        calls = []

        def run(argv, *args, **kwargs):
            calls.append(list(argv))
            if argv[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(
                    argv, view_rc, stdout='{"state": "%s"}' % state, stderr="view boom")
            return subprocess.CompletedProcess(argv, close_rc, stdout="", stderr="close boom")

        with patch("lightcycle.adapters.github.run_in_group", side_effect=run):
            result = GitHubEventsAdapter().close_pr(PR, "why")
        return result, [c for c in calls if c[:3] == ["gh", "pr", "close"]]

    def test_an_open_pr_is_closed_with_the_comment(self):
        result, closes = self.close("OPEN")
        self.assertEqual(result, "OPEN")
        self.assertEqual(closes, [["gh", "pr", "close", PR, "--comment", "why"]])

    def test_a_pr_not_open_is_left_alone(self):
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state=state):
                self.assertEqual(self.close(state), (state, []))

    def test_a_failed_read_is_a_read_failure(self):
        result, closes = self.close("OPEN", view_rc=1)
        self.assertIsInstance(result, ReadFailure)
        self.assertEqual(closes, [])

    def test_a_failed_close_is_a_read_failure(self):
        result, _closes = self.close("OPEN", close_rc=1)
        self.assertEqual(result, ReadFailure(1, "close boom"))


if __name__ == "__main__":
    unittest.main()
