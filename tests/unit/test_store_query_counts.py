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


if __name__ == "__main__":
    unittest.main()
