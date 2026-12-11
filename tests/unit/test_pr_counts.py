import unittest

from lightcycle.domain.runs import PhaseRun, RunState, prs_merged_of, prs_of

_PR = "https://github.com/a/b/pull/1"


def _run(state, pr):
    return PhaseRun(
        id="LC-1.p1.code", item="LC-1", pass_id="LC-1.p1", phase="code", branch=None, pr=pr,
        content_pin=None, comments_dispatched_through=None, comments_handled_through=None,
        state=state, opened_at="2026-01-01T00:00:00+00:00", closed_at=None,
    )


class TestPrCounts(unittest.TestCase):
    runs = (
        _run(RunState.OPEN, _PR),
        _run(RunState.MERGED, _PR),
        _run(RunState.MERGED, None),
        _run(RunState.ABANDONED, _PR),
    )

    def test_prs_of_counts_only_runs_with_a_pr(self):
        self.assertEqual(prs_of(self.runs), 3)

    def test_prs_merged_of_counts_only_merged_runs_with_a_pr(self):
        self.assertEqual(prs_merged_of(self.runs), 1)
