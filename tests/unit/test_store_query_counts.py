import datetime
import unittest

from lightcycle.adapters.tui.done_list import build_done_rows
from lightcycle.application.flow.engine_steps import SUMMARY_ORIGIN_LABEL
from lightcycle.application.work import CATEGORY_ALL, DoneInput, DoneUseCase
from lightcycle.application.work.report import ReportInput, ReportUseCase
from lightcycle.domain.work import DayFilter

from lightcycle.application.work import SearchInput, SearchUseCase
from lightcycle.application.work.watched_steps import watched_step_ids
from tests.support.query_counter import QueryCounter
from tests.support.sqlite_store_factory import make_sqlite_store
from tests.support.step_factory import create_owned_step


def _search_query_count(unrelated_count):
    s = make_sqlite_store()
    matched = s.create_item("a needle to find", "a description", shortcode="GRID")
    for i in range(unrelated_count):
        item = s.create_item("unrelated %d" % i, "a description", shortcode="GRID")
        s.create_step(item=item)
    counter = QueryCounter(s._conn)
    resp = SearchUseCase(s).execute(SearchInput(text="needle"))
    assert [m.node.id for m in resp.matches] == [matched]
    return counter.count


def _item_rollup_query_count(done_child_count):
    s = make_sqlite_store()
    item = s.create_item("item", "a description", shortcode="GRID")
    for i in range(done_child_count):
        step = s.create_step(item=item)
        s.complete_node(step, "done")
    counter = QueryCounter(s._conn)
    s.get_node(item)
    return counter.count


def _closed_store(closed_count):
    s = make_sqlite_store()
    for i in range(closed_count):
        item = s.create_item("closed %d" % i, "a description", shortcode="GRID")
        for _ in range(3):
            step = create_owned_step(s, "step", role="agent", item=item)
            s.claim_ready("agent")
            s.complete_node(step, "done")
        if i % 5 == 0:
            s.label_add(item, SUMMARY_ORIGIN_LABEL)
        s.complete_node(item, "merged", disposition="completed")
    return s


def _done_load_query_count(closed_count):
    s = _closed_store(closed_count)
    counter = QueryCounter(s._conn)
    use_case = DoneUseCase(s)
    resp = use_case.execute(DoneInput(category=CATEGORY_ALL))
    assert resp.rows
    use_case.counts()
    build_done_rows(s, resp.rows, datetime.datetime(2026, 1, 5).astimezone(), {})
    return counter.count


def _report_query_count(closed_count):
    s = _closed_store(closed_count)
    counter = QueryCounter(s._conn)
    resp = ReportUseCase(s).execute(ReportInput(DayFilter.all_time()))
    assert resp.completed > 0
    return counter.count


class TestDoneAndReportQueryCount(unittest.TestCase):
    def test_a_done_load_issues_the_same_number_of_queries_at_10_and_200_closed_items(self):
        self.assertEqual(_done_load_query_count(10), _done_load_query_count(200))

    def test_an_all_time_report_issues_the_same_number_of_queries_at_10_and_200_closed_items(self):
        self.assertEqual(_report_query_count(10), _report_query_count(200))


    def test_the_closed_items_signature_is_one_query_at_10_and_200_closed_items(self):
        def run(closed_count):
            s = _closed_store(closed_count)
            counter = QueryCounter(s._conn)
            s.closed_items_signature()
            return counter.count

        self.assertEqual(run(10), 1)
        self.assertEqual(run(200), 1)


class TestSearchQueryCount(unittest.TestCase):
    def test_query_count_does_not_grow_with_unmatched_population(self):
        small = _search_query_count(5)
        large = _search_query_count(200)
        self.assertEqual(small, large)


class TestWatchedStepIdsQueryCount(unittest.TestCase):
    def test_issues_no_more_queries_than_a_full_node_scan(self):
        s = make_sqlite_store()
        for i in range(20):
            step = create_owned_step(s, "step %d" % i, role="human")
            s.set_watched_step(step, "some-other-id")

        counter = QueryCounter(s._conn)
        s.all_nodes()
        baseline = counter.count

        counter.reset()
        watched_step_ids(s)

        self.assertLessEqual(counter.count, baseline)


class TestRollupQueryCount(unittest.TestCase):
    def test_get_node_query_count_does_not_grow_with_done_child_count(self):
        small = _item_rollup_query_count(3)
        large = _item_rollup_query_count(200)
        self.assertEqual(small, large)

    def test_all_nodes_query_count_does_not_grow_with_done_child_count(self):
        def run(done_child_count):
            s = make_sqlite_store()
            item = s.create_item("item", "a description", shortcode="GRID")
            for i in range(done_child_count):
                step = s.create_step(item=item)
                s.complete_node(step, "done")
            counter = QueryCounter(s._conn)
            s.all_nodes()
            return counter.count

        small = run(3)
        large = run(200)
        self.assertEqual(small, large)


_REVIEW_METAS = {
    "writer": {"model": "sonnet", "step": "write-code", "routes": {"done": "review-code"},
               "phase": "code"},
    "reviewer": {"model": "sonnet", "step": "review-code",
                 "routes": {"done": "await-merge", "rejected": "write-code"},
                 "phase": "code", "review": "done"},
    "gate": {"step": "await-merge", "phase": "code", "sends-back": "changes",
             "routes": {"changes": "write-code", "merged": "cleanup"},
             "on_pr_feedback": "handle-feedback", "on_mention_token": "@lc"},
    "handle-feedback": {"model": "sonnet", "step": "handle-feedback",
                        "routes": {"done": "await-merge"}, "phase": "code"},
}


