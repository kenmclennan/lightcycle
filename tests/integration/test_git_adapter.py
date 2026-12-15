import os
import shutil
import subprocess
import io
import contextlib
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from lightcycle.adapters.gitio import GitAdapter
from lightcycle.ports.git import GitReadError


def _git(root, *args):
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, check=True)


def _make_repo():
    d = tempfile.mkdtemp()
    _git(d, "init", "-q", "-b", "main")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (Path(d) / "README").write_text("x")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "init")
    return d


class TestGitAdapterRemoteUrl(unittest.TestCase):
    def test_returns_origin_url_when_configured(self):
        repo = _make_repo()
        _git(repo, "remote", "add", "origin", "git@github.com:x/specs.git")
        adapter = GitAdapter()

        self.assertEqual(adapter.remote_url(repo), "git@github.com:x/specs.git")

    def test_returns_none_when_no_origin_configured(self):
        repo = _make_repo()
        adapter = GitAdapter()

        self.assertIsNone(adapter.remote_url(repo))

    def test_raises_when_the_repo_cannot_be_read(self):
        not_a_repo = tempfile.mkdtemp()
        adapter = GitAdapter()

        with self.assertRaises(GitReadError):
            adapter.remote_url(not_a_repo)


class TestGitAdapterUnreadableWorktree(unittest.TestCase):
    def test_has_uncommitted_raises_when_the_repo_cannot_be_read(self):
        not_a_repo = tempfile.mkdtemp()

        with self.assertRaises(GitReadError):
            GitAdapter().has_uncommitted(not_a_repo)

    def test_worktree_registered_raises_when_the_repo_cannot_be_read(self):
        not_a_repo = tempfile.mkdtemp()

        with self.assertRaises(GitReadError):
            GitAdapter().worktree_registered(not_a_repo, os.path.join(not_a_repo, "wt"))

    def test_branch_exists_raises_when_the_repo_cannot_be_read(self):
        not_a_repo = tempfile.mkdtemp()

        with self.assertRaises(GitReadError):
            GitAdapter().branch_exists(not_a_repo, "main")

    def test_common_dir_raises_when_the_repo_cannot_be_read(self):
        not_a_repo = tempfile.mkdtemp()

        with self.assertRaises(GitReadError):
            GitAdapter().common_dir(not_a_repo)


def _bare_origin():
    d = tempfile.mkdtemp()
    _git(d, "init", "-q", "-b", "main", "--bare")
    return d


def _clone(origin):
    d = tempfile.mkdtemp()
    subprocess.run(["git", "clone", "-q", origin, d], check=True, capture_output=True)
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    return d


