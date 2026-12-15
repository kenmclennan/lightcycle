from tests.support.store_seed import seed_attribution, seed_usage
import datetime
import unittest

from lightcycle.adapters.tui.done_list import build_done_rows
from lightcycle.adapters.tui.hub import COST_NOT_RECORDED
from lightcycle.application.work.done import DoneInput, DoneUseCase
from tests.support.fake_store import FakeStore

_NOW = datetime.datetime(2026, 1, 5).astimezone()


def _done_rows(store, cache=None):
    resp = DoneUseCase(store).execute(DoneInput())
    return build_done_rows(store, resp.rows, _NOW, cache if cache is not None else {})


class TestBuildDoneRowsCost(unittest.TestCase):
    def test_a_completed_step_with_recorded_usage_produces_cost_and_time_text(self):
        store = FakeStore()
        item = store.create_item("story", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        store.claim_ready("agent")
        store.accrue_active_seconds([step], 540)
        seed_usage(store, step, 100, 10, 0, 0, 3.75, "list", None)
        store.complete_node(step, "done")
        store.complete_node(item, "merged")

        rows = _done_rows(store)

        self.assertEqual(rows[0].cost, "$3.75")
        self.assertEqual(rows[0].time, "0s (9m active)")

    def test_an_item_with_no_steps_has_blank_cost_and_time(self):
        store = FakeStore()
        item = store.create_item("story", "a description")
        store.complete_node(item, "merged")

        rows = _done_rows(store)

        self.assertEqual(rows[0].cost, "")
        self.assertEqual(rows[0].time, "")

    def test_a_step_that_ran_with_no_recorded_cost_shows_the_not_recorded_placeholder(self):
        store = FakeStore()
        item = store.create_item("story", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        store.claim_ready("agent")
        seed_attribution(store, step, 50, {})
        store.complete_node(step, "done")
        store.complete_node(item, "merged")

        rows = _done_rows(store)

        self.assertEqual(rows[0].cost, COST_NOT_RECORDED)


class TestRowTextsEqualFullRead(unittest.TestCase):
    def _assert_equal_to_full_read(self, store):
        from lightcycle.adapters.tui.hub import _item_cost_text, _item_wall_active
        from lightcycle.render import format_wall_and_active

        rows = _done_rows(store)
        self.assertTrue(rows)
        for row in rows:
            item = next(r.step for r in DoneUseCase(store).execute(DoneInput()).rows if r.step.id == row.id)
            children = store.children(row.id)
            self.assertEqual(row.cost, _item_cost_text(children))
            wall = _item_wall_active(store.history, item, children, _NOW)
            self.assertEqual(row.time, format_wall_and_active(*wall) if wall is not None else "")
        return rows

    def test_row_texts_equal_the_full_read_path(self):
        store = FakeStore()
        priced_item = store.create_item("priced", "d")
        priced = store.create_step(stage="build", role="agent", item=priced_item)
        unpriced = store.create_step(stage="review", role="agent", item=priced_item)
        human = store.create_step(stage="human", role="human", item=priced_item)
        store.claim_ready("agent")
        store.claim_ready("agent")
        store.accrue_active_seconds([priced], 540)
        seed_usage(store, priced, 100, 10, 0, 0, 3.75, "list", None)
        seed_usage(store, unpriced, 10, 1, 0, 0, 0.0, "unpriced", None)
        for sid in (priced, unpriced, human):
            store.complete_node(sid, "done")
        store.complete_node(priced_item, "merged")

        unrecorded_item = store.create_item("unrecorded", "d")
        unrecorded = store.create_step(stage="build", role="agent", item=unrecorded_item)
        store.claim_ready("agent")
        seed_attribution(store, unrecorded, 50, {})
        store.complete_node(unrecorded, "done")
        store.complete_node(unrecorded_item, "merged")

        human_item = store.create_item("human only", "d")
        human_only = store.create_step(stage="human", role="human", item=human_item)
        store.complete_node(human_only, "done")
        store.complete_node(human_item, "merged")

        empty_item = store.create_item("empty", "d")
        store.complete_node(empty_item, "merged")

        rows = self._assert_equal_to_full_read(store)
        self.assertEqual({r.id: r for r in rows}[priced_item].cost, "$3.75 (1 unpriced)")

    def test_sqlite_row_texts_equal_the_full_read_path(self):
        from tests.support.sqlite_store_factory import make_sqlite_store

        store = make_sqlite_store()
        item = store.create_item("priced", "d", shortcode="LC")
        step = store.create_step(stage="build", role="agent", item=item)
        store.claim_ready("agent")
        store.accrue_active_seconds([step], 540)
        seed_usage(store, step, 100, 10, 0, 0, 3.75, "list", None)
        store.complete_node(step, "done")
        store.complete_node(item, "merged")

        rows = self._assert_equal_to_full_read(store)
        self.assertEqual(rows[0].cost, "$3.75")


class TestBuildDoneRowsCache(unittest.TestCase):
    def _closed_store(self):
        store = FakeStore()
        item = store.create_item("story", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        store.claim_ready("agent")
        store.accrue_active_seconds([step], 300)
        seed_usage(store, step, 100, 10, 0, 0, 2.50, "list", None)
        store.complete_node(step, "done")
        store.complete_node(item, "merged")
        return store, item

    def _spy_store_calls(self, store):
        calls = {"children": 0, "history": 0}
        original_children = store.children
        original_history = store.history

        def counted_children(item_id):
            calls["children"] += 1
            return original_children(item_id)

        def counted_history(tid):
            calls["history"] += 1
            return original_history(tid)

        store.children = counted_children
        store.history = counted_history
        return calls

    def test_a_second_call_with_the_same_cache_and_unchanged_items_hits_the_cache(self):
        store, _item = self._closed_store()
        cache = {}
        _done_rows(store, cache=cache)
        calls = self._spy_store_calls(store)

        _done_rows(store, cache=cache)

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)

    def test_a_changed_closed_at_is_treated_as_a_fresh_computation(self):
        store, item = self._closed_store()
        cache = {}
        _done_rows(store, cache=cache)
        calls = self._spy_store_calls(store)

        store._records[item]["closed_at"] = "2026-02-01T00:00:00+00:00"
        rows = _done_rows(store, cache=cache)

        self.assertEqual(calls["children"], 1)
        self.assertEqual(rows[0].cost, "$2.50")


class TestBuildDoneRowsBulkReads(unittest.TestCase):
    def _store_with_closed_items(self, count):
        store = FakeStore()
        for n in range(count):
            item = store.create_item("story %d" % n, "d")
            step = store.create_step(stage="build", role="agent", item=item)
            store.claim_ready("agent")
            store.accrue_active_seconds([step], 60)
            seed_usage(store, step, 100, 10, 0, 0, 1.25, "list", None)
            store.complete_node(step, "done")
            store.complete_node(item, "merged")
        return store

    def test_build_done_rows_reads_children_and_history_in_bulk_for_stale_rows_only(self):
        store = self._store_with_closed_items(5)
        expected = _done_rows(store)
        self.assertTrue(expected[0].time)
        cache = {}
        resp = DoneUseCase(store).execute(DoneInput())
        original_many = store.step_usages_of_many
        original_history_many = store.history_of_many
        calls = {"many": [], "history_many": 0}

        def many(ids):
            calls["many"].append(list(ids))
            return original_many(ids)

        def history_many(ids):
            calls["history_many"] += 1
            return original_history_many(ids)

        store.step_usages_of_many = many
        store.children_of_many = lambda ids: self.fail("children_of_many must not be called")
        store.history_of_many = history_many

        cold = build_done_rows(store, resp.rows, _NOW, cache)
        self.assertEqual(cold, expected)
        self.assertEqual((len(calls["many"]), calls["history_many"]), (1, 1))

        calls["many"].clear()
        calls["history_many"] = 0
        build_done_rows(store, resp.rows, _NOW, cache)
        self.assertEqual((len(calls["many"]), calls["history_many"]), (0, 0))

        kept = [r.step.id for r in resp.rows[:2]]
        for r in resp.rows[2:4]:
            del cache[r.step.id]
        changed = resp.rows[4].step
        cache[changed.id] = ("1999-01-01T00:00:00+00:00",) + cache[changed.id][1:]
        stale = [r.step.id for r in resp.rows[2:]]
        build_done_rows(store, resp.rows, _NOW, cache)
        self.assertEqual(len(calls["many"]), 1)
        self.assertEqual(sorted(calls["many"][0]), sorted(stale))
        self.assertTrue(set(kept).isdisjoint(calls["many"][0]))


if __name__ == "__main__":
    unittest.main()


class TestDoneLoad(unittest.TestCase):
    def _store(self):
        store = FakeStore()
        store.add_project("alpha")
        store.add_project("beta")
        first = store.create_item("first", "a description", project="alpha")
        store.complete_node(first, "merged")
        second = store.create_item("second", "a description", project="beta")
        store.complete_node(second, "merged")
        store.create_item("open", "a description", project="alpha")
        return store

    def _request(self, cache=None):
        from lightcycle.adapters.tui.done_list import DoneLoadRequest
        from lightcycle.application.work.done import CATEGORY_NO_AUTOMATION

        return DoneLoadRequest(None, None, None, CATEGORY_NO_AUTOMATION, _NOW, cache if cache is not None else {})

    def test_execute_returns_rows_counts_and_day_counts_and_reads_the_signature_first(self):
        from lightcycle.adapters.tui.done_list import DoneLoad

        store = self._store()
        order = []
        for name in ("closed_items_signature", "all_items_including_done"):
            original = getattr(store, name)

            def wrapped(*args, _original=original, _name=name, **kwargs):
                order.append(_name)
                return _original(*args, **kwargs)

            setattr(store, name, wrapped)
        request = self._request()

        result = DoneLoad(store).execute(request)

        self.assertEqual(order[0], "closed_items_signature")
        self.assertEqual(result.signature, store.closed_items_signature())
        self.assertEqual(result.request_key, request.key)
        self.assertEqual(sorted(r.title for r in result.rows), ["first", "second"])
        self.assertEqual(result.total, 2)
        self.assertEqual(result.filtered_count, 2)
        self.assertEqual(result.counts.no_automation_count, 2)
        self.assertEqual(sum(dc.count for dc in result.day_counts), 2)

    def test_two_loads_with_one_cache_build_the_stale_rows_once(self):
        from lightcycle.adapters.tui.done_list import DoneLoad

        store = self._store()
        cache = {}
        DoneLoad(store).execute(self._request(cache))
        calls = {"children": 0}
        original = store.step_usages_of_many

        def counted(ids):
            calls["children"] += 1
            return original(ids)

        store.step_usages_of_many = counted

        DoneLoad(store).execute(self._request(cache))

        self.assertEqual(calls["children"], 0)
