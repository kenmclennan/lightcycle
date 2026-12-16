import json
import subprocess
import unittest
from unittest.mock import patch

from lightcycle.adapters.github import GitHubEventsAdapter
from tests.support import hermetic_env

_UNREACHABLE = "http://127.0.0.1:9"

_PR = "https://github.com/acme/widget/pull/1"

_FLAG_ERRORS = ("unknown shorthand flag", "unknown flag", "unknown command")

_OVER_CAP_COMPARE = json.dumps({
    "count": 300, "paths": ["f%d" % i for i in range(300)], "base_tree": "basetree",
})


def _captured_argvs():
    adapter = GitHubEventsAdapter()
    calls = []
    closing = []

    def _record(argv, *a, **kw):
        calls.append(list(argv))
        stdout = '{"headRefOid": "deadbeef"}' if "headRefOid" in argv else ""
        if argv[:3] == ["gh", "pr", "view"] and argv[-1] == "state" and closing:
            stdout = '{"state": "OPEN"}'
        if argv[:2] == ["git", "ls-remote"]:
            stdout = "%s\t%s\n" % ("c" * 40, argv[-1])
        if ".default_branch" in argv:
            stdout = "main\n"
        if any("/check-runs?" in a for a in argv):
            stdout = '{"id": 7, "conclusion": "cancelled", "total": 1}'
        if any("/compare/" in a for a in argv):
            stdout = _OVER_CAP_COMPARE
        if any("/git/commits/" in a for a in argv):
            stdout = "headtree\n"
        if any("/git/trees/" in a for a in argv):
            stdout = '{"truncated": false, "entries": []}'
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    with patch("lightcycle.adapters.github.run_in_group", side_effect=_record):
        adapter.is_merged(_PR)
        adapter.is_closed_unmerged(_PR)
        adapter.last_push_time(_PR)
        adapter.comments_since(_PR, 0.0)
        adapter.pull_comments(_PR, 0.0)
        adapter.reviews(_PR, 0.0)
        adapter.head_sha(_PR)
        adapter.changed_files(_PR, "deadbeef")
        adapter.check_runs(_PR, "deadbeef")
        adapter.pr_workflow_runs(_PR, "deadbeef")
        adapter.requires_up_to_date("acme/widget@main")
        adapter.required_checks("acme/widget@main")
        adapter.update_branch(_PR, "deadbeef")
        adapter.list_prs("acme/widget", 0.0)
        adapter.repo_inline_comments("acme/widget", 0.0)
        adapter.branch_tip("acme/widget", "main")
        adapter.pr_view(_PR)
        adapter.changed_files(_PR, "deadbeef", "main")
        adapter.own_files(_PR, "deadbeef")
        adapter.base_copies(_PR, "deadbeef", frozenset({"a/b c.py"}))
        closing.append(True)
        adapter.close_pr(_PR, "reset")

    return [c for c in calls if c and c[0] == "gh"]


class TestEveryGhArgvParses(unittest.TestCase):
    def test_gh_accepts_every_flag_the_adapter_passes(self):
        argvs = _captured_argvs()
        self.assertTrue(argvs)
        self.assertTrue(any("/repos/acme/widget/commits/deadbeef" in a for argv in argvs for a in argv))
        self.assertTrue(any("/git/trees/" in a for argv in argvs for a in argv))
        self.assertTrue(any("/check-runs/7/annotations" in a for argv in argvs for a in argv))
        self.assertTrue(
            any("/repos/acme/widget/git/commits/deadbeef" in a for argv in argvs for a in argv)
        )

        rejected = []
        with hermetic_env.allow_real_gh() as env:
            env.update(GH_TOKEN="offline", HTTPS_PROXY=_UNREACHABLE, HTTP_PROXY=_UNREACHABLE,
                       NO_PROXY="")
            probe = subprocess.run(
                ["gh", "api", "--no-such-flag"], capture_output=True, text=True, env=env)
            self.assertIn("unknown flag", probe.stderr)
            for argv in argvs:
                result = subprocess.run(argv, capture_output=True, text=True, env=env)
                stderr = result.stderr.lower()
                if any(err in stderr for err in _FLAG_ERRORS):
                    rejected.append((argv, result.stderr.splitlines()[0]))

        self.assertEqual(rejected, [])


if __name__ == "__main__":
    unittest.main()
