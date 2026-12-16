import os
import subprocess
import tempfile
import unittest

from lightcycle.adapters.gitio import GitAdapter
from lightcycle.application.services.worktree import DiscardPlan, WorktreeService


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True, text=True, check=True,
    ).stdout


class TestResetDiscardsGitWork(unittest.TestCase):
    def test_dirty_and_unpushed_work_and_both_branches_are_gone(self):
        root = tempfile.mkdtemp()
        origin = os.path.join(root, "origin.git")
        clone = os.path.join(root, "clone")
        path = os.path.join(root, "wt")
        subprocess.run(["git", "init", "--bare", "-b", "main", origin], capture_output=True, check=True)
        subprocess.run(["git", "clone", origin, clone], capture_output=True, check=True)
        _git(clone, "commit", "--allow-empty", "-m", "base")
        _git(clone, "push", "origin", "main")
        _git(clone, "worktree", "add", "-b", "feat/x", path)
        _git(path, "commit", "--allow-empty", "-m", "pushed")
        _git(path, "push", "origin", "feat/x")
        _git(path, "commit", "--allow-empty", "-m", "unpushed")
        with open(os.path.join(path, "scratch"), "w") as handle:
            handle.write("uncommitted")
        service = WorktreeService(None, GitAdapter(), None, None, None)

        result = service.discard(DiscardPlan("run", clone, path, "feat/x"))

        self.assertEqual(result.failures, ())
        self.assertFalse(os.path.exists(path))
        self.assertEqual(_git(clone, "branch", "--list", "feat/x"), "")
        self.assertEqual(_git(origin, "branch", "--list", "feat/x"), "")


if __name__ == "__main__":
    unittest.main()
