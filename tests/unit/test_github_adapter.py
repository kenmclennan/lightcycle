import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch

from lightcycle.adapters.github import GitHubEventsAdapter
from lightcycle.ports.github import (
    CheckRun, PrSync, RateLimit, ReadFailure, StackLayer, WorkflowFile, WorkflowRun,
)

_PR = "https://github.com/x/y/pull/7"


def _proc(stdout="", returncode=0, stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def _compare(paths, base_tree="basetree", previous=None):
    previous = previous or {}
    listed = []
    for path in paths:
        listed.append(path)
        if path in previous:
            listed.append(previous[path])
    return json.dumps({"count": len(paths), "paths": listed, "base_tree": base_tree})


def _signed(files, base_tree="basetree", paths=None):
    names = paths if paths is not None else [f["filename"] for f in files]
    return json.dumps({
        "count": len(files), "paths": names, "base_tree": base_tree, "files": files,
    })


def _signed_names(names, base_tree="basetree"):
    return _signed([{"filename": n, "patch": "+1", "sha": "s"} for n in names], base_tree)


def _tree(entries, truncated=False):
    return json.dumps({
        "truncated": truncated,
        "entries": [{"path": p, "mode": m, "sha": h} for p, (m, h) in entries.items()],
    })


def _blobs(names, sha="s0"):
    return {n: ("100644", sha) for n in names}


def _by_url(compare, before, after, head_tree="headtree", default=None, fail_after=None):
    calls = []

    def answer(argv, *a, **kw):
        calls.append(argv)
        url = argv[2]
        if url.endswith("/repos/x/y") and default is not None:
            return _proc(default + "\n")
        if "/compare/" in url:
            return _proc(compare)
        if "/git/commits/" in url:
            return _proc(head_tree + "\n")
        if "/git/trees/" in url:
            reads = [c for c in calls if "/git/trees/" in c[2]]
            if fail_after is not None and len(reads) > fail_after:
                return _proc("", returncode=1, stderr="gh: boom")
            return _proc(before if "/git/trees/basetree" in url else after)
        raise AssertionError("unexpected call %r" % (argv,))

    return MagicMock(side_effect=answer), calls


def _jq_arg(mock_run):
    args = mock_run.call_args.args[0]
    return args[args.index("--jq") + 1]


class TestReviews(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_parses_author_and_body_from_reviews_payload(self):
        payload = json.dumps(
            {
                "author": "copilot-pull-request-reviewer[bot]",
                "body": "found a bug on line 12",
                "created_at": 1704153600.0,
                "state": "COMMENTED",
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            reviews = self.adapter.reviews(_PR, since=0.0)

        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].author, "copilot-pull-request-reviewer[bot]")
        self.assertEqual(reviews[0].body, "found a bug on line 12")
        self.assertGreater(reviews[0].created_at, 0.0)
        self.assertEqual(reviews[0].state, "COMMENTED")

    def test_parses_changes_requested_state(self):
        payload = json.dumps(
            {
                "author": "reviewer",
                "body": "please fix this",
                "created_at": 1704153600.0,
                "state": "CHANGES_REQUESTED",
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            reviews = self.adapter.reviews(_PR, since=0.0)

        self.assertEqual(reviews[0].state, "CHANGES_REQUESTED")

    def test_defaults_state_to_empty_string_when_absent(self):
        payload = json.dumps(
            {
                "author": "reviewer",
                "body": "no state field here",
                "created_at": 1704153600.0,
                "state": None,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            reviews = self.adapter.reviews(_PR, since=0.0)

        self.assertEqual(reviews[0].state, "")

    def test_multiple_reviews_parsed_from_ndjson_lines(self):
        payload = "\n".join(
            json.dumps(
                {
                    "author": "reviewer-%d" % i,
                    "body": "review %d" % i,
                    "created_at": 1704153600.0 + i,
                    "state": "COMMENTED",
                }
            )
            for i in range(3)
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            reviews = self.adapter.reviews(_PR, since=0.0)

        self.assertEqual(len(reviews), 3)
        self.assertEqual([r.author for r in reviews], ["reviewer-0", "reviewer-1", "reviewer-2"])

    def test_since_cutoff_is_embedded_in_constructed_jq(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.reviews(_PR, since=9999999999.0)

        jq = _jq_arg(mock_run)
        self.assertIn("9999999999.0", jq)
        self.assertIn("submitted_at", jq)

    def test_constructed_jq_projects_only_read_fields(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.reviews(_PR, since=0.0)

        jq = _jq_arg(mock_run)
        for field in ("author", "body", "state", "created_at"):
            self.assertIn(field, jq)

    def test_tolerates_pending_review_without_submitted_at(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.reviews(_PR, since=0.0)

        jq = _jq_arg(mock_run)
        self.assertIn('.submitted_at // "1970-01-01T00:00:00Z"', jq)

    def test_command_failure_returns_a_distinguishable_read_failure(self):
        with patch(
            "lightcycle.adapters.github.run_in_group",
            return_value=_proc("", returncode=1, stderr="gh: bad jq filter"),
        ):
            reviews = self.adapter.reviews(_PR, since=0.0)

        self.assertEqual(reviews, ReadFailure(1, "gh: bad jq filter"))

    def test_non_pr_url_returns_read_failure(self):
        reviews = self.adapter.reviews("not-a-pr-url", since=0.0)

        self.assertIsInstance(reviews, ReadFailure)


class TestPullComments(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_parses_inline_comment_with_path_and_line(self):
        payload = json.dumps(
            {
                "author": "reviewer",
                "body": "nit: rename this",
                "created_at": 1704153600.0,
                "path": "src/foo.py",
                "line": 42,
                "id": None,
                "in_reply_to_id": None,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(len(comments), 1)
        self.assertFalse(comments[0].is_top_level)
        self.assertEqual(comments[0].path, "src/foo.py")
        self.assertEqual(comments[0].line, 42)

    def test_parses_id_reply_link_and_created_at(self):
        payload = json.dumps(
            {
                "id": 111,
                "in_reply_to_id": 100,
                "author": "reviewer",
                "body": "nit: rename this",
                "created_at": 1704153600.0,
                "path": "src/foo.py",
                "line": 42,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(comments[0].id, "111")
        self.assertEqual(comments[0].in_reply_to_id, "100")
        self.assertGreater(comments[0].created_at, 0.0)

    def test_root_comment_has_no_in_reply_to_id(self):
        payload = json.dumps(
            {
                "id": 100,
                "in_reply_to_id": None,
                "author": "reviewer",
                "body": "nit: rename this",
                "created_at": 1704153600.0,
                "path": "src/foo.py",
                "line": 42,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(comments[0].id, "100")
        self.assertIsNone(comments[0].in_reply_to_id)

    def test_pull_request_review_id_is_parsed_as_a_string(self):
        payload = json.dumps(
            {"id": 100, "author": "reviewer", "body": "nit", "created_at": 1704153600.0,
             "pull_request_review_id": 555}
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(comments[0].review_id, "555")

    def test_missing_pull_request_review_id_yields_none(self):
        payload = json.dumps(
            {"id": 100, "author": "reviewer", "body": "nit", "created_at": 1704153600.0}
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertIsNone(comments[0].review_id)

    def test_multiple_comments_parsed_from_ndjson_lines(self):
        payload = "\n".join(
            json.dumps(
                {
                    "id": i,
                    "in_reply_to_id": None,
                    "author": "reviewer",
                    "body": "comment %d" % i,
                    "created_at": 1704153600.0 + i,
                    "path": "src/foo.py",
                    "line": i,
                }
            )
            for i in range(3)
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(len(comments), 3)
        self.assertEqual([c.id for c in comments], ["0", "1", "2"])

    def test_since_cutoff_is_embedded_in_constructed_jq(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.pull_comments(_PR, since=9999999999.0)

        jq = _jq_arg(mock_run)
        self.assertIn("9999999999.0", jq)
        self.assertIn("created_at", jq)

    def test_constructed_jq_projects_only_read_fields(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.pull_comments(_PR, since=0.0)

        jq = _jq_arg(mock_run)
        for field in ("author", "body", "id", "in_reply_to_id", "path", "line", "created_at"):
            self.assertIn(field, jq)

    def test_command_failure_returns_a_distinguishable_read_failure(self):
        with patch(
            "lightcycle.adapters.github.run_in_group",
            return_value=_proc("", returncode=1, stderr="gh: bad jq filter"),
        ):
            comments = self.adapter.pull_comments(_PR, since=0.0)

        self.assertEqual(comments, ReadFailure(1, "gh: bad jq filter"))

    def test_non_pr_url_returns_read_failure(self):
        comments = self.adapter.pull_comments("not-a-pr-url", since=0.0)

        self.assertIsInstance(comments, ReadFailure)


class TestComments(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_parses_top_level_comment_with_id_and_created_at(self):
        payload = json.dumps(
            {
                "id": 200,
                "author": "reviewer",
                "body": "@lc please fix this",
                "created_at": 1704153600.0,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.comments_since(_PR, since=0.0)

        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0].is_top_level)
        self.assertEqual(comments[0].id, "200")
        self.assertIsNone(comments[0].in_reply_to_id)
        self.assertGreater(comments[0].created_at, 0.0)

    def test_defaults_author_and_body_to_empty_string_when_null(self):
        payload = json.dumps(
            {
                "id": 201,
                "author": None,
                "body": None,
                "created_at": 1704153600.0,
            }
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.comments_since(_PR, since=0.0)

        self.assertEqual(comments[0].author, "")
        self.assertEqual(comments[0].body, "")

    def test_multiple_comments_parsed_from_ndjson_lines(self):
        payload = "\n".join(
            json.dumps(
                {
                    "id": i,
                    "author": "reviewer",
                    "body": "comment %d" % i,
                    "created_at": 1704153600.0 + i,
                }
            )
            for i in range(3)
        )
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc(payload)
        ):
            comments = self.adapter.comments_since(_PR, since=0.0)

        self.assertEqual(len(comments), 3)
        self.assertEqual([c.id for c in comments], ["0", "1", "2"])

    def test_since_cutoff_is_embedded_in_constructed_jq(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.comments_since(_PR, since=9999999999.0)

        jq = _jq_arg(mock_run)
        self.assertIn("9999999999.0", jq)
        self.assertIn("created_at", jq)

    def test_constructed_jq_projects_only_read_fields(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", return_value=_proc("")
        ) as mock_run:
            self.adapter.comments_since(_PR, since=0.0)

        jq = _jq_arg(mock_run)
        for field in ("author", "body", "id", "created_at"):
            self.assertIn(field, jq)

    def test_command_failure_returns_a_distinguishable_read_failure(self):
        with patch(
            "lightcycle.adapters.github.run_in_group",
            return_value=_proc("", returncode=1, stderr="gh: bad jq filter"),
        ):
            comments = self.adapter.comments_since(_PR, since=0.0)

        self.assertEqual(comments, ReadFailure(1, "gh: bad jq filter"))

    def test_non_pr_url_returns_read_failure(self):
        comments = self.adapter.comments_since("not-a-pr-url", since=0.0)

        self.assertIsInstance(comments, ReadFailure)


_NEW_SHA = "b" * 40
_OLD_SHA = "a" * 40


def _ls_remote(sha=_NEW_SHA, number=7):
    return _proc("%s\trefs/pull/%d/head\n" % (sha, number))


def _head_then(*later):
    return MagicMock(side_effect=[_ls_remote(), *later])


def _fallback_then(*later):
    return MagicMock(side_effect=[
        _proc("", returncode=128, stderr="fatal"),
        _proc(json.dumps({"headRefOid": "headsha"})), *later,
    ])


class TestLastPushTime(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_constructed_jq_requests_only_committer_date(self):
        mock_run = _head_then(_proc(""))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.last_push_time(_PR)

        args = mock_run.call_args.args[0]
        jq = _jq_arg(mock_run)
        self.assertEqual(jq, ".commit.committer.date // empty")
        self.assertNotIn("-r", args)

    def test_reads_the_head_commit_not_the_commits_list(self):
        mock_run = _fallback_then(_proc("2024-01-02T00:00:00Z\n"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.last_push_time(_PR)

        args = mock_run.call_args.args[0]
        self.assertIn("/repos/x/y/commits/headsha", args)
        self.assertFalse(any("pulls/7/commits" in a for a in args))

    def test_populated_commit_returns_parsed_timestamp(self):
        mock_run = _head_then(_proc("2024-01-02T00:00:00Z\n"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.last_push_time(_PR)

        self.assertGreater(result, 0.0)

    def test_head_sha_failure_is_returned(self):
        with patch(
            "lightcycle.adapters.github.run_in_group",
            return_value=_proc("", returncode=1, stderr="gh: auth error"),
        ):
            result = self.adapter.last_push_time(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_head_comes_from_git_ls_remote_not_gh_pr_view(self):
        mock_run = MagicMock(side_effect=[
            _ls_remote(_NEW_SHA), _proc("2024-01-02T00:00:00Z\n"),
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.last_push_time(_PR)

        argvs = [c.args[0] for c in mock_run.call_args_list]
        self.assertGreater(result, 0.0)
        self.assertIn("/repos/x/y/commits/" + _NEW_SHA, argvs[1])
        self.assertFalse(any(a[:3] == ["gh", "pr", "view"] for a in argvs))

    def test_git_argv_and_environment(self):
        mock_run = _head_then(_proc("2024-01-02T00:00:00Z\n"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.last_push_time(_PR)

        call = mock_run.call_args_list[0]
        self.assertEqual(
            call.args[0],
            ["git", "ls-remote", "https://github.com/x/y.git", "refs/pull/7/head"],
        )
        self.assertEqual(call.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_git_failures_fall_back_to_gh_pr_view(self):
        failures = {
            "non-zero exit": _proc("", returncode=128, stderr="fatal"),
            "timeout": subprocess.TimeoutExpired(cmd=["git"], timeout=30),
            "empty stdout": _proc(""),
            "non-sha token": _proc("notasha\trefs/pull/7/head\n"),
            "other ref only": _proc("%s\trefs/pull/8/head\n" % _OLD_SHA),
        }
        for name, failure in failures.items():
            with self.subTest(name):
                mock_run = MagicMock(side_effect=[
                    failure, _proc(json.dumps({"headRefOid": "headsha"})),
                    _proc("2024-01-02T00:00:00Z\n"),
                ])
                with patch("lightcycle.adapters.github.run_in_group", mock_run):
                    result = self.adapter.last_push_time(_PR)

                self.assertGreater(result, 0.0)
                self.assertIn("/repos/x/y/commits/headsha", mock_run.call_args.args[0])

    def test_git_and_gh_both_failing_returns_the_gh_read_failure(self):
        mock_run = MagicMock(side_effect=[
            _proc("", returncode=128, stderr="fatal"),
            _proc("", returncode=1, stderr="gh: auth error"),
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.last_push_time(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_empty_head_sha_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc(json.dumps({"headRefOid": ""})))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.last_push_time(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_no_commits_returns_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", _head_then(_proc(""))):
            result = self.adapter.last_push_time(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_unparseable_date_returns_read_failure(self):
        with patch(
            "lightcycle.adapters.github.run_in_group", _head_then(_proc("not-a-date\n"))
        ):
            result = self.adapter.last_push_time(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_command_failure_returns_a_distinguishable_read_failure(self):
        mock_run = _head_then(_proc("", returncode=1, stderr="gh: auth error"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.last_push_time(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_non_pr_url_returns_read_failure(self):
        result = self.adapter.last_push_time("not-a-pr-url")

        self.assertIsInstance(result, ReadFailure)


class TestDiffSignature(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _signature(self, files):
        pr_view = _proc(json.dumps({"baseRefName": "main"}))
        compare = _proc(_signed(files))
        with patch("lightcycle.adapters.github.run_in_group",
                   MagicMock(side_effect=[pr_view, compare])):
            return self.adapter.diff_signature(_PR, "abc123")

    def _over_cap(self, before, after, compared=None, **kw):
        names = compared if compared is not None else ["f%d" % i for i in range(300)]
        mock_run, calls = _by_url(_signed_names(names), _tree(before), _tree(after), **kw)
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.diff_signature(_PR, "sha1", "main")
        return result, calls

    def _assert_differ(self, a, b):
        self.assertIsInstance(a, str)
        self.assertIsInstance(b, str)
        self.assertNotEqual(a, b)

    def test_patches_differing_only_in_hunk_headers_are_equal(self):
        a = [{"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n x\n+y", "sha": "b1"}]
        b = [{"filename": "a.py", "patch": "@@ -40,2 +41,3 @@\n x\n+y", "sha": "b2"}]

        self.assertEqual(self._signature(a), self._signature(b))

    def test_an_extra_added_line_changes_the_signature(self):
        a = [{"filename": "a.py", "patch": "@@ -1 +1,2 @@\n x\n+y", "sha": "b1"}]
        b = [{"filename": "a.py", "patch": "@@ -1 +1,3 @@\n x\n+y\n+z", "sha": "b1"}]

        self.assertNotEqual(self._signature(a), self._signature(b))

    def test_a_file_without_a_patch_is_identified_by_its_blob_sha(self):
        a = [{"filename": "img.png", "patch": None, "sha": "blob1"}]
        b = [{"filename": "img.png", "patch": None, "sha": "blob2"}]

        self.assertIsInstance(self._signature(a), str)
        self.assertNotEqual(self._signature(a), self._signature(b))
        self.assertEqual(self._signature(a), self._signature(a))

    def test_file_order_does_not_change_the_signature(self):
        x = {"filename": "a.py", "patch": "+1", "sha": "s"}
        y = {"filename": "b.py", "patch": "+2", "sha": "t"}

        self.assertEqual(self._signature([x, y]), self._signature([y, x]))

    def test_non_zero_exit_is_a_read_failure(self):
        pr_view = _proc(json.dumps({"baseRefName": "main"}))
        compare = _proc("", returncode=1, stderr="gh: boom")
        with patch("lightcycle.adapters.github.run_in_group",
                   MagicMock(side_effect=[pr_view, compare])):
            result = self.adapter.diff_signature(_PR, "abc123")

        self.assertEqual(result, ReadFailure(1, "gh: boom"))

    def test_an_explicit_base_skips_the_base_lookup(self):
        mock_run = MagicMock(side_effect=[_proc(_signed([], base_tree=""))])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.diff_signature(_PR, "abc123", "trunk")

        self.assertEqual(mock_run.call_count, 1)
        self.assertIn("/repos/x/y/compare/trunk...abc123", mock_run.call_args.args[0])

    def test_under_the_cap_the_signature_is_unchanged(self):
        files = [{"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n x\n+y", "sha": "b1"}]
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(_signed(files))) as run:
            result = self.adapter.diff_signature(_PR, "sha1", "main")

        self.assertEqual(
            result, "109e16f40cd0276bb6766f31747bb98b72b6c3c11b747bf273e1301e7cc831af",
        )
        self.assertEqual(run.call_count, 1)

    def test_299_entries_sign_in_one_call(self):
        names = ["f%d" % i for i in range(299)]
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(_signed_names(names))) as run:
            result = self.adapter.diff_signature(_PR, "sha1", "main")

        self.assertIsInstance(result, str)
        self.assertEqual(run.call_count, 1)

    def test_a_change_past_the_300th_file_changes_the_signature(self):
        names = ["f%d" % i for i in range(305)]
        before = _blobs(names)
        first_head = _blobs(names, sha="s1")
        second_head = {**first_head, "f304": ("100644", "s2")}

        first, _ = self._over_cap(before, first_head)
        second, _ = self._over_cap(before, second_head)

        self._assert_differ(first, second)

    def test_300_entries_read_the_trees(self):
        names = ["f%d" % i for i in range(300)]

        result, calls = self._over_cap(_blobs(names), _blobs(names, sha="s1"))

        self.assertIsInstance(result, str)
        self.assertEqual(
            [c[2] for c in calls if "/git/commits/" in c[2]], ["/repos/x/y/git/commits/sha1"],
        )
        trees = [c[2] for c in calls if "/git/trees/" in c[2]]
        self.assertEqual(len(trees), 2)
        self.assertTrue(all(t.endswith("?recursive=1") for t in trees))

    def _rebase_read_one(self):
        names = ["f%d" % i for i in range(305)]
        before = {**_blobs(names), "base_only.py": ("100644", "x0")}
        after = {**_blobs(names, sha="s1"), "base_only.py": ("100644", "x0")}
        return before, after

    def test_a_rebase_that_leaves_the_prs_files_alone_signs_equal(self):
        before, after = self._rebase_read_one()
        moved = {"u.py": ("100644", "u"), "base_only.py": ("100644", "x1")}

        first, _ = self._over_cap(before, after)
        second, _ = self._over_cap({**before, **moved}, {**after, **moved})

        self.assertIsInstance(first, str)
        self.assertEqual(first, second)

    def test_a_rebase_over_a_shared_file_signs_as_a_change(self):
        before, after = self._rebase_read_one()

        first, _ = self._over_cap(before, after)
        second, _ = self._over_cap(
            {**before, "f0": ("100644", "b9")}, {**after, "f0": ("100644", "m9")},
        )

        self._assert_differ(first, second)

    def test_a_deleted_path_is_signed(self):
        names = ["f%d" % i for i in range(305)]
        before = _blobs(names)
        after = _blobs(names, sha="s1")
        without = {p: e for p, e in after.items() if p != "f10"}

        first, _ = self._over_cap(before, after)
        second, _ = self._over_cap(before, without)

        self._assert_differ(first, second)

    def test_a_mode_only_change_past_the_cap_changes_the_signature(self):
        names = ["f%d" % i for i in range(300)]
        before = {**_blobs(names), "run.sh": ("100644", "r0")}
        after = _blobs(names, sha="s1")

        first, _ = self._over_cap(before, {**after, "run.sh": ("100644", "r1")})
        second, _ = self._over_cap(before, {**after, "run.sh": ("100755", "r1")})

        self._assert_differ(first, second)

    def test_a_truncated_tree_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]
        mock_run, _ = _by_url(
            _signed_names(names), _tree(_blobs(names)),
            _tree(_blobs(names, sha="s1"), truncated=True),
        )
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.diff_signature(_PR, "sha1", "main")

        self.assertIsInstance(result, ReadFailure)

    def test_a_tree_diff_missing_a_compared_path_is_a_read_failure(self):
        names = ["f%d" % i for i in range(299)] + ["x.py"]
        before = {**_blobs(names[:299]), "x.py": ("100644", "same")}
        after = {**_blobs(names[:299], sha="s1"), "x.py": ("100644", "same")}

        result, _ = self._over_cap(before, after, compared=names)

        self.assertIsInstance(result, ReadFailure)

    def test_a_failed_tree_read_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]

        result, _ = self._over_cap(_blobs(names), _blobs(names, sha="s1"), fail_after=1)

        self.assertEqual(result, ReadFailure(1, "gh: boom"))

    def test_an_empty_merge_base_tree_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]
        mock_run, calls = _by_url(
            _signed_names(names, base_tree=""), _tree(_blobs(names)),
            _tree(_blobs(names, sha="s1")),
        )
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.diff_signature(_PR, "sha1", "main")

        self.assertIsInstance(result, ReadFailure)
        self.assertFalse([c for c in calls if "/git/trees/" in c[2]])

    def test_a_list_shaped_compare_reply_is_a_read_failure(self):
        reply = json.dumps([{"filename": "a.py", "patch": "+1", "sha": "s"}])
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc(reply)):
            result = self.adapter.diff_signature(_PR, "sha1", "main")

        self.assertIsInstance(result, ReadFailure)


class TestChangedFiles(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _mock_run(self, compare_stdout):
        pr_view = _proc(json.dumps({"baseRefName": "main"}))
        compare = _proc(compare_stdout)
        return MagicMock(side_effect=[pr_view, compare])

    def test_constructed_jq_requests_only_filenames(self):
        mock_run = self._mock_run("[]")
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.changed_files(_PR, "abc123")

        compare_call = mock_run.call_args_list[1]
        jq = compare_call.args[0][compare_call.args[0].index("--jq") + 1]
        self.assertIn("filename", jq)
        self.assertNotIn("patch", jq)

    def test_populated_files_returns_matching_frozenset(self):
        mock_run = self._mock_run(_compare(["src/a.py", "src/b.py"]))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertEqual(files, frozenset({"src/a.py", "src/b.py"}))

    def test_no_files_key_returns_empty_frozenset(self):
        mock_run = self._mock_run(_compare([], base_tree=""))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertEqual(files, frozenset())

    def test_compare_call_failure_returns_a_distinguishable_read_failure(self):
        pr_view = _proc(json.dumps({"baseRefName": "main"}))
        compare = _proc("", returncode=1, stderr="gh: bad jq filter")
        mock_run = MagicMock(side_effect=[pr_view, compare])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertEqual(files, ReadFailure(1, "gh: bad jq filter"))

    def test_pr_view_call_failure_returns_a_distinguishable_read_failure(self):
        pr_view = _proc("", returncode=1, stderr="gh: auth error")
        mock_run = MagicMock(side_effect=[pr_view])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertEqual(files, ReadFailure(1, "gh: auth error"))

    def test_non_pr_url_returns_a_distinguishable_read_failure(self):
        files = self.adapter.changed_files("not-a-pr-url", "abc123")

        self.assertIsInstance(files, ReadFailure)

    def test_unparseable_base_ref_returns_read_failure(self):
        pr_view = _proc("not json")
        mock_run = MagicMock(side_effect=[pr_view])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertIsInstance(files, ReadFailure)

    def test_empty_base_ref_returns_read_failure(self):
        pr_view = _proc(json.dumps({"baseRefName": ""}))
        mock_run = MagicMock(side_effect=[pr_view])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertIsInstance(files, ReadFailure)

    def test_unparseable_filenames_returns_read_failure(self):
        pr_view = _proc(json.dumps({"baseRefName": "main"}))
        compare = _proc("not json")
        mock_run = MagicMock(side_effect=[pr_view, compare])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "abc123")

        self.assertIsInstance(files, ReadFailure)

    def _over_cap(self, before, after, compared=None, **kw):
        names = compared if compared is not None else ["f%d" % i for i in range(300)]
        mock_run, calls = _by_url(_compare(names), _tree(before), _tree(after), **kw)
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "sha1", "main")
        return files, calls

    def test_a_rename_counts_its_old_and_new_path(self):
        reply = _compare(["b.py", "c.py"], previous={"b.py": "a.py"})
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(reply)) as run:
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertEqual(files, frozenset({"a.py", "b.py", "c.py"}))
        self.assertEqual(run.call_count, 1)

    def test_299_entries_make_one_call(self):
        names = ["f%d" % i for i in range(299)]
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(_compare(names))) as run:
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertEqual(files, frozenset(names))
        self.assertEqual(run.call_count, 1)

    def test_300_entries_read_the_full_set_from_the_trees(self):
        before = {**_blobs(["f%d" % i for i in range(305)]), **_blobs(["gone.py", "keep.py"])}
        after = {**_blobs(["f%d" % i for i in range(306)], sha="s1"), **_blobs(["keep.py"])}

        files, calls = self._over_cap(before, after)

        expected = frozenset(["f%d" % i for i in range(306)] + ["gone.py"])
        self.assertEqual(files, expected)
        self.assertEqual(len(files), 307)
        self.assertEqual(
            [c[2] for c in calls if "/git/commits/" in c[2]], ["/repos/x/y/git/commits/sha1"],
        )
        trees = [c[2] for c in calls if "/git/trees/" in c[2]]
        self.assertEqual(len(trees), 2)
        self.assertTrue(all(t.endswith("?recursive=1") for t in trees))

    def test_a_mode_only_change_is_touched(self):
        names = ["f%d" % i for i in range(300)]
        before = {**_blobs(names), "run.sh": ("100644", "s0")}
        after = {**_blobs(names, sha="s1"), "run.sh": ("100755", "s0")}

        files, _ = self._over_cap(before, after)

        self.assertIn("run.sh", files)

    def test_a_rename_over_the_cap_counts_both_paths(self):
        names = ["f%d" % i for i in range(300)]
        before = {**_blobs(names), "old.py": ("100644", "same")}
        after = {**_blobs(names, sha="s1"), "new.py": ("100644", "same")}

        files, _ = self._over_cap(before, after)

        self.assertIn("old.py", files)
        self.assertIn("new.py", files)

    def test_a_truncated_tree_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]
        mock_run, _ = _by_url(
            _compare(names), _tree(_blobs(names)), _tree(_blobs(names, sha="s1"), truncated=True),
        )
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertIsInstance(files, ReadFailure)

    def test_a_tree_diff_missing_a_compared_path_is_a_read_failure(self):
        names = ["f%d" % i for i in range(299)] + ["x.py"]
        before = {**_blobs(names[:299]), "x.py": ("100644", "same")}
        after = {**_blobs(names[:299], sha="s1"), "x.py": ("100644", "same")}

        files, _ = self._over_cap(before, after, compared=names)

        self.assertIsInstance(files, ReadFailure)

    def test_a_failed_tree_read_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]

        files, _ = self._over_cap(_blobs(names), _blobs(names, sha="s1"), fail_after=1)

        self.assertEqual(files, ReadFailure(1, "gh: boom"))

    def test_an_empty_merge_base_tree_is_a_read_failure(self):
        names = ["f%d" % i for i in range(300)]
        mock_run, calls = _by_url(
            _compare(names, base_tree=""), _tree(_blobs(names)), _tree(_blobs(names, sha="s1")),
        )
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertIsInstance(files, ReadFailure)
        self.assertFalse([c for c in calls if "/git/trees/" in c[2]])

    def test_a_list_shaped_compare_reply_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc('["a.py"]')):
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertIsInstance(files, ReadFailure)


class TestOwnFiles(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_own_files_reads_past_the_cap_against_the_default_branch(self):
        names = ["f%d" % i for i in range(300)]
        before = {**_blobs(names), "gone.py": ("100644", "s0")}
        after = _blobs(names + ["f300"], sha="s1")
        mock_run, calls = _by_url(_compare(names), _tree(before), _tree(after), default="trunk")
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.own_files(_PR, "sha1")

        self.assertEqual(files, frozenset(names + ["f300", "gone.py"]))
        self.assertEqual(calls[0][2], "/repos/x/y")
        self.assertIn("/repos/x/y/compare/trunk...sha1", calls[1])

    def test_own_files_counts_a_rename_under_the_cap(self):
        reply = _compare(["b.py"], previous={"b.py": "a.py"})
        mock_run = MagicMock(side_effect=[_proc("trunk\n"), _proc(reply)])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.own_files(_PR, "sha1")

        self.assertEqual(files, frozenset({"a.py", "b.py"}))


class TestCheckRuns(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _run(self, payload, total=None):
        total = len(payload) if total is None else total
        lines = "\n".join(json.dumps({**c, "total": total}) for c in payload)
        return MagicMock(return_value=_proc(lines))

    def test_parses_check_runs_into_tuples(self):
        mock_run = self._run([
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "test", "status": "completed", "conclusion": "failure"},
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(
            runs,
            (
                CheckRun(name="build", status="completed", conclusion="success"),
                CheckRun(name="test", status="completed", conclusion="failure"),
            ),
        )

    def test_check_run_url_lands_on_the_check_run(self):
        mock_run = self._run([
            {"name": "test", "status": "completed", "conclusion": "failure",
             "url": "https://github.com/x/y/actions/runs/1/job/2"},
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(runs[0].url, "https://github.com/x/y/actions/runs/1/job/2")

    def _with_runs(self, payload, runs_proc):
        lines = "\n".join(json.dumps({**c, "total": len(payload)}) for c in payload)
        return patch(
            "lightcycle.adapters.github.run_in_group",
            MagicMock(side_effect=[_proc(lines), runs_proc]),
        )

    def test_same_named_checks_get_their_own_workflow_from_the_run_id(self):
        runs = "\n".join(json.dumps(r) for r in (
            {"id": 10, "name": "scanner-python", "path": ".github/workflows/p.yml"},
            {"id": 20, "name": "scanner-kotlin", "path": ".github/workflows/k.yml"},
        ))
        payload = [
            {"name": "test (3.13)", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/10/job/1"},
            {"name": "test (3.13)", "status": "queued", "conclusion": None,
             "url": "https://github.com/x/y/actions/runs/20/job/2"},
        ]
        with self._with_runs(payload, _proc(runs)):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual([(c.workflow, c.name) for c in result],
                         [("scanner-python", "test (3.13)"), ("scanner-kotlin", "test (3.13)")])

    def test_workflow_file_is_the_base_name_of_the_run_path(self):
        runs = "\n".join(json.dumps(r) for r in (
            {"id": 10, "name": "app", "path": ".github/workflows/app.yml"},
            {"id": 20, "name": "legacy"},
        ))
        payload = [
            {"name": "build", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/10/job/1"},
            {"name": "build", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/20/job/2"},
            {"name": "ext", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/30/job/3"},
        ]
        with self._with_runs(payload, _proc(runs)):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(
            [(c.workflow, c.workflow_file) for c in result],
            [("app", "app.yml"), ("legacy", ""), ("", "")])

    def test_workflow_name_falls_back_to_the_path_basename(self):
        runs = json.dumps({"id": 10, "name": None, "path": ".github/workflows/sensors.yml"})
        payload = [{"name": "test", "status": "completed", "conclusion": "success",
                    "url": "https://github.com/x/y/actions/runs/10/job/1"}]
        with self._with_runs(payload, _proc(runs)):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(result[0].workflow, "sensors")

    def test_no_actions_url_makes_no_workflow_runs_call(self):
        mock_run = self._run([
            {"name": "codacy", "status": "completed", "conclusion": "success",
             "url": "https://app.codacy.com/x"},
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(result[0].workflow, "")

    def test_failed_workflow_runs_read_leaves_workflow_empty_not_a_read_failure(self):
        payload = [{"name": "test", "status": "completed", "conclusion": "success",
                    "url": "https://github.com/x/y/actions/runs/10/job/1"}]
        with self._with_runs(payload, _proc("", returncode=1, stderr="boom")):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertNotIsInstance(result, ReadFailure)
        self.assertEqual([(c.name, c.workflow) for c in result], [("test", "")])

    def test_mixed_checks_only_the_resolvable_one_has_a_workflow(self):
        runs = json.dumps({"id": 10, "name": "check"})
        payload = [
            {"name": "a", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/10/job/1"},
            {"name": "b", "status": "completed", "conclusion": "success",
             "url": "https://github.com/x/y/actions/runs/99/job/2"},
            {"name": "c", "status": "completed", "conclusion": "success",
             "url": "https://app.codacy.com/x"},
        ]
        with self._with_runs(payload, _proc(runs)):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual([c.workflow for c in result], ["check", "", ""])

    def test_started_at_parses_to_epoch_and_missing_is_zero(self):
        mock_run = self._run([
            {"name": "a", "status": "completed", "conclusion": "success",
             "started_at": "2026-10-20T13:57:15Z"},
            {"name": "b", "status": "queued", "conclusion": None, "started_at": None},
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(runs[0].started_at, 1792504635.0)
        self.assertEqual(runs[1].started_at, 0.0)

    def test_completed_at_parses_to_epoch_and_missing_is_zero(self):
        mock_run = self._run([
            {"name": "a", "status": "in_progress", "conclusion": "success",
             "completed_at": "2026-10-20T13:57:15Z"},
            {"name": "b", "status": "queued", "conclusion": None, "completed_at": None},
        ])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(runs[0].completed_at, 1792504635.0)
        self.assertEqual(runs[1].completed_at, 0.0)
        self.assertIn("completed_at", " ".join(mock_run.call_args[0][0]))

    def test_empty_check_runs_list(self):
        mock_run = self._run([])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(runs, ())

    def test_non_zero_exit_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="gh: auth error"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(runs, ReadFailure(1, "gh: auth error"))

    def test_invalid_json_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("not json", returncode=0))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertIsInstance(runs, ReadFailure)

    def test_every_run_across_pages_is_returned(self):
        payload = [
            {"name": "job-%d" % i, "status": "completed", "conclusion": "success"}
            for i in range(150)
        ]
        mock_run = self._run(payload)
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertEqual(len(runs), 150)
        self.assertEqual(runs[-1].name, "job-149")

    def test_requests_paginated_pages_of_100(self):
        mock_run = self._run([])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.adapter.check_runs(_PR, "sha1")

        args = mock_run.call_args.args[0]
        self.assertIn("--paginate", args)
        self.assertIn("/repos/x/y/commits/sha1/check-runs?per_page=100", args)

    def test_total_count_above_runs_returned_is_a_read_failure(self):
        mock_run = self._run(
            [{"name": "a", "status": "completed", "conclusion": "success"}], total=31
        )
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            runs = self.adapter.check_runs(_PR, "sha1")

        self.assertIsInstance(runs, ReadFailure)

    def test_unparseable_pr_url_returns_read_failure(self):
        runs = self.adapter.check_runs("not-a-pr-url", "sha1")

        self.assertIsInstance(runs, ReadFailure)


def _timeout():
    return subprocess.TimeoutExpired(cmd=["gh"], timeout=30)


class TestReadFailureMethodsTimeOutCleanly(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_last_push_time_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.last_push_time(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_comments_since_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.comments_since(_PR, since=0.0)

        self.assertIsInstance(result, ReadFailure)

    def test_pull_comments_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.pull_comments(_PR, since=0.0)

        self.assertIsInstance(result, ReadFailure)

    def test_changed_files_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.changed_files(_PR, "abc123")

        self.assertIsInstance(result, ReadFailure)

    def test_check_runs_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.check_runs(_PR, "sha1")

        self.assertIsInstance(result, ReadFailure)


class TestPrFiles(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_it_reads_the_pull_files_list_with_a_timeout_and_returns_the_lines(self):
        mock_run = MagicMock(return_value=_proc("a.py\nsrc/b.py\n"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            files = self.adapter.pr_files(_PR)

        argv = mock_run.call_args.args[0]
        self.assertEqual(argv[:3], ["gh", "api", "--paginate"])
        self.assertIn("/repos/x/y/pulls/7/files?per_page=100", argv)
        self.assertIn("timeout", mock_run.call_args.kwargs)
        self.assertEqual(files, frozenset({"a.py", "src/b.py"}))

    def test_a_nonzero_exit_returns_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc("", returncode=1, stderr="gh: Not Found")):
            files = self.adapter.pr_files(_PR)

        self.assertEqual(files, ReadFailure(1, "gh: Not Found"))

    def test_a_timeout_returns_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            files = self.adapter.pr_files(_PR)

        self.assertIsInstance(files, ReadFailure)

    def test_a_non_pr_url_returns_a_read_failure(self):
        self.assertIsInstance(self.adapter.pr_files("not-a-pr-url"), ReadFailure)


class TestReviewsTimeout(unittest.TestCase):
    def test_reviews_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = GitHubEventsAdapter().reviews(_PR, since=0.0)

        self.assertIsInstance(result, ReadFailure)


class TestIsMerged(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_is_merged_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.is_merged(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_non_zero_exit_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="gh: auth error"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.is_merged(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_invalid_json_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("not json", returncode=0))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.is_merged(_PR)

        self.assertIsInstance(result, ReadFailure)


class TestIsClosedUnmerged(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_is_closed_unmerged_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.is_closed_unmerged(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_non_zero_exit_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="gh: auth error"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.is_closed_unmerged(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_invalid_json_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("not json", returncode=0))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.is_closed_unmerged(_PR)

        self.assertIsInstance(result, ReadFailure)


class TestHeadSha(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_head_sha_returns_read_failure_on_timeout(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.head_sha(_PR)

        self.assertIsInstance(result, ReadFailure)

    def test_non_zero_exit_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="gh: auth error"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.head_sha(_PR)

        self.assertEqual(result, ReadFailure(1, "gh: auth error"))

    def test_invalid_json_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("not json", returncode=0))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.head_sha(_PR)

        self.assertIsInstance(result, ReadFailure)


class TestPrSyncState(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _read(self, data, head=None):
        view = _proc(json.dumps(data))
        mock_run = MagicMock(side_effect=[view, _ls_remote(head) if head else _proc("", returncode=1)])
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            return self.adapter.pr_sync_state(_PR), mock_run

    def test_behind_payload(self):
        result, _ = self._read(
            {"mergeStateStatus": "BEHIND", "headRefOid": "abc123", "baseRefName": "main",
             "updatedAt": "2024-01-02T00:00:00Z"})

        self.assertEqual(result, PrSync(True, False, "abc123", "x/y@main"))

    def test_head_comes_from_git_ls_remote_not_gh_pr_view(self):
        result, mock_run = self._read(
            {"mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE", "headRefOid": "abc123",
             "baseRefName": "main", "updatedAt": "2024-01-02T00:00:00Z"},
            head=_NEW_SHA)

        self.assertEqual(result.head_sha, _NEW_SHA)
        self.assertFalse(result.settled)
        argvs = [c.args[0] for c in mock_run.call_args_list]
        self.assertEqual(argvs[1][:2], ["git", "ls-remote"])

    def test_unknown_is_not_behind(self):
        result, _ = self._read(
            {"mergeStateStatus": "UNKNOWN", "headRefOid": "abc123", "baseRefName": "main",
             "updatedAt": "2024-01-02T00:00:00Z"})

        self.assertFalse(result.behind)
        self.assertFalse(result.settled)

    def test_failures(self):
        for run in (
            MagicMock(return_value=_proc("", returncode=1, stderr="auth")),
            MagicMock(return_value=_proc("not json")),
            MagicMock(side_effect=_timeout()),
        ):
            with patch("lightcycle.adapters.github.run_in_group", run):
                self.assertIsInstance(self.adapter.pr_sync_state(_PR), ReadFailure)


class TestRequiresUpToDate(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _run(self, *procs):
        return patch("lightcycle.adapters.github.run_in_group",
                     MagicMock(side_effect=list(procs)))

    def test_ruleset_strict(self):
        rules = json.dumps([
            {"type": "deletion"},
            {"type": "required_status_checks",
             "parameters": {"strict_required_status_checks_policy": True}},
        ])
        with self._run(_proc(rules)) as run:
            result = self.adapter.requires_up_to_date("x/y@main")

        self.assertIs(result, True)
        self.assertEqual(run.call_args[0][0],
                         ["gh", "api", "repos/x/y/rules/branches/main"])

    def test_ruleset_not_strict_and_protection_strict(self):
        rules = json.dumps([
            {"type": "required_status_checks",
             "parameters": {"strict_required_status_checks_policy": False}},
        ])
        with self._run(_proc(rules), _proc(json.dumps({"strict": True}))) as run:
            result = self.adapter.requires_up_to_date("x/y@main")

        self.assertIs(result, True)
        self.assertEqual(
            run.call_args[0][0],
            ["gh", "api", "repos/x/y/branches/main/protection/required_status_checks"],
        )

    def test_protection_not_strict(self):
        with self._run(_proc("[]"), _proc(json.dumps({"strict": False}))):
            self.assertIs(self.adapter.requires_up_to_date("x/y@main"), False)

    def test_not_protected_404_is_false(self):
        not_protected = _proc("", returncode=1, stderr="gh: Branch not protected (HTTP 404)")
        with self._run(_proc("[]"), not_protected):
            self.assertIs(self.adapter.requires_up_to_date("x/y@main"), False)

    def test_other_protection_error_is_read_failure(self):
        with self._run(_proc("[]"), _proc("", returncode=1, stderr="HTTP 403")):
            result = self.adapter.requires_up_to_date("x/y@main")

        self.assertIsInstance(result, ReadFailure)

    def test_rules_failures(self):
        for first in (
            _proc("", returncode=1, stderr="HTTP 500"),
            _proc("not json"),
        ):
            with self._run(first):
                self.assertIsInstance(
                    self.adapter.requires_up_to_date("x/y@main"), ReadFailure
                )

    def test_timeouts(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            self.assertIsInstance(
                self.adapter.requires_up_to_date("x/y@main"), ReadFailure
            )
        with self._run(_proc("[]"), _timeout()):
            self.assertIsInstance(
                self.adapter.requires_up_to_date("x/y@main"), ReadFailure
            )

    def test_bad_protection_json_is_read_failure(self):
        with self._run(_proc("[]"), _proc("not json")):
            self.assertIsInstance(
                self.adapter.requires_up_to_date("x/y@main"), ReadFailure
            )


class TestRequiredChecks(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _run(self, *procs):
        return patch("lightcycle.adapters.github.run_in_group",
                     MagicMock(side_effect=list(procs)))

    def _ruleset(self, *contexts):
        return _proc(json.dumps([
            {"type": "deletion"},
            {"type": "required_status_checks",
             "parameters": {"required_status_checks": [{"context": c} for c in contexts]}},
        ]))

    def _not_protected(self):
        return _proc("", returncode=1, stderr="gh: Branch not protected (HTTP 404)")

    def test_ruleset_contexts(self):
        with self._run(self._ruleset("build", "test"), self._not_protected()):
            result = self.adapter.required_checks("x/y@main")

        self.assertEqual(result, frozenset({"build", "test"}))

    def test_protection_contexts_and_checks(self):
        payload = json.dumps({"contexts": ["build"], "checks": [{"context": "test", "app_id": 1}]})
        with self._run(_proc("[]"), _proc(payload)) as run:
            result = self.adapter.required_checks("x/y@main")

        self.assertEqual(result, frozenset({"build", "test"}))
        self.assertIn("timeout", run.call_args[1])

    def test_both_sources_union(self):
        with self._run(self._ruleset("build"), _proc(json.dumps({"contexts": ["test"]}))):
            result = self.adapter.required_checks("x/y@main")

        self.assertEqual(result, frozenset({"build", "test"}))

    def test_neither_gives_none(self):
        with self._run(_proc("[]"), self._not_protected()):
            self.assertIsNone(self.adapter.required_checks("x/y@main"))

    def test_empty_union_gives_none(self):
        with self._run(self._ruleset(), _proc(json.dumps({"contexts": [], "checks": []}))):
            self.assertIsNone(self.adapter.required_checks("x/y@main"))

    def test_ruleset_with_failing_protection_is_read_failure(self):
        with self._run(self._ruleset("build"), _proc("", returncode=1, stderr="HTTP 403")):
            self.assertIsInstance(self.adapter.required_checks("x/y@main"), ReadFailure)

    def test_rules_failures_and_timeouts(self):
        for first in (_proc("", returncode=1, stderr="HTTP 500"), _proc("not json")):
            with self._run(first):
                self.assertIsInstance(self.adapter.required_checks("x/y@main"), ReadFailure)
        with self._run(_proc("[]"), _timeout()):
            self.assertIsInstance(self.adapter.required_checks("x/y@main"), ReadFailure)
        with self._run(_proc("[]"), _proc("not json")):
            self.assertIsInstance(self.adapter.required_checks("x/y@main"), ReadFailure)


class TestRateLimit(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _read(self, proc):
        with patch("lightcycle.adapters.github.run_in_group", return_value=proc) as run:
            return self.adapter.rate_limit(), run

    def test_reads_the_core_bucket_through_one_gh_api_rate_limit_call(self):
        payload = json.dumps({"resources": {
            "core": {"limit": 5000, "remaining": 4261, "reset": 1792503970, "used": 739},
            "graphql": {"limit": 5000, "remaining": 1, "reset": 1},
        }})

        result, run = self._read(_proc(payload))

        self.assertEqual(result, RateLimit(limit=5000, remaining=4261, reset=1792503970))
        self.assertEqual(run.call_args.args[0], ["gh", "api", "rate_limit"])
        self.assertEqual(run.call_count, 1)

    def test_a_failed_gh_call_is_a_read_failure_not_zeros(self):
        result, _ = self._read(_proc(returncode=1, stderr="rate limit exceeded"))

        self.assertIsInstance(result, ReadFailure)
        self.assertEqual(result.returncode, 1)

    def test_a_missing_core_bucket_is_a_read_failure(self):
        result, _ = self._read(_proc(json.dumps({"resources": {}})))

        self.assertIsInstance(result, ReadFailure)

    def test_a_non_integer_field_is_a_read_failure(self):
        payload = json.dumps({"resources": {"core": {"limit": 5000, "remaining": "n/a", "reset": 1}}})

        result, _ = self._read(_proc(payload))

        self.assertIsInstance(result, ReadFailure)

    def test_a_missing_field_is_a_read_failure(self):
        payload = json.dumps({"resources": {"core": {"limit": 5000, "remaining": 10}}})

        result, _ = self._read(_proc(payload))

        self.assertIsInstance(result, ReadFailure)

    def test_unparseable_output_is_a_read_failure(self):
        result, _ = self._read(_proc("not json"))

        self.assertIsInstance(result, ReadFailure)


class TestUpdateBranch(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_argv_pins_expected_head_and_rebases(self):
        mock_run = MagicMock(return_value=_proc("{}"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.update_branch(_PR, "abc123")

        self.assertIsNone(result)
        self.assertEqual(
            mock_run.call_args[0][0],
            ["gh", "api", "-X", "PUT", "repos/x/y/pulls/7/update-branch",
             "-f", "expected_head_sha=abc123", "-f", "update_method=rebase"],
        )

    def test_refusal_is_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="HTTP 422"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            self.assertEqual(self.adapter.update_branch(_PR, "abc"), ReadFailure(1, "HTTP 422"))

    def test_timeout_is_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            self.assertIsInstance(self.adapter.update_branch(_PR, "abc"), ReadFailure)


if __name__ == "__main__":
    unittest.main()


_ISSUE = "https://github.com/x/y/issues/3"


class TestIssueState(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_closed_issue_returns_state_and_passes_a_timeout(self):
        mock_run = MagicMock(return_value=_proc(json.dumps({"state": "CLOSED"})))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.issue_state(_ISSUE)

        self.assertEqual(result, "CLOSED")
        self.assertEqual(
            mock_run.call_args.args[0], ["gh", "issue", "view", _ISSUE, "--json", "state"])
        self.assertIn("timeout", mock_run.call_args.kwargs)

    def test_non_zero_exit_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("", returncode=1, stderr="not found"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.issue_state(_ISSUE)

        self.assertEqual(result, ReadFailure(1, "not found"))

    def test_timeout_returns_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=_timeout()):
            result = self.adapter.issue_state(_ISSUE)

        self.assertIsInstance(result, ReadFailure)

    def test_invalid_json_returns_read_failure(self):
        mock_run = MagicMock(return_value=_proc("nope"))
        with patch("lightcycle.adapters.github.run_in_group", mock_run):
            result = self.adapter.issue_state(_ISSUE)

        self.assertIsInstance(result, ReadFailure)


def _listing_page(rows):
    return _proc("\n".join(json.dumps(r) for r in rows))


def _row(n, updated, state="open", merged_at=None):
    return {
        "url": "https://github.com/x/y/pull/%d" % n, "updated_at": updated,
        "state": state, "merged_at": merged_at,
    }


class TestListPrs(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_returns_rows_at_or_after_the_cutoff_with_state_and_merge(self):
        page = [
            _row(3, "2026-01-03T00:00:00Z", "closed", "2026-01-03T00:00:00Z"),
            _row(2, "2026-01-02T00:00:00Z"),
            _row(1, "2026-01-01T00:00:00Z"),
        ]
        cutoff = 1767312000.0

        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_listing_page(page)) as run:
            listed = self.adapter.list_prs("x/y", cutoff)

        self.assertEqual([p.url[-1] for p in listed], ["3", "2"])
        self.assertTrue(listed[0].merged)
        self.assertEqual(listed[0].state, "closed")
        self.assertFalse(listed[1].merged)
        self.assertEqual(run.call_count, 1)
        argv = run.call_args.args[0]
        self.assertIn("repos/x/y/pulls?state=all&sort=updated&direction=desc&per_page=100&page=1",
                      argv)

    def test_pages_only_until_a_row_older_than_the_cutoff(self):
        full = [_row(n, "2026-02-01T00:00:00Z") for n in range(100)]
        tail = [_row(200, "2026-01-01T00:00:00Z")]

        with patch("lightcycle.adapters.github.run_in_group",
                   side_effect=[_listing_page(full), _listing_page(tail)]) as run:
            listed = self.adapter.list_prs("x/y", 1769904000.0)

        self.assertEqual(len(listed), 100)
        self.assertEqual(run.call_count, 2)

    def test_stops_after_a_short_page_even_when_every_row_is_newer(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_listing_page([_row(1, "2026-02-01T00:00:00Z")])) as run:
            self.adapter.list_prs("x/y", 0.0)

        self.assertEqual(run.call_count, 1)

    def test_a_failing_call_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(returncode=1, stderr="boom")):
            self.assertIsInstance(self.adapter.list_prs("x/y", 0.0), ReadFailure)


class TestRepoInlineComments(unittest.TestCase):
    def test_maps_api_urls_to_pr_urls(self):
        out = "\n".join(
            json.dumps({"url": u}) for u in [
                "https://api.github.com/repos/x/y/pulls/7",
                "https://api.github.com/repos/x/y/pulls/7",
                "https://api.github.com/repos/x/y/pulls/9",
            ])

        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(out)) as run:
            urls = GitHubEventsAdapter().repo_inline_comments("x/y", 1767225600.0)

        self.assertEqual(urls, frozenset([
            "https://github.com/x/y/pull/7", "https://github.com/x/y/pull/9"]))
        self.assertIn(
            "repos/x/y/pulls/comments?since=2026-01-01T00:00:00Z&sort=updated"
            "&direction=desc&per_page=100", run.call_args.args[0])

    def test_asks_gh_for_objects_not_bare_strings(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc("")) as run:
            GitHubEventsAdapter().repo_inline_comments("x/y", 1767225600.0)

        jq = run.call_args.args[0][run.call_args.args[0].index("--jq") + 1]
        self.assertEqual(jq, ".[] | {url: .pull_request_url}")

    def test_an_empty_result_is_an_empty_set(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("")):
            urls = GitHubEventsAdapter().repo_inline_comments("x/y", 1767225600.0)

        self.assertEqual(urls, frozenset())

    def test_a_raw_string_line_from_a_scalar_filter_is_a_read_failure(self):
        raw = "https://api.github.com/repos/x/y/pulls/7\n"
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc(raw)):
            rows = GitHubEventsAdapter()._gh_api_lines("repos/x/y/pulls/comments", ".[] | .pull_request_url")

        self.assertIsInstance(rows, ReadFailure)
        self.assertEqual(rows.returncode, -1)


class TestBranchTipAndPrView(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def test_authenticated_login_with_empty_stdout_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("")):
            self.assertIsInstance(self.adapter.authenticated_login(), ReadFailure)

    def test_authenticated_login_returns_the_login(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("octocat\n")):
            self.assertEqual(self.adapter.authenticated_login(), "octocat")

    def test_branch_tip_returns_the_sha(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("abc123\n")):
            self.assertEqual(self.adapter.branch_tip("x/y", "main"), "abc123")

    def test_branch_tip_failure_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(returncode=1, stderr="404")):
            self.assertIsInstance(self.adapter.branch_tip("x/y", "main"), ReadFailure)

    def test_pr_view_parses_every_field_of_the_shared_view(self):
        payload = json.dumps({
            "state": "OPEN", "headRefOid": "h1", "baseRefName": "main",
            "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY",
            "updatedAt": "2026-01-01T00:00:00Z",
        })

        run = MagicMock(side_effect=[_proc(payload), _proc("", returncode=1)])

        with patch("lightcycle.adapters.github.run_in_group", run):
            view = self.adapter.pr_view(_PR)

        self.assertEqual(view.state, "OPEN")
        self.assertEqual(view.head_sha, "h1")
        self.assertEqual(view.base_ref, "main")
        self.assertEqual(view.base_key, "x/y@main")
        self.assertEqual(view.mergeable, "CONFLICTING")
        self.assertEqual(view.merge_state_status, "DIRTY")
        self.assertEqual(view.updated_at, 1767225600.0)
        self.assertEqual(run.call_count, 2)
        self.assertIn(
            "state,headRefOid,baseRefName,mergeable,mergeStateStatus,updatedAt,"
            "headRefName,isCrossRepository,isDraft",
            run.call_args_list[0].args[0])

    def test_pr_view_reads_is_draft(self):
        for extra, expected in (({"isDraft": True}, True), ({"isDraft": False}, False), ({}, False)):
            view, run = self._branch_view(_proc("", returncode=1), **extra)

            self.assertIs(view.draft, expected)
            self.assertIn("isDraft", run.call_args_list[0].args[0][-1])

    def test_pr_sync_state_carries_a_draft_view(self):
        run = MagicMock(side_effect=[self._view_payload(isDraft=True), _proc("", returncode=1)])
        with patch("lightcycle.adapters.github.run_in_group", run):
            sync = self.adapter.pr_sync_state(_PR)

        self.assertIs(sync.draft, True)

    def _view_payload(self, head=_OLD_SHA, **extra):
        return _proc(json.dumps({
            "state": "OPEN", "headRefOid": head, "baseRefName": "main",
            "mergeable": "MERGEABLE", "mergeStateStatus": "BEHIND",
            "updatedAt": "2026-01-01T00:00:00Z", **extra,
        }))

    def _branch_view(self, git, **extra):
        run = MagicMock(side_effect=[self._view_payload(**extra), git])
        with patch("lightcycle.adapters.github.run_in_group", run):
            return self.adapter.pr_view(_PR), run

    def test_pr_view_names_both_refs_in_one_ls_remote_call(self):
        git = _proc("%s\trefs/pull/7/head\n%s\trefs/heads/feat/x\n" % (_OLD_SHA, _NEW_SHA))

        view, run = self._branch_view(git, headRefName="feat/x", isCrossRepository=False)

        argv = run.call_args_list[1].args[0]
        self.assertEqual(run.call_count, 2)
        self.assertEqual(argv[:2], ["git", "ls-remote"])
        self.assertIn("refs/pull/7/head", argv)
        self.assertIn("refs/heads/feat/x", argv)
        self.assertEqual(view.head_sha, _OLD_SHA)
        self.assertEqual(view.branch_sha, _NEW_SHA)

    def test_branch_sha_is_empty_when_it_cannot_be_trusted(self):
        listed_pull_only = _ls_remote(_OLD_SHA)
        cases = {
            "branch not listed": (listed_pull_only, dict(headRefName="feat/x", isCrossRepository=False)),
            "not a sha": (_proc("%s\trefs/pull/7/head\nnothex\trefs/heads/feat/x\n" % _OLD_SHA),
                          dict(headRefName="feat/x", isCrossRepository=False)),
            "call fails": (_proc("", returncode=128, stderr="fatal"),
                           dict(headRefName="feat/x", isCrossRepository=False)),
            "call times out": (subprocess.TimeoutExpired("git", 1),
                               dict(headRefName="feat/x", isCrossRepository=False)),
            "cross repository": (_proc("%s\trefs/pull/7/head\n%s\trefs/heads/feat/x\n" % (_OLD_SHA, _NEW_SHA)),
                                 dict(headRefName="feat/x", isCrossRepository=True)),
            "empty head ref name": (_proc("%s\trefs/pull/7/head\n" % _OLD_SHA),
                                    dict(headRefName="", isCrossRepository=False)),
        }
        for name, (git, extra) in cases.items():
            with self.subTest(name):
                view, _ = self._branch_view(git, **extra)

                self.assertEqual(view.branch_sha, "")

    def test_a_missing_branch_ref_still_carries_the_pull_ref_head(self):
        view, _ = self._branch_view(
            _ls_remote(_NEW_SHA), headRefName="feat/x", isCrossRepository=False)

        self.assertEqual(view.head_sha, _NEW_SHA)
        self.assertEqual(view.branch_sha, "")

    def test_head_lags_branch_only_when_both_shas_differ(self):
        for pull, branch, expected in [
            (_OLD_SHA, _NEW_SHA, True), (_OLD_SHA, _OLD_SHA, False), (_OLD_SHA, None, False),
        ]:
            with self.subTest(pull=pull, branch=branch):
                lines = "%s\trefs/pull/7/head\n" % pull
                if branch:
                    lines += "%s\trefs/heads/feat/x\n" % branch
                run = MagicMock(side_effect=[
                    self._view_payload(headRefName="feat/x", isCrossRepository=False), _proc(lines)])
                with patch("lightcycle.adapters.github.run_in_group", run):
                    self.assertIs(self.adapter.head_lags_branch(_PR), expected)

    def test_head_lags_branch_passes_a_read_failure_through(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc("", returncode=1, stderr="boom")):
            self.assertIsInstance(self.adapter.head_lags_branch(_PR), ReadFailure)

    def _view_with_git(self, git, head=_OLD_SHA):
        run = MagicMock(side_effect=[self._view_payload(head), git])
        with patch("lightcycle.adapters.github.run_in_group", run):
            return self.adapter.pr_view(_PR), run

    def test_pr_view_takes_the_git_head_and_marks_merge_state_unknown(self):
        view, _ = self._view_with_git(_ls_remote(_NEW_SHA))

        self.assertEqual(view.head_sha, _NEW_SHA)
        self.assertEqual(view.mergeable, "UNKNOWN")
        self.assertEqual(view.merge_state_status, "UNKNOWN")
        self.assertEqual(view.base_ref, "main")

    def test_pr_view_with_agreeing_heads_keeps_the_api_merge_state(self):
        view, _ = self._view_with_git(_ls_remote(_OLD_SHA))

        self.assertEqual(view.head_sha, _OLD_SHA)
        self.assertEqual(view.mergeable, "MERGEABLE")
        self.assertEqual(view.merge_state_status, "BEHIND")

    def test_pr_view_falls_back_to_the_api_head_when_git_fails(self):
        failures = {
            "non-zero exit": _proc("", returncode=128, stderr="fatal"),
            "timeout": subprocess.TimeoutExpired("git", 1),
            "empty stdout": _proc(""),
            "non-sha token": _proc("nothex\trefs/pull/7/head\n"),
        }
        for name, git in failures.items():
            with self.subTest(name):
                run = MagicMock(side_effect=[self._view_payload(), git])
                with patch("lightcycle.adapters.github.run_in_group", run):
                    view = self.adapter.pr_view(_PR)

                self.assertEqual(view.head_sha, _OLD_SHA)
                self.assertEqual(view.mergeable, "MERGEABLE")
                self.assertEqual(view.merge_state_status, "BEHIND")

    def test_pr_view_failure_makes_no_git_call(self):
        run = MagicMock(side_effect=[_proc("", returncode=1, stderr="boom")])

        with patch("lightcycle.adapters.github.run_in_group", run):
            result = self.adapter.pr_view(_PR)

        self.assertIsInstance(result, ReadFailure)
        self.assertEqual(run.call_count, 1)

    def test_pr_view_with_empty_api_head_carries_the_git_head(self):
        view, _ = self._view_with_git(_ls_remote(_NEW_SHA), head="")

        self.assertEqual(view.head_sha, _NEW_SHA)

    def test_pr_view_with_bad_json_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("{}")):
            self.assertIsInstance(self.adapter.pr_view(_PR), ReadFailure)

    def test_changed_files_with_a_base_makes_only_the_compare_call(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(_compare(["a.py"]))) as run:
            files = self.adapter.changed_files(_PR, "sha1", "main")

        self.assertEqual(files, frozenset(["a.py"]))
        self.assertEqual(run.call_count, 1)
        self.assertIn("/repos/x/y/compare/main...sha1", run.call_args.args[0])


class TestWorkflowSources(unittest.TestCase):
    def _run(self, side_effect):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=side_effect) as run:
            return GitHubEventsAdapter().workflow_sources(_PR, "sha1"), run

    def test_a_listing_and_file_reads_give_the_workflow_files(self):
        result, run = self._run([
            _proc(json.dumps(["ci.yml", "notes.md", "b.yaml"])),
            _proc("name: ci\n"),
            _proc("name: b\n"),
        ])
        self.assertEqual(result, (WorkflowFile("ci.yml", "name: ci\n"), WorkflowFile("b.yaml", "name: b\n")))
        listing = run.call_args_list[0].args[0]
        self.assertIn("repos/x/y/contents/.github/workflows?ref=sha1", listing)
        raw = run.call_args_list[1].args[0]
        self.assertIn("Accept: application/vnd.github.raw", raw)
        self.assertIn("repos/x/y/contents/.github/workflows/ci.yml?ref=sha1", raw)
        for call in run.call_args_list:
            self.assertIsNotNone(call.kwargs["timeout"])

    def test_a_404_listing_means_no_workflow_directory(self):
        result, _ = self._run([_proc("", 1, "gh: Not Found (HTTP 404)")])
        self.assertEqual(result, ())

    def test_another_listing_failure_is_a_read_failure(self):
        result, _ = self._run([_proc("", 1, "gh: HTTP 500")])
        self.assertEqual(result, ReadFailure(1, "gh: HTTP 500"))

    def test_a_failed_file_read_gives_that_file_no_text_without_failing_the_call(self):
        result, _ = self._run([
            _proc(json.dumps(["a.yml", "b.yml"])),
            _proc("", 1, "boom"),
            _proc("name: b\n"),
        ])
        self.assertEqual(result, (WorkflowFile("a.yml", None), WorkflowFile("b.yml", "name: b\n")))

    def test_a_timeout_on_the_listing_is_a_read_failure(self):
        result, _ = self._run(subprocess.TimeoutExpired("gh", 30))
        self.assertIsInstance(result, ReadFailure)


class TestWorkflowRuns(unittest.TestCase):
    def test_sums_the_two_pull_request_events(self):
        with patch("lightcycle.adapters.github.run_in_group", side_effect=[_proc("1\n"), _proc("2\n")]) as run:
            result = GitHubEventsAdapter().workflow_runs(_PR, "sha1")
        self.assertEqual(result, 3)
        urls = [c.args[0][2] for c in run.call_args_list]
        self.assertEqual(urls, [
            "repos/x/y/actions/runs?head_sha=sha1&event=pull_request",
            "repos/x/y/actions/runs?head_sha=sha1&event=pull_request_target",
        ])

    def test_a_failed_call_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("", 1, "boom")):
            result = GitHubEventsAdapter().workflow_runs(_PR, "sha1")
        self.assertEqual(result, ReadFailure(1, "boom"))


class TestPrWorkflowRuns(unittest.TestCase):
    def test_lists_the_runs_of_both_pull_request_events(self):
        rows = [
            _proc(json.dumps({"name": "check", "path": ".github/workflows/check.yml", "status": "queued", "url": "u1"}) + "\n"),
            _proc(json.dumps({"name": "t", "path": ".github/workflows/t.yml", "status": "completed", "url": "u2"}) + "\n"),
        ]
        with patch("lightcycle.adapters.github.run_in_group", side_effect=rows) as run:
            result = GitHubEventsAdapter().pr_workflow_runs(_PR, "sha1")

        self.assertEqual(result, (
            WorkflowRun("check", "check.yml", "queued", "u1"),
            WorkflowRun("t", "t.yml", "completed", "u2"),
        ))
        argvs = [c.args[0] for c in run.call_args_list]
        self.assertIn("head_sha=sha1&event=pull_request&per_page=100", " ".join(argvs[0]))
        self.assertIn("head_sha=sha1&event=pull_request_target&per_page=100", " ".join(argvs[1]))
        for argv in argvs:
            self.assertIn("--paginate", argv)

    def test_a_failed_call_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("", 1, "boom")):
            result = GitHubEventsAdapter().pr_workflow_runs(_PR, "sha1")

        self.assertEqual(result, ReadFailure(1, "boom"))

    def test_a_missing_status_reads_as_unfinished(self):
        row = _proc(json.dumps({"name": "check", "path": ".github/workflows/check.yml", "url": "u1"}) + "\n")
        with patch("lightcycle.adapters.github.run_in_group", side_effect=[row, _proc("")]):
            result = GitHubEventsAdapter().pr_workflow_runs(_PR, "sha1")

        self.assertEqual(result, (WorkflowRun("check", "check.yml", "", "u1"),))


_STACK_URL = "https://github.com/acme/widget/stack/3"


def _stack_body(entries, base="main"):
    return json.dumps({
        "number": 3, "base": {"ref": base}, "open": True,
        "pull_requests": [
            {"number": n, "state": state, "merged_at": merged, "head": {"ref": ref, "sha": "sha-" + ref}}
            for n, state, merged, ref in entries
        ],
    })


class TestStackView(unittest.TestCase):
    def setUp(self):
        self.adapter = GitHubEventsAdapter()

    def _view(self, entries, **kw):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc(_stack_body(entries, **kw))) as run:
            return self.adapter.stack_view(_STACK_URL), run

    def test_a_merged_bottom_layer_retargets_the_next_to_the_stack_base(self):
        layers, run = self._view([
            (4, "closed", "2026-01-01T00:00:00Z", "a"), (5, "open", None, "b"), (6, "open", None, "c"),
        ])

        self.assertEqual(layers, (
            StackLayer(4, "https://github.com/acme/widget/pull/4", "a", "main", "sha-a", "merged"),
            StackLayer(5, "https://github.com/acme/widget/pull/5", "b", "main", "sha-b", "open"),
            StackLayer(6, "https://github.com/acme/widget/pull/6", "c", "b", "sha-c", "open"),
        ))
        self.assertEqual(run.call_args.args[0], ["gh", "api", "repos/acme/widget/stacks/3"])

    def test_with_nothing_merged_each_layer_sits_on_the_one_below(self):
        layers, _ = self._view([(4, "open", None, "a"), (5, "open", None, "b"), (6, "open", None, "c")])

        self.assertEqual([l.base_ref for l in layers], ["main", "a", "b"])

    def test_a_closed_entry_without_merged_at_is_closed(self):
        layers, _ = self._view([(4, "closed", None, "a")])

        self.assertEqual(layers[0].state, "closed")

    def test_an_empty_stack_is_an_empty_tuple(self):
        layers, _ = self._view([])

        self.assertEqual(layers, ())

    def test_a_non_zero_exit_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group",
                   return_value=_proc("", returncode=1, stderr="gh: Not Found")):
            self.assertEqual(self.adapter.stack_view(_STACK_URL), ReadFailure(1, "gh: Not Found"))

    def test_unparseable_json_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("not json")):
            self.assertIsInstance(self.adapter.stack_view(_STACK_URL), ReadFailure)

    def test_a_malformed_stack_url_fails_without_running_gh(self):
        with patch("lightcycle.adapters.github.run_in_group") as run:
            result = self.adapter.stack_view("https://github.com/acme/widget/pull/3")

        self.assertEqual(result.returncode, -1)
        run.assert_not_called()

    def test_a_body_missing_the_expected_fields_is_a_read_failure(self):
        with patch("lightcycle.adapters.github.run_in_group", return_value=_proc("{}")):
            self.assertIsInstance(self.adapter.stack_view(_STACK_URL), ReadFailure)