class TestGitAdapterSyncToOrigin(unittest.TestCase):
    def test_sync_pulls_a_newly_merged_file_into_the_consumer_checkout(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")

        consumer = _clone(origin)

        (Path(publisher) / "NEW.md").write_text("merged spec")
        _git(publisher, "add", "NEW.md")
        _git(publisher, "commit", "-q", "-m", "add spec")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_origin(consumer)

        self.assertTrue(outcome.ok)
        self.assertTrue((Path(consumer) / "NEW.md").exists())

    def test_sync_fails_loud_and_leaves_a_diverged_local_commit_untouched(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")

        consumer = _clone(origin)

        (Path(consumer) / "LOCAL.md").write_text("local only")
        _git(consumer, "add", "LOCAL.md")
        _git(consumer, "commit", "-q", "-m", "local change")
        local_sha = _git(consumer, "rev-parse", "HEAD").stdout.strip()

        (Path(publisher) / "NEW.md").write_text("merged spec")
        _git(publisher, "add", "NEW.md")
        _git(publisher, "commit", "-q", "-m", "add spec")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_origin(consumer)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail.startswith("git merge --ff-only @{upstream} failed:"),
                        outcome.detail)
        self.assertIn("Not possible to fast-forward", outcome.detail)
        self.assertEqual(_git(consumer, "rev-parse", "HEAD").stdout.strip(), local_sha)
        self.assertTrue((Path(consumer) / "LOCAL.md").exists())


class TestGitAdapterClone(unittest.TestCase):
    def test_clone_creates_a_working_copy_from_a_bare_origin(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        dest = os.path.join(tempfile.mkdtemp(), "nested", "specs")

        ok = GitAdapter().clone(origin, dest)

        self.assertTrue(ok)
        self.assertTrue((Path(dest) / "README").exists())


class TestGitAdapterSyncToDefaultBranch(unittest.TestCase):
    def test_brings_a_checkout_on_a_stale_branch_up_to_the_merged_default_branch(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        consumer = _clone(origin)
        _git(consumer, "checkout", "-q", "-b", "some-other-branch")

        (Path(publisher) / "NEW.md").write_text("merged spec")
        _git(publisher, "add", "NEW.md")
        _git(publisher, "commit", "-q", "-m", "add spec")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_default_branch(consumer)

        self.assertTrue(outcome.ok)
        self.assertEqual(_git(consumer, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertTrue((Path(consumer) / "NEW.md").exists())

    def test_fails_loud_and_preserves_uncommitted_changes_when_checkout_would_clobber(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        consumer = _clone(origin)
        _git(consumer, "checkout", "-q", "-b", "some-other-branch")
        (Path(consumer) / "README").write_text("uncommitted local edit")

        (Path(publisher) / "README").write_text("conflicting merged edit")
        _git(publisher, "add", "README")
        _git(publisher, "commit", "-q", "-m", "edit readme")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_default_branch(consumer)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail.startswith("git merge --ff-only origin/main failed:"),
                        outcome.detail)
        self.assertIn("README", outcome.detail)
        self.assertEqual(_git(consumer, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
                         "some-other-branch")
        self.assertEqual((Path(consumer) / "README").read_text(), "uncommitted local edit")

    def test_fails_loud_and_leaves_a_diverged_local_default_branch_untouched(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        consumer = _clone(origin)
        (Path(consumer) / "LOCAL.md").write_text("local only")
        _git(consumer, "add", "LOCAL.md")
        _git(consumer, "commit", "-q", "-m", "local change")
        local_sha = _git(consumer, "rev-parse", "HEAD").stdout.strip()

        (Path(publisher) / "NEW.md").write_text("merged spec")
        _git(publisher, "add", "NEW.md")
        _git(publisher, "commit", "-q", "-m", "add spec")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_default_branch(consumer)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail.startswith("git merge --ff-only origin/main failed:"),
                        outcome.detail)
        self.assertIn("Not possible to fast-forward", outcome.detail)
        self.assertEqual(_git(consumer, "rev-parse", "HEAD").stdout.strip(), local_sha)
        self.assertTrue((Path(consumer) / "LOCAL.md").exists())

    def test_a_failed_fast_forward_returns_a_detached_checkout_to_its_commit(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        consumer = _clone(origin)
        detached_sha = _git(consumer, "rev-parse", "HEAD").stdout.strip()
        (Path(consumer) / "LOCAL.md").write_text("local only")
        _git(consumer, "add", "LOCAL.md")
        _git(consumer, "commit", "-q", "-m", "local change")
        _git(consumer, "checkout", "-q", "--detach", detached_sha)

        (Path(publisher) / "NEW.md").write_text("merged spec")
        _git(publisher, "add", "NEW.md")
        _git(publisher, "commit", "-q", "-m", "add spec")
        _git(publisher, "push", "-q", "origin", "main")

        outcome = GitAdapter().sync_to_default_branch(consumer)

        self.assertFalse(outcome.ok)
        self.assertEqual(_git(consumer, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "HEAD")
        self.assertEqual(_git(consumer, "rev-parse", "HEAD").stdout.strip(), detached_sha)

    def test_a_failed_fetch_names_the_command_and_gits_error(self):
        origin = _bare_origin()
        publisher = _make_repo()
        _git(publisher, "remote", "add", "origin", origin)
        _git(publisher, "push", "-q", "origin", "HEAD:main")
        consumer = _clone(origin)
        _git(consumer, "remote", "set-url", "origin", origin + "-missing")

        outcome = GitAdapter().sync_to_default_branch(consumer)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail.startswith("git fetch origin failed:"), outcome.detail)
        self.assertIn("does not appear to be a git repository", outcome.detail)


class TestGitAdapterCommitAll(unittest.TestCase):
    def test_commit_all_commits_a_dirty_worktree(self):
        repo = _make_repo()
        (Path(repo) / "f.txt").write_text("wip")
        adapter = GitAdapter()

        self.assertTrue(adapter.has_uncommitted(repo))

        before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        ok = adapter.commit_all(repo, "wip: preserved x1.1 on reclaim")
        after = _git(repo, "rev-parse", "HEAD").stdout.strip()

        self.assertTrue(ok)
        self.assertNotEqual(before, after)
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")
        self.assertFalse(adapter.has_uncommitted(repo))


class TestGitAdapterAddWorktree(unittest.TestCase):
    def test_creates_a_new_branch_and_worktree_when_base_is_given(self):
        repo = _make_repo()
        path = os.path.join(tempfile.mkdtemp(), "wt")
        adapter = GitAdapter()

        outcome = adapter.add_worktree(repo, path, "feat/x", "main", retries=0, backoff=0)

        self.assertTrue(outcome.ok)
        self.assertTrue(os.path.isdir(path))
        self.assertIn("feat/x", _git(repo, "branch", "--list", "feat/x").stdout)

    def test_attaches_to_an_existing_branch_without_creating_a_second_one(self):
        repo = _make_repo()
        _git(repo, "branch", "feat/existing")
        path = os.path.join(tempfile.mkdtemp(), "wt")
        adapter = GitAdapter()

        outcome = adapter.add_worktree(repo, path, "feat/existing", None, retries=0, backoff=0)

        self.assertTrue(outcome.ok)
        self.assertTrue(os.path.isdir(path))
        branches = _git(repo, "branch", "--list", "feat/existing").stdout.strip().splitlines()
        self.assertEqual(len(branches), 1)

    def test_returns_a_failed_outcome_when_the_target_path_is_not_a_worktree(self):
        repo = _make_repo()
        path = os.path.join(tempfile.mkdtemp(), "occupied")
        os.makedirs(path)
        (Path(path) / "file").write_text("in the way")
        adapter = GitAdapter()

        outcome = adapter.add_worktree(repo, path, "feat/x", "main", retries=0, backoff=0)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail)


class TestGitAdapterPruneWorktrees(unittest.TestCase):
    def test_prunes_a_stale_worktree_administrative_entry(self):
        repo = _make_repo()
        path = os.path.join(tempfile.mkdtemp(), "wt")
        _git(repo, "worktree", "add", path, "-b", "feat/x")
        shutil.rmtree(path)

        outcome = GitAdapter().prune_worktrees(repo)

        self.assertTrue(outcome.ok)
        self.assertNotIn(path, _git(repo, "worktree", "list").stdout)


class TestGitAdapterInitRepo(unittest.TestCase):
    def test_creates_a_fresh_repo_on_the_given_branch(self):
        project_dir = os.path.join(tempfile.mkdtemp(), "proj")
        os.makedirs(project_dir)

        outcome = GitAdapter().init_repo(project_dir, "main")

        self.assertTrue(outcome.ok)
        self.assertTrue(os.path.isdir(os.path.join(project_dir, ".git")))
        _git(project_dir, "config", "user.email", "t@t")
        _git(project_dir, "config", "user.name", "t")
        (Path(project_dir) / "README").write_text("x")
        _git(project_dir, "add", ".")
        _git(project_dir, "commit", "-q", "-m", "init")
        self.assertEqual(
            _git(project_dir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main"
        )


class TestGitAdapterSetBranchUpstream(unittest.TestCase):
    def test_sets_the_remote_and_merge_config_for_the_branch(self):
        repo = _make_repo()
        _git(repo, "branch", "feat/x")

        outcome = GitAdapter().set_branch_upstream(repo, "feat/x")

        self.assertTrue(outcome.ok)
        self.assertEqual(_git(repo, "config", "branch.feat/x.remote").stdout.strip(), "origin")
        self.assertEqual(
            _git(repo, "config", "branch.feat/x.merge").stdout.strip(), "refs/heads/feat/x"
        )


class TestGitAdapterCommitTracked(unittest.TestCase):
    def test_commits_a_modified_tracked_file(self):
        repo = _make_repo()
        (Path(repo) / "README").write_text("changed")
        adapter = GitAdapter()

        self.assertTrue(adapter.has_tracked_changes(repo))

        before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        ok = adapter.commit_tracked(repo, "wip: preserved x1.1 on reclaim")
        after = _git(repo, "rev-parse", "HEAD").stdout.strip()

        self.assertTrue(ok)
        self.assertNotEqual(before, after)
        self.assertFalse(adapter.has_tracked_changes(repo))
        self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

    def test_ignores_a_purely_untracked_file(self):
        repo = _make_repo()
        (Path(repo) / "scratch.txt").write_text("new")
        adapter = GitAdapter()

        self.assertFalse(adapter.has_tracked_changes(repo))
        self.assertNotEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

        before = _git(repo, "rev-parse", "HEAD").stdout.strip()
        adapter.commit_tracked(repo, "wip: preserved x1.1 on reclaim")
        after = _git(repo, "rev-parse", "HEAD").stdout.strip()

        self.assertEqual(before, after)
        self.assertIn("??", _git(repo, "status", "--porcelain").stdout)

    def test_commits_only_the_tracked_change_leaving_untracked_files_alone(self):
        repo = _make_repo()
        (Path(repo) / "README").write_text("changed")
        (Path(repo) / "scratch.txt").write_text("new")
        adapter = GitAdapter()

        ok = adapter.commit_tracked(repo, "wip: preserved x1.1 on reclaim")

        self.assertTrue(ok)
        status = _git(repo, "status", "--porcelain").stdout
        self.assertIn("?? scratch.txt", status)
        self.assertNotIn("README", status)
        stat = _git(repo, "show", "--stat", "HEAD").stdout
        self.assertIn("README", stat)
        self.assertNotIn("scratch.txt", stat)


class TestGitAdapterRefSha(unittest.TestCase):
    def test_an_existing_ref_resolves_to_its_commit(self):
        repo = _make_repo()
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()

        self.assertEqual(GitAdapter().ref_sha(repo, "main"), head)

    def test_a_missing_ref_is_none(self):
        self.assertIsNone(GitAdapter().ref_sha(_make_repo(), "origin/main"))

    def test_a_non_repository_root_raises_instead_of_reading_as_no_ref(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)

        with self.assertRaises(GitReadError):
            GitAdapter().ref_sha(root, "main")


class TestCommitAllIdentity(unittest.TestCase):
    def _no_identity_env(self):
        return mock.patch.dict(
            os.environ,
            {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "HOME": tempfile.mkdtemp()},
        )

    def test_reports_both_keys_missing_when_no_identity_configured(self):
        d = tempfile.mkdtemp()
        with self._no_identity_env():
            _git(d, "init", "-q", "-b", "main")

            self.assertEqual(GitAdapter().missing_identity(d), ["user.name", "user.email"])

    def test_reports_missing_identity_for_a_directory_that_does_not_exist_yet(self):
        d = tempfile.mkdtemp()
        with self._no_identity_env():
            self.assertEqual(
                GitAdapter().missing_identity(os.path.join(d, "later", "repo")),
                ["user.name", "user.email"],
            )

    def test_reports_nothing_missing_when_identity_configured(self):
        d = _make_repo()

        self.assertEqual(GitAdapter().missing_identity(d), [])

    def test_commit_all_fails_without_identity_and_invents_none(self):
        d = tempfile.mkdtemp()
        with self._no_identity_env():
            _git(d, "init", "-q", "-b", "main")
            _git(d, "config", "user.useConfigOnly", "true")
            (Path(d) / "README").write_text("x")

            self.assertFalse(GitAdapter().commit_all(d, "scaffold"))

    def test_keeps_configured_identity(self):
        d = _make_repo()
        (Path(d) / "more").write_text("y")

        self.assertTrue(GitAdapter().commit_all(d, "next"))
        self.assertEqual(_git(d, "log", "-1", "--format=%an").stdout.strip(), "t")


if __name__ == "__main__":
    unittest.main()


def _clone_of_origin(tmp):
    origin = os.path.join(tmp, "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
    clone = os.path.join(tmp, "clone")
    subprocess.run(["git", "clone", "-q", origin, clone], check=True, capture_output=True)
    for repo in (clone,):
        _git(repo, "config", "user.email", "t@t")
        _git(repo, "config", "user.name", "t")
    return origin, clone


def _commit(repo, path, text, message="c"):
    full = Path(repo) / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)


class TestGitAdapterGuidanceRef(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.origin, self.clone = _clone_of_origin(self.tmp)
        _commit(self.clone, "a.md", "origin-a")
        _commit(self.clone, ".hid/b.md", "hidden")
        _git(self.clone, "push", "-q", "origin", "main")
        self.adapter = GitAdapter()

    def test_default_ref_is_origin_main_when_origin_head_is_unset(self):
        self.assertEqual(self.adapter.default_ref(self.clone), "origin/main")

    def test_default_ref_follows_origin_head_when_set(self):
        _git(self.clone, "branch", "-q", "trunk")
        _git(self.clone, "push", "-q", "origin", "trunk")
        _git(self.clone, "fetch", "-q", "origin")
        _git(self.clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.assertEqual(self.adapter.default_ref(self.clone), "origin/trunk")

    def test_worktree_base_follows_origin_head_when_it_names_a_branch_that_is_neither_main_nor_master(self):
        _git(self.clone, "branch", "-q", "trunk")
        _git(self.clone, "push", "-q", "origin", "trunk")
        _git(self.clone, "fetch", "-q", "origin")
        _git(self.clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        _git(self.clone, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual(self.adapter.worktree_base(self.clone), "origin/trunk")

    def test_worktree_base_prefers_origin_head_master_over_a_stale_origin_main(self):
        _git(self.clone, "branch", "-q", "master")
        _git(self.clone, "push", "-q", "origin", "master")
        _git(self.clone, "fetch", "-q", "origin")
        _git(self.clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
        self.assertEqual(self.adapter.worktree_base(self.clone), "origin/master")

    def test_worktree_base_falls_back_to_origin_main_when_origin_head_is_unset(self):
        self.assertEqual(self.adapter.worktree_base(self.clone), "origin/main")

    def test_default_ref_is_local_main_without_a_remote(self):
        self.assertEqual(self.adapter.default_ref(_make_repo()), "main")

    def test_default_ref_is_none_for_a_remote_never_fetched(self):
        repo = _make_repo()
        _git(repo, "remote", "add", "origin", self.origin)
        self.assertIsNone(self.adapter.default_ref(repo))

    def test_default_ref_is_none_for_a_path_that_is_not_a_repo(self):
        self.assertIsNone(self.adapter.default_ref(tempfile.mkdtemp()))

    def test_reads_the_ref_not_the_checked_out_branch(self):
        _git(self.clone, "checkout", "-q", "-b", "feature")
        _commit(self.clone, "a.md", "branch-a")
        _commit(self.clone, "only-on-branch.md", "x")
        self.assertEqual(self.adapter.read_file_at(self.clone, "origin/main", "a.md"), b"origin-a")
        self.assertNotIn(
            "only-on-branch.md", self.adapter.list_files_at(self.clone, "origin/main"))

    def _reference_added(self, path):
        out = _git(self.clone, "log", "--diff-filter=A", "--format=%cI", "origin/main", "--", path)
        lines = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        return lines[-1] if lines else None

    def _reference_last_change(self, path):
        out = _git(
            self.clone, "log", "-1", "--first-parent", "--format=%H%x1f%cI%x1f%s",
            "origin/main", "--", path)
        line = out.stdout.strip("\n")
        if not line.strip():
            return ()
        sha, _, rest = line.partition("\x1f")
        committed, _, subject = rest.partition("\x1f")
        return (sha, committed, subject)

    def test_path_dates_matches_the_per_path_log_reads(self):
        _commit(self.clone, "a.md", "v2", "modify a")
        _commit(self.clone, "gone.md", "x", "add gone")
        _git(self.clone, "rm", "-q", "gone.md")
        _git(self.clone, "commit", "-q", "-m", "remove gone")
        _commit(self.clone, "gone.md", "y", "re-add gone")
        _git(self.clone, "checkout", "-q", "-b", "side")
        _commit(self.clone, "side.md", "s", "add side")
        _git(self.clone, "checkout", "-q", "main")
        _commit(self.clone, "main-only.md", "m", "add main-only")
        _git(self.clone, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        _git(self.clone, "push", "-q", "origin", "main")
        paths = ["a.md", "gone.md", "side.md", "main-only.md", "nope.md"]
        got = self.adapter.path_dates(self.clone, "origin/main", paths)
        self.assertEqual(sorted(got), sorted(paths))
        for path in paths:
            self.assertEqual(
                got[path], (self._reference_added(path), self._reference_last_change(path)), path)
        self.assertEqual(got["nope.md"], (None, ()))
        self.assertEqual(len(got["a.md"][1][0]), 40)
        self.assertEqual(
            self.adapter.path_dates(self.clone, "origin/nope", ["a.md", "b.md"]),
            {"a.md": (None, None), "b.md": (None, None)})

    def test_commits_touching_lists_newest_first_and_honours_the_limit(self):
        _commit(self.clone, "a.md", "v2")
        _commit(self.clone, "other.md", "x")
        _git(self.clone, "push", "-q", "origin", "main")
        shas = self.adapter.commits_touching(self.clone, "origin/main", "a.md", 10)
        self.assertEqual(len(shas), 2)
        self.assertEqual(self.adapter.read_file_at(self.clone, shas[0], "a.md"), b"v2")
        self.assertEqual(self.adapter.read_file_at(self.clone, shas[1], "a.md"), b"origin-a")
        self.assertEqual(self.adapter.commits_touching(self.clone, "origin/main", "a.md", 1), shas[:1])

    def test_commits_touching_raises_for_an_unreadable_ref(self):
        with self.assertRaises(GitReadError):
            self.adapter.commits_touching(self.clone, "origin/nope", "a.md", 10)

    def test_list_files_omits_dot_directories_and_is_sorted(self):
        _commit(self.clone, "z/c.md", "c")
        _git(self.clone, "push", "-q", "origin", "main")
        self.assertEqual(self.adapter.list_files_at(self.clone, "origin/main"), ["a.md", "z/c.md"])

    def test_read_file_at_returns_none_for_a_missing_path_or_ref(self):
        self.assertIsNone(self.adapter.read_file_at(self.clone, "origin/main", "nope.md"))
        self.assertIsNone(self.adapter.read_file_at(self.clone, "origin/nope", "a.md"))
        self.assertEqual(self.adapter.list_files_at(self.clone, "origin/nope"), [])

    def _commit_bytes(self, rel, data):
        path = Path(self.clone) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        _git(self.clone, "add", rel)
        _git(self.clone, "commit", "-q", "-m", "add " + rel)

    def test_read_files_at_reads_many_paths_in_one_call(self):
        self._commit_bytes("empty.md", b"")
        self._commit_bytes("trailing.md", b"line\n")
        self._commit_bytes("bin.dat", bytes(range(256)))
        self._commit_bytes("dir/inner.md", b"inner")
        _git(self.clone, "push", "-q", "origin", "main")
        paths = ["a.md", "empty.md", "trailing.md", "bin.dat", "nope.md", "dir"]
        calls = []
        real = subprocess.Popen

        def counting(*args, **kwargs):
            calls.append(args[0])
            return real(*args, **kwargs)

        with mock.patch("lightcycle.adapters.process_group.subprocess.Popen", counting):
            result = self.adapter.read_files_at(self.clone, "origin/main", paths)

        self.assertEqual(len(calls), 1)
        self.assertEqual(list(result), paths)
        self.assertEqual(result["a.md"], b"origin-a")
        self.assertEqual(result["empty.md"], b"")
        self.assertEqual(result["trailing.md"], b"line\n")
        self.assertEqual(result["bin.dat"], bytes(range(256)))
        self.assertIsNone(result["nope.md"])
        self.assertIsNone(result["dir"])

    def test_read_files_at_maps_missing_paths_and_refs_to_none(self):
        self.assertEqual(self.adapter.read_files_at(self.clone, "origin/main", []), {})
        self.assertEqual(
            self.adapter.read_files_at(self.clone, "origin/nope", ["a.md", "b.md"]),
            {"a.md": None, "b.md": None})
        self.assertEqual(
            self.adapter.read_files_at(self.tmp, "origin/main", ["a.md"]), {"a.md": None})

    def test_read_files_at_reads_a_path_with_a_line_feed_through_read_file_at(self):
        with mock.patch.object(self.adapter.__class__, "_read_batch", return_value={}) as batch, \
                mock.patch("lightcycle.adapters.gitio.read_file_at", return_value=b"x") as single:
            result = self.adapter.read_files_at(self.clone, "origin/main", ["we\nird.md"])

        self.assertEqual(result, {"we\nird.md": b"x"})
        single.assert_called_once_with(self.clone, "origin/main", "we\nird.md")
        batch.assert_not_called()

    def test_fetch_origin_makes_a_new_origin_commit_readable_without_a_checkout(self):
        other = os.path.join(self.tmp, "other")
        subprocess.run(["git", "clone", "-q", self.origin, other], check=True, capture_output=True)
        _git(other, "config", "user.email", "t@t")
        _git(other, "config", "user.name", "t")
        _commit(other, "new.md", "fresh")
        _git(other, "push", "-q", "origin", "main")
        self.assertIsNone(self.adapter.read_file_at(self.clone, "origin/main", "new.md"))
        outcome = self.adapter.fetch_origin(self.clone)
        self.assertTrue(outcome.ok)
        self.assertEqual(self.adapter.read_file_at(self.clone, "origin/main", "new.md"), b"fresh")
        self.assertFalse((Path(self.clone) / "new.md").exists())

    def test_a_failed_fetch_keeps_the_last_fetched_ref_readable(self):
        _git(self.clone, "remote", "set-url", "origin", os.path.join(self.tmp, "nonexistent.git"))
        outcome = self.adapter.fetch_origin(self.clone)
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.detail)
        self.assertEqual(self.adapter.read_file_at(self.clone, "origin/main", "a.md"), b"origin-a")


class TestGitAdapterChangedPaths(unittest.TestCase):
    def test_reports_added_modified_and_deleted_rows_without_renames(self):
        repo = _make_repo()
        (Path(repo) / "gone.md").write_text("a")
        (Path(repo) / "kept.md").write_text("a")
        (Path(repo) / "moved.md").write_text("same content\nmore\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "checkout", "-q", "-b", "feature")
        (Path(repo) / "new.md").write_text("n")
        (Path(repo) / "kept.md").write_text("b")
        _git(repo, "rm", "-q", "gone.md")
        _git(repo, "mv", "moved.md", "renamed.md")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "change")

        rows = GitAdapter().changed_paths(repo, "main")

        self.assertEqual(
            rows,
            [("D", "gone.md"), ("M", "kept.md"), ("D", "moved.md"),
             ("A", "new.md"), ("A", "renamed.md")],
        )

    def test_raises_for_an_unknown_base(self):
        repo = _make_repo()

        with self.assertRaises(GitReadError):
            GitAdapter().changed_paths(repo, "no-such-ref")


class TestGitAdapterCommitsBeyond(unittest.TestCase):
    def test_branch_with_one_extra_commit_returns_one_sha(self):
        repo = _make_repo()
        _git(repo, "checkout", "-q", "-b", "feat/x")
        (Path(repo) / "new").write_text("y")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "more")

        shas = GitAdapter().commits_beyond(repo, "main", "feat/x")

        self.assertEqual(shas, [_git(repo, "rev-parse", "HEAD").stdout.strip()])

    def test_merged_branch_returns_none(self):
        repo = _make_repo()
        _git(repo, "branch", "feat/x")

        self.assertEqual(GitAdapter().commits_beyond(repo, "main", "feat/x"), [])

    def test_unreadable_repo_raises(self):
        with self.assertRaises(GitReadError):
            GitAdapter().commits_beyond(tempfile.mkdtemp(), "main", "feat/x")


class TestGitAdapterFailedStaging(unittest.TestCase):
    def _run_with_failing_add(self, add_result, call):
        commits = []
        real = subprocess.run

        def fake(cmd, *a, **kw):
            if "add" in cmd:
                if isinstance(add_result, Exception):
                    raise add_result
                return subprocess.CompletedProcess(cmd, add_result, "", "index.lock exists")
            if "commit" in cmd:
                commits.append(cmd)
            return real(cmd, *a, **kw)

        err = io.StringIO()
        with mock.patch("lightcycle.adapters.gitio.run_in_group", fake):
            with contextlib.redirect_stderr(err):
                ok = call()
        return ok, commits, err.getvalue()

    def test_commit_all_reports_failure_and_never_commits_after_a_failed_add(self):
        repo = _make_repo()
        ok, commits, err = self._run_with_failing_add(
            128, lambda: GitAdapter().commit_all(repo, "m")
        )
        self.assertFalse(ok)
        self.assertEqual(commits, [])
        self.assertIn("index.lock exists", err)

    def test_commit_tracked_reports_failure_and_never_commits_after_a_failed_add(self):
        repo = _make_repo()
        ok, commits, err = self._run_with_failing_add(
            128, lambda: GitAdapter().commit_tracked(repo, "m")
        )
        self.assertFalse(ok)
        self.assertEqual(commits, [])
        self.assertIn("index.lock exists", err)

    def test_a_timed_out_add_is_treated_as_a_failure_by_both_helpers(self):
        timeout = subprocess.TimeoutExpired(["git"], 30)
        for name in ("commit_all", "commit_tracked"):
            repo = _make_repo()
            ok, commits, err = self._run_with_failing_add(
                timeout, lambda: getattr(GitAdapter(), name)(repo, "m")
            )
            self.assertFalse(ok)
            self.assertEqual(commits, [])
            self.assertIn("timed out", err)

    def test_a_failed_prune_inside_add_worktree_is_logged(self):
        repo = _make_repo()
        path = os.path.join(tempfile.mkdtemp(), "wt")
        real = subprocess.run

        def fake(cmd, *a, **kw):
            if "prune" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "prune exploded")
            return real(cmd, *a, **kw)

        err = io.StringIO()
        with mock.patch("lightcycle.adapters.gitio.run_in_group", fake):
            with contextlib.redirect_stderr(err):
                outcome = GitAdapter().add_worktree(repo, path, "feat/p", "main", 0, 0)

        self.assertTrue(outcome.ok)
        self.assertIn("prune exploded", err.getvalue())
