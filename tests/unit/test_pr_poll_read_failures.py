import time
import unittest

from lightcycle.application.pool.pr_poll import PrPoll
from lightcycle.application.pool.pr_snapshot import PrSnapshot
from lightcycle.application.pool.pr_writes import PrWrites
from tests.support.fake_github import FakeGitHub

_PR = "https://github.com/acme/widget/pull/1"
_REPO = "acme/widget"


class _Log:
    def append_run_log(self, text):
        pass


def _poll(github):
    snapshot = PrSnapshot(github)
    return PrPoll(github, snapshot, PrWrites(time.monotonic), _Log()), snapshot


def _round(poll, snapshot, now):
    snapshot.head_sha(_PR)
    poll.run(snapshot.take_wanted(), now, 10)


def _github(**kwargs):
    return FakeGitHub(updated_ats={_PR: 1.0}, head_shas={_PR: "a"}, **kwargs)


class TestPrPollReadFailures(unittest.TestCase):
    def test_a_list_prs_failing_three_polls_is_published(self):
        github = _github()
        poll, snapshot = _poll(github)
        _round(poll, snapshot, 0.0)
        self.assertEqual(poll.read_failures(), ())
        github._failing_calls.add("list_prs")

        _round(poll, snapshot, 60.0)
        _round(poll, snapshot, 120.0)
        self.assertEqual(poll.read_failures()[0].ticks, 2)
        _round(poll, snapshot, 180.0)

        records = poll.read_failures()
        self.assertEqual(len(records), 1)
        self.assertEqual(
            (records[0].phase, records[0].ticks, records[0].first_at, records[0].error),
            ("list_prs acme/widget", 3, 60.0, "exit 1: boom"))

    def test_every_polled_read_is_noted_when_it_fails(self):
        for read in ("list_prs", "repo_inline_comments"):
            with self.subTest(read=read):
                github = _github()
                poll, snapshot = _poll(github)
                _round(poll, snapshot, 0.0)
                github._failing_calls.add(read)
                _round(poll, snapshot, 60.0)
                self.assertEqual([r.phase for r in poll.read_failures()],
                                 ["%s %s" % (read, _REPO)])
                github._failing_calls.discard(read)
                _round(poll, snapshot, 120.0)
                self.assertEqual(poll.read_failures(), ())

        for read in ("pr_view", "last_push_time", "comments_since", "pull_comments", "reviews"):
            with self.subTest(read=read):
                github = _github(failing_calls=[read])
                poll, snapshot = _poll(github)
                _round(poll, snapshot, 0.0)
                self.assertIn("%s %s" % (read, _PR), [r.phase for r in poll.read_failures()])
                github._failing_calls.discard(read)
                _round(poll, snapshot, 60.0)
                self.assertEqual(poll.read_failures(), ())

        github = _github()
        poll, snapshot = _poll(github)
        _round(poll, snapshot, 0.0)
        github._failing_calls.add("branch_tip")
        github.advance_base(_REPO, "main")
        for now in (60.0, 120.0):
            _round(poll, snapshot, now)
        names = [r.phase for r in poll.read_failures()]
        self.assertTrue(any(n.startswith("branch_tip %s@" % _REPO) for n in names), names)

        for read, wanted in (("changed_files", "files"), ("check_runs", "checks")):
            with self.subTest(read=read):
                github = _github(failing_calls=[read])
                poll, snapshot = _poll(github)
                _round(poll, snapshot, 0.0)
                if wanted == "files":
                    snapshot.changed_files(_PR, "a")
                else:
                    snapshot.check_runs(_PR, "a")
                poll.run(snapshot.take_wanted(), 60.0, 10)
                self.assertIn("%s %s" % (read, _PR), [r.phase for r in poll.read_failures()])
                github._failing_calls.discard(read)
                poll.run(snapshot.take_wanted(), 120.0, 10)
                self.assertNotIn("%s %s" % (read, _PR), [r.phase for r in poll.read_failures()])

    def test_a_required_checks_failure_counts_though_its_log_line_is_deduplicated(self):
        github = _github(failing_calls=["required_checks"])
        poll, snapshot = _poll(github)
        _round(poll, snapshot, 0.0)
        for now in (60.0, 120.0, 180.0):
            snapshot.check_runs(_PR, "a")
            poll.run(snapshot.take_wanted(), now, 10)

        records = [r for r in poll.read_failures() if r.phase.startswith("required_checks ")]
        self.assertEqual(len(records), 1)
        self.assertGreaterEqual(records[0].ticks, 3)
