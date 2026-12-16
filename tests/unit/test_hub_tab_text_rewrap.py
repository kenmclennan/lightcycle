import unittest
from unittest.mock import patch

from lightcycle.adapters.tui.hub import DetailTable, HierarchyPagingTable, NodeHubScreen, OutputsTable
from tests.support.fake_store import FakeStore
from tests.support.painted_table import LONG_TEXT, assert_all_painted
from tests.support.tui_harness import launch, make_test_container

_ITEM = "LC-1"
_STEP = "LC-1.1"
_WIDE = (160, 80)
_NARROWER = (100, 80)


class _HubTabRewrap:
    def _launch(self, size, text):
        store = FakeStore()
        item = store.create_item("Item", "a description", id=_ITEM)
        self._seed(store, item, text)
        session = launch(make_test_container(store=store), size=size)
        self.addCleanup(session.close)
        session.run(
            lambda: session.app.push_screen(
                NodeHubScreen(session.app.container, self.NODE, session.app._now, initial_tab=self.TAB)
            )
        )
        session.pause()
        screen = session.app.screen
        return session, screen, screen.query_one(self.TABLE), store

    def _stacked(self, screen):
        return getattr(screen, "_%s_render_state" % self.STATE).stacked

    def test_longer_text_on_refresh_is_painted_in_full(self):
        for size, stacked in ((_WIDE, False), (self.STACKED_START, True)):
            with self.subTest(size=size):
                session, screen, table, store = self._launch(size, "short")
                self.assertEqual(self._stacked(screen), stacked)
                session.press("down")
                selected = table.cursor_row
                self.assertGreater(selected, 0)
                keys = [row.key.value for row in table.ordered_rows]
                self._grow(store, LONG_TEXT)

                session.run(screen.poll_refresh)
                session.pause()

                self.assertEqual([row.key.value for row in table.ordered_rows], keys)
                assert_all_painted(self, table, self.BELOW)
                self.assertEqual(table.cursor_row, selected)

    def test_a_refresh_changing_one_row_measures_only_that_row(self):
        for size in (_WIDE, self.STACKED_START):
            with self.subTest(size=size):
                session, screen, table, store = self._launch(size, "short")
                self._grow(store, "changed")

                with patch.object(table, "_painted_line_count", wraps=table._painted_line_count) as measure:
                    session.run(screen.poll_refresh)
                    session.pause()

                measured = [call.args[0] for call in measure.call_args_list]
                self.assertEqual(len(measured), self.MEASURED_ON_CHANGE)
                for row_key in measured:
                    self.assertIn("changed", "".join(str(cell) for cell in table.get_row(row_key)))

    def test_text_rewrapped_by_a_narrower_terminal_is_painted_in_full(self):
        for start, end, stacked in (
            (_WIDE, _NARROWER, False), (self.STACKED_START, self.STACKED_END, True),
        ):
            with self.subTest(start=start, end=end):
                session, screen, table, _store = self._launch(start, LONG_TEXT)
                session.press("down")
                selected = table.cursor_row
                self.assertGreater(selected, 0)

                session.resize(*end)

                self.assertEqual(self._stacked(screen), stacked)
                assert_all_painted(self, table, self.BELOW)
                self.assertEqual(table.cursor_row, selected)


class TestHierarchyRewrap(_HubTabRewrap, unittest.TestCase):
    TABLE = HierarchyPagingTable
    TAB = "workflow"
    STATE = "hierarchy"
    MEASURED_ON_CHANGE = 1
    NODE = _ITEM
    BELOW = "LC-1.2"
    STACKED_START = (48, 80)
    STACKED_END = (44, 80)

    def _seed(self, store, item, text):
        store.create_step(stage="build", role="agent", item=item, id=_STEP)
        store.create_step(stage="review", role="agent", item=item, id="LC-1.2")
        store.edit_node(item, title=text)

    def _grow(self, store, text):
        store.edit_node(_ITEM, title=text)


class TestDetailRewrap(_HubTabRewrap, unittest.TestCase):
    TABLE = DetailTable
    TAB = "detail"
    STATE = "detail"
    MEASURED_ON_CHANGE = 1
    NODE = _STEP
    BELOW = "approved"
    STACKED_START = (36, 80)
    STACKED_END = (34, 80)

    def _seed(self, store, item, text):
        store.create_step(stage="build", role="agent", item=item, id=_STEP)
        store.complete_node(_STEP, self.BELOW)
        store.set_report(_STEP, text)

    def _grow(self, store, text):
        store.set_report(_STEP, text)


class TestOutputsRewrap(_HubTabRewrap, unittest.TestCase):
    TABLE = OutputsTable
    TAB = "outputs"
    STATE = "outputs"
    MEASURED_ON_CHANGE = 0
    NODE = _ITEM
    BELOW = "below value"
    STACKED_START = (44, 80)
    STACKED_END = (40, 80)

    def _seed(self, store, item, text):
        store.add_artifact(item, "spec", text)
        store.add_artifact(item, "pr", self.BELOW)

    def _grow(self, store, text):
        store.replace_artifact(_ITEM, "spec", text)


if __name__ == "__main__":
    unittest.main()
