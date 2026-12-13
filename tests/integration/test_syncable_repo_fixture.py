import subprocess
import tempfile
import unittest

from tests.support.isolation import make_syncable_git_repo


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", path, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class TestSyncableRepoFixture(unittest.TestCase):
    def test_each_repo_is_its_own_and_is_its_own_origin(self):
        first, second = tempfile.mkdtemp(), tempfile.mkdtemp()
        make_syncable_git_repo(first)
        make_syncable_git_repo(second)

        _git(first, "commit", "-q", "--allow-empty", "-m", "only in first")
        _git(first, "fetch", "-q", "origin")

        self.assertEqual(_git(first, "remote", "get-url", "origin"), first)
        self.assertEqual(_git(second, "remote", "get-url", "origin"), second)
        self.assertEqual(_git(second, "log", "--format=%s"), "init")
        self.assertEqual(_git(first, "status", "--porcelain"), "")
