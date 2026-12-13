from tests.support.store_seed import seed_attribution, seed_usage
import unittest
from dataclasses import replace
from unittest.mock import patch

from lightcycle.adapters.tui.hub import OutputsTable, CostPane, DetailTable, HierarchyPagingTable, NodeHubScreen
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import launch, make_test_container


def _push_hub(session, node_id, initial_tab):
    session.run(
        lambda: session.app.push_screen(
            NodeHubScreen(session.app.container, node_id, session.app._now, initial_tab=initial_tab)
        )
    )
    session.pause()
    return session.app.screen


class TestHierarchyShapeGuard(unittest.TestCase):
    _ITEM = "LC-1"
    _STEP = "LC-1.1"
    _STACKED_WIDTH = 44
    _FLOOR_WIDTH = 43

    def _store(self):
        store = FakeStore()
        item = store.create_item("Item", "a description", id=self._ITEM)
        store.create_step(stage="build", role="agent", item=item, id=self._STEP)
        store.set_report(self._STEP, "built the thing")
        return store

    def _launch(self, width):
        session = launch(make_test_container(store=self._store()), size=(width, 24))
        self.addCleanup(session.close)
        return session

    def test_hidden_poll_updates_cells_and_a_stacked_mismatch_rebuilds(self):
        session = self._launch(self._STACKED_WIDTH)
        screen = _push_hub(session, self._STEP, "workflow")
        table = screen.query_one(HierarchyPagingTable)
        self.assertTrue(screen._hierarchy_render_state.stacked)

        session.run(screen.action_next_tab)
        session.pause()
        self.assertEqual(table.size.width, 0)

        with patch.object(NodeHubScreen, "_update_hierarchy_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_called_once()

        session.run(screen.action_prev_tab)
        session.pause()
        session.run(screen.poll_refresh)
        session.pause()
        self.assertGreater(table.row_count, 0)
        self.assertTrue(screen._hierarchy_render_state.stacked)

        screen._hierarchy_render_state = replace(screen._hierarchy_render_state, stacked=False)
        with patch.object(NodeHubScreen, "_update_hierarchy_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_not_called()
        self.assertTrue(screen._hierarchy_render_state.stacked)

    def test_floor_survives_a_second_poll_and_resizing_wide_renders_the_table(self):
        session = self._launch(self._FLOOR_WIDTH)
        screen = _push_hub(session, self._STEP, "workflow")
        table = screen.query_one(HierarchyPagingTable)
        self.assertTrue(screen._hierarchy_floor)
        self.assertTrue(screen._hierarchy_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.run(screen.poll_refresh)
        session.pause()

        self.assertTrue(screen._hierarchy_floor)
        self.assertTrue(screen._hierarchy_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.resize(200, 24)

        self.assertFalse(screen._hierarchy_floor)
        self.assertTrue(table.display)
        self.assertGreater(table.row_count, 0)


class TestOutputsShapeGuard(unittest.TestCase):
    _ITEM = "LC-1"
    _STACKED_WIDTH = 38
    _FLOOR_WIDTH = 37

    def _store(self):
        store = FakeStore()
        item = store.create_item("Item", "a description", id=self._ITEM)
        store.add_artifact(item, "spec", "x")
        return store

    def _launch(self, width):
        session = launch(make_test_container(store=self._store()), size=(width, 24))
        self.addCleanup(session.close)
        return session

    def test_hidden_poll_updates_cells_and_a_stacked_mismatch_rebuilds(self):
        session = self._launch(self._STACKED_WIDTH)
        screen = _push_hub(session, self._ITEM, "outputs")
        table = screen.query_one(OutputsTable)
        self.assertTrue(screen._outputs_render_state.stacked)

        session.run(screen.action_next_tab)
        session.pause()
        self.assertEqual(table.size.width, 0)

        with patch.object(NodeHubScreen, "_update_output_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_called_once()

        session.run(screen.action_prev_tab)
        session.pause()
        session.run(screen.poll_refresh)
        session.pause()
        self.assertGreater(table.row_count, 0)
        self.assertTrue(screen._outputs_render_state.stacked)

        screen._outputs_render_state = replace(screen._outputs_render_state, stacked=False)
        with patch.object(NodeHubScreen, "_update_output_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_not_called()
        self.assertTrue(screen._outputs_render_state.stacked)

    def test_floor_survives_a_second_poll_and_resizing_wide_renders_the_table(self):
        session = self._launch(self._FLOOR_WIDTH)
        screen = _push_hub(session, self._ITEM, "outputs")
        table = screen.query_one(OutputsTable)
        self.assertTrue(screen._outputs_floor)
        self.assertTrue(screen._outputs_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.run(screen.poll_refresh)
        session.pause()

        self.assertTrue(screen._outputs_floor)
        self.assertTrue(screen._outputs_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.resize(200, 24)

        self.assertFalse(screen._outputs_floor)
        self.assertTrue(table.display)
        self.assertGreater(table.row_count, 0)


class TestDetailShapeGuard(unittest.TestCase):
    _ITEM = "LC-1"
    _STEP = "LC-1.1"
    _STACKED_WIDTH = 34
    _FLOOR_WIDTH = 33

    def _store(self):
        store = FakeStore()
        item = store.create_item("Item", "a description", id=self._ITEM)
        store.create_step(stage="build", role="agent", item=item, id=self._STEP)
        store.set_report(self._STEP, "built the thing")
        return store

    def _launch(self, width):
        session = launch(make_test_container(store=self._store()), size=(width, 24))
        self.addCleanup(session.close)
        return session

    def test_hidden_poll_updates_cells_and_a_stacked_mismatch_rebuilds(self):
        session = self._launch(self._STACKED_WIDTH)
        screen = _push_hub(session, self._STEP, "detail")
        table = screen.query_one(DetailTable)
        self.assertTrue(screen._detail_render_state.stacked)

        session.run(screen.action_next_tab)
        session.pause()
        self.assertEqual(table.size.width, 0)

        with patch.object(NodeHubScreen, "_update_detail_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_called_once()

        session.run(screen.action_prev_tab)
        session.pause()
        session.run(screen.poll_refresh)
        session.pause()
        self.assertGreater(table.row_count, 0)
        self.assertTrue(screen._detail_render_state.stacked)

        screen._detail_render_state = replace(screen._detail_render_state, stacked=False)
        with patch.object(NodeHubScreen, "_update_detail_cells") as update:
            session.run(screen.poll_refresh)
            session.pause()
            update.assert_not_called()
        self.assertTrue(screen._detail_render_state.stacked)

    def test_floor_survives_a_second_poll_and_resizing_wide_renders_the_table(self):
        session = self._launch(self._FLOOR_WIDTH)
        screen = _push_hub(session, self._STEP, "detail")
        table = screen.query_one(DetailTable)
        self.assertTrue(screen._detail_floor)
        self.assertTrue(screen._detail_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.run(screen.poll_refresh)
        session.pause()

        self.assertTrue(screen._detail_floor)
        self.assertTrue(screen._detail_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        session.resize(200, 24)

        self.assertFalse(screen._detail_floor)
        self.assertTrue(table.display)
        self.assertGreater(table.row_count, 0)


class TestCostShapeGuard(unittest.TestCase):
    _ITEM = "LC-1"
    _STEP = "LC-1.1"
    _FLOOR_WIDTH = 15

    def _store(self):
        store = FakeStore()
        item = store.create_item("Item", "a description", id=self._ITEM)
        step = store.create_step(stage="write-code", role="agent", item=item, id=self._STEP)
        seed_usage(store, step, 100, 50, 0, 0, 1.0, "list", None)
        seed_attribution(store, step, 5, {})
        return store

    def _launch(self, width):
        session = launch(make_test_container(store=self._store()), size=(width, 24))
        self.addCleanup(session.close)
        return session

    def test_resize_wide_clears_the_floor_and_renders_the_pane(self):
        session = self._launch(self._FLOOR_WIDTH)
        screen = _push_hub(session, self._ITEM, "cost")
        pane = screen.query_one(CostPane)
        self.assertTrue(screen._cost_floor)

        session.resize(200, 24)

        self.assertFalse(screen._cost_floor)
        self.assertTrue(pane.display)
        self.assertTrue(screen._last_cost_rows)


if __name__ == "__main__":
    unittest.main()
