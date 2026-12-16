import unittest
from unittest.mock import patch

from lightcycle.adapters.tui.app import BacklogTable, BacklogView, DoneTable, DoneView
from lightcycle.adapters.tui.backlog_list import BacklogRow
from lightcycle.adapters.tui.done_list import DoneRow
from tests.support.fake_store import FakeStore
from tests.support.painted_table import LONG_TEXT, assert_all_painted
from tests.support.tui_harness import launch, make_test_container

_WIDE = (160, 60)
_STACKED = (60, 60)
_RESIZES = ((_WIDE, (100, 60), False), (_STACKED, (54, 60), True))
_SHORT = "an item"
_BELOW = "the next item"
_IDS = ("LIGHTCYCLE-3900.100.100.100", "LIGHTCYCLE-3900.100.100.101")


class _ListViewRewrap:
    def _launch(self, size, title=_SHORT):
        store = FakeStore()
        for seed in ("seed", "other seed"):
            self._seed(store, store.create_item(seed, "a description"))
        session = launch(make_test_container(store=store), size=size)
        self.addCleanup(session.close)
        for _ in range(self.TAB_PRESSES):
            session.press("]")
        session.run(lambda: self._apply(session, title))
        session.pause()
        return session, session.app.query_one(self.TABLE)

    def test_a_longer_title_on_refresh_is_painted_in_full(self):
        for size, stacked in ((_WIDE, False), (_STACKED, True)):
            with self.subTest(size=size):
                session, table = self._launch(size)
                self.assertEqual(table._stacked_mode, stacked)
                session.press("down")
                selected = table.cursor_row

                session.run(lambda: self._apply(session, LONG_TEXT))
                session.pause()

                assert_all_painted(self, table, _BELOW)
                self.assertEqual(selected, 1)
                self.assertEqual(table.cursor_row, selected)

    def test_a_refresh_changing_one_row_measures_only_that_row(self):
        for size in (_WIDE, _STACKED):
            with self.subTest(size=size):
                session, table = self._launch(size)

                with patch.object(table, "_painted_line_count", wraps=table._painted_line_count) as measure:
                    session.run(lambda: self._apply(session, "a changed item"))
                    session.pause()

                self.assertEqual([call.args[0].value for call in measure.call_args_list], [_IDS[0]])

    def test_a_rebuild_keeps_line_counts_for_the_current_rows_only(self):
        session, table = self._launch(_WIDE)

        def rebuild():
            table.clear(columns=True)
            table.add_column("title")
            table.add_row("a rebuilt item")

        session.run(rebuild)

        self.assertEqual(list(table._line_counts), [row.key for row in table.ordered_rows])

    def test_a_removed_row_drops_its_line_count(self):
        session, table = self._launch(_WIDE)
        removed, kept = [row.key for row in table.ordered_rows]

        session.run(lambda: table.remove_row(removed.value))

        self.assertEqual(list(table._line_counts), [kept])

    def test_a_title_rewrapped_by_a_narrower_terminal_is_painted_in_full(self):
        for start, end, stacked in _RESIZES:
            with self.subTest(start=start, end=end):
                session, table = self._launch(start, title=LONG_TEXT)
                session.press("down")

                session.resize(*end)

                self.assertEqual(table._stacked_mode, stacked)
                assert_all_painted(self, table, _BELOW)
                self.assertEqual(table.cursor_row, 1)


class TestBacklogTitleRewrap(_ListViewRewrap, unittest.TestCase):
    TABLE = BacklogTable
    TAB_PRESSES = 1

    def _seed(self, store, item):
        pass

    def _apply(self, session, title):
        rows = [
            BacklogRow(id=_IDS[0], project="", repo="", title=title),
            BacklogRow(id=_IDS[1], project="", repo="", title=_BELOW),
        ]
        session.app.query_one(BacklogView).apply_rows(rows, len(rows), None, None)


class TestDoneTitleRewrap(_ListViewRewrap, unittest.TestCase):
    TABLE = DoneTable
    TAB_PRESSES = 2

    def _seed(self, store, item):
        store.complete_node(item, "done")

    def _apply(self, session, title):
        rows = [
            DoneRow(id=_IDS[0], project="", repo="", title=title, cost="", time=""),
            DoneRow(id=_IDS[1], project="", repo="", title=_BELOW, cost="", time=""),
        ]
        session.app.query_one(DoneView).apply_rows(rows, len(rows), None, None, None)


if __name__ == "__main__":
    unittest.main()