class _ReviewFlows:
    def __init__(self):
        from tests.support.fake_fs import flow_from_metas
        self._flow = flow_from_metas(_REVIEW_METAS)

    def resolve_selection(self, selector):
        return selector

    def load_flow(self, name=None, project=None):
        return self._flow


def _close(s, item, stage, outcome="done"):
    step = create_owned_step(s, stage, role="agent", item=item, stage=stage)
    s.claim_ready("agent")
    s.complete_node(step, outcome)
    return step


def _review_yield_store(closed_count):
    import json
    from lightcycle.domain.feedback import ReviewEscape

    s = make_sqlite_store()
    for i in range(closed_count):
        item = s.create_item("closed %d" % i, "a description", shortcode="GRID", workflow="o/w@v1")
        s.open_pass(item)
        rid = s.open_run(item, s.current_pass(item).id, "code")
        s.set_pr(rid, "https://github.com/x/y/pull/%d" % i)
        _close(s, item, "write-code")
        review = _close(s, item, "review-code")
        if i % 2 == 0:
            s.add_artifact(
                review, "review-verdict", json.dumps({"pass": ["done"], "phase": "code"}),
                internal=True)
        if i % 3 == 0:
            s.add_artifact(review, "review-findings", json.dumps([]), internal=True)
        if i < 5:
            gate = _close(s, item, "await-merge", "changes")
            feedback = create_owned_step(
                s, "handle-feedback", role="agent", item=item, stage="handle-feedback")
            s.set_watched_step(feedback, gate)
            s.claim_ready("agent")
            s.complete_node(feedback, "done")
            s.add_artifact(feedback, "rework-decision", "x", label="inline:%d" % i, internal=True)
            for trigger, via in ((gate, "change-request"), (feedback, "pr-comment")):
                s.record_escape(ReviewEscape(
                    trigger_step=trigger, item=item, run_id=rid, verdict_step=review,
                    via=via, at="2026-01-01T00:00:00+00:00", note="n", source="unknown",
                    authors=None))
            fix = s.create_item("fix %d" % i, "a description", shortcode="GRID")
            s.add_artifact(fix, "caused-by", item)
            s.add_artifact(fix, "found-by", "ken")
        s.complete_node(item, "merged", disposition="completed")
    return s


def _review_yield_query_count(closed_count):
    from lightcycle.application.feedback.review_yield import ReviewYieldUseCase

    s = _review_yield_store(closed_count)
    counter = QueryCounter(s._conn)
    report = ReviewYieldUseCase(s, _ReviewFlows()).execute(None)
    rows = [row for stage in report["stages"] for row in stage["verdict_rows"]]
    escapes = [row for stage in report["stages"] for row in stage["escape_rows"]]
    assert rows
    assert any(r["kind"] == "rework" for r in escapes)
    assert any(r["kind"] == "post-merge" for r in escapes)
    return counter.count


class TestReviewYieldQueryCount(unittest.TestCase):
    def test_review_yield_issues_the_same_number_of_queries_at_10_and_200_closed_items(self):
        self.assertEqual(_review_yield_query_count(10), _review_yield_query_count(200))


if __name__ == "__main__":
    unittest.main()


def _guidance_report_query_count(delivery_count):
    from lightcycle.application.inspect.report_guidance import ReportGuidanceUseCase
    from tests.support.fake_fs import FakeFs
    from tests.support.fake_git import FakeGit
    from tests.support.fake_github import FakeGitHub
    from tests.unit.test_doctor import FakeWorkflowBundle, FakeWorkflowSource
    from tests.unit.test_report_guidance import ROOT, _cfg, _entry

    s = make_sqlite_store()
    s.add_project("guidance", local_path=ROOT)
    s.add_project("kenmclennan/lightcycle", facets=["python"])
    repos = ["kenmclennan/lightcycle", "lightcycle", "nobody/unregistered", None]
    for i in range(delivery_count):
        item = s.create_item("work %d" % i, "a description", shortcode="GRID")
        repo = repos[i % len(repos)]
        if repo:
            s.add_artifact(item, "repo", repo)
        step = create_owned_step(s, "write-code", role="agent", item=item)
        s.add_artifact(step, "guidance-delivered", "a", internal=True)
        if i % 3 == 0:
            s.add_artifact(step, "guidance-cited", "a", internal=True)
    files = {"a.md": _entry(facets=["python"])}
    git = FakeGit(ref="origin/main", ref_files={"origin/main": dict(files)},
                  added={"a.md": "2020-01-01T00:00:00+00:00"})
    use = ReportGuidanceUseCase(
        s, FakeFs(dirs={ROOT: []}), git, FakeGitHub(), _cfg(),
        FakeWorkflowSource(), FakeWorkflowBundle())
    counter = QueryCounter(s._conn)
    report = use.execute(0.0)
    assert report.spawns == delivery_count
    assert report.projects
    return counter.count


class TestGuidanceReportQueryCount(unittest.TestCase):
    def test_a_guidance_report_issues_the_same_number_of_queries_at_10_and_200_deliveries(self):
        self.assertEqual(_guidance_report_query_count(10), _guidance_report_query_count(200))
