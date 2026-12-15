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
        original_many = store.children_of_many
        original_history_many = store.history_of_many
        calls = {"many": [], "history_many": 0}

        def many(ids):
            calls["many"].append(list(ids))
            return original_many(ids)

        def history_many(ids):
            calls["history_many"] += 1
            return original_history_many(ids)

        store.children_of_many = many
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
