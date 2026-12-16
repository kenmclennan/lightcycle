import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from lightcycle import cli
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.commands import context
from lightcycle.domain.work import worker_permitted
from tests.support.fake_fs import FakeFs
from tests.support.fake_git import FakeGit
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.null_collaborators import NoFlow

PR = "https://github.com/acme/app/pull/7"


class _Config:
    def shutdown_grace_seconds(self):
        return 1

    def spawn_id(self):
        return None

    def max_title_length(self):
        return 200


class _Container:
    def __init__(self, store, github):
        self.store = store
        self.github = github
        self.workers = FakeWorkers()
        self.config = _Config()
        self.clock = lambda: 0.0
        self.sleep = lambda seconds: None
        self.git = None
        self.fs = None
        self.workflow_source = None
        self.workflow_bundle = None
        self.scaffold = None


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.cmd_reset(list(args)) or 0
    return rc, out.getvalue(), err.getvalue()


class TestCmdReset(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.item = self.store.create_item("an item", "a description")

    def container(self, **github):
        cli.set_container(_Container(self.store, FakeGitHub(**github)))

    def open_run(self, branch=None, pr=None):
        rid = self.store.open_run(self.item, self.store.open_pass(self.item), "code")
        if branch:
            self.store.set_branch(rid, branch)
        if pr:
            self.store.set_pr(rid, pr)
        return rid

    def test_prints_every_line_with_none_where_empty(self):
        self.container()
        step = self.store.create_step(stage="build", role="agent", item=self.item)

        rc, out, err = run(self.item)

        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines(), [
            "reset %s: now backlogged" % self.item,
            "steps removed: %s" % step,
            "runs removed: none",
            "workers stopped: none",
            "PRs closed: none",
            "PRs not open: none",
            "worktrees removed: none",
            "local branches deleted: none",
            "remote branches deleted or already gone: none",
            "step dependencies dropped: none",
            "artifacts kept on the item: none",
        ])
        self.assertEqual(err, "")

    def test_lists_prs_runs_kept_artifacts_and_dropped_dependencies(self):
        self.container()
        step = self.store.create_step(stage="build", role="agent", item=self.item)
        blocker = self.store.create_item("blocker", "d")
        self.store.dep_add(step, blocker)
        self.store.add_artifact(self.item, "jira", "APP-1")
        rid = self.open_run(pr=PR)

        rc, out, err = run(self.item)

        self.assertEqual(rc, 0, err)
        self.assertIn("runs removed: %s\n" % rid, out)
        self.assertIn("PRs closed: %s\n" % PR, out)
        self.assertIn("step dependencies dropped: %s needed %s\n" % (step, blocker), out)
        self.assertIn("artifacts kept on the item: jira\n", out)

    def test_a_github_failure_is_named_and_exits_one(self):
        self.container(failing_prs={PR})
        self.open_run(pr=PR)

        rc, out, err = run(self.item)

        self.assertEqual(rc, 1)
        self.assertEqual(err, "failed: close-pr %s: boom\n" % PR)

    def test_a_git_failure_says_to_remove_it_by_hand(self):
        self.container()
        self.store.add_artifact(self.item, "repo", "/elsewhere/app")
        rid = self.open_run(branch="feat/x")
        worktrees = WorktreeService(
            self.store, FakeGit(is_repo=False), FakeFs(), _Config(), NoFlow())

        with patch.object(context, "worktrees", lambda: worktrees):
            rc, out, err = run(self.item)

        self.assertEqual(rc, 1)
        self.assertIn("failed: discard-run %s: branch feat/x: " % rid, err)
        self.assertIn(
            "remove what is listed above by hand before activating again, "
            "or the new build will reuse it\n", err)

    def test_a_refusal_exits_one(self):
        self.container()

        rc, out, err = run(self.item)

        self.assertEqual(rc, 1)
        self.assertEqual(
            err, "%s has never been activated; nothing to reset\n" % self.item)

    def test_a_worker_may_not_run_it(self):
        self.assertFalse(worker_permitted("reset", {}))


if __name__ == "__main__":
    unittest.main()
