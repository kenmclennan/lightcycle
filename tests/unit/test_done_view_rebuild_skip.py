import unittest
from unittest.mock import patch

from textual.widgets import DataTable

from lightcycle.adapters.tui.app import DoneTable, DoneView
from lightcycle.adapters.tui.done_list import DoneRow
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import launch, make_test_container

LONG_TITLE = "a very long title that certainly cannot fit inside the flexible column " * 3
STACKED_WIDTH = 52
LONG_ID = "LIGHTCYCLE-3900.100.100.100"
LONG_ID2 = "LIGHTCYCLE-3900.100.100.101"


def _done_row(id, title="title", cost="", time=""):
    return DoneRow(id=id, project="", repo="", title=title, cost=cost, time=time)


class _Base(unittest.TestCase):
    size = (120, 30)

    def _launch(self):
        store = FakeStore()
        item = store.create_item("seed", "a description")
        store.complete_node(item, "done")
        session = launch(make_test_container(store=store), size=self.size)
        self.addCleanup(session.close)
        with patch.object(DoneView, "refresh_column_width"):
            session.press("]")
            session.press("]")
        return session

    def _apply(self, session, view, rows):
        session.run(lambda: view.apply_rows(rows, len(rows), None, None, None))
        session.pause()

    def _show(self, session, view):
        session.run(view.refresh_column_width)
        session.pause()


class TestDoneViewRebuildSkip(_Base):
    def test_show_with_unchanged_rows_and_width_does_not_rebuild(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        rows = [_done_row("a"), _done_row("b")]
        self._apply(session, view, rows)
        table = session.app.query_one(DoneTable)
        self.assertEqual(table.row_count, len(rows))

        with patch.object(DoneView, "_rebuild_table") as rebuild:
            self._show(session, view)

        rebuild.assert_not_called()

    def test_resize_rebuilds(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        rows = [_done_row("a"), _done_row("b")]
        self._apply(session, view, rows)

        with patch.object(DoneView, "_rebuild_table", autospec=True, side_effect=DoneView._rebuild_table) as rebuild:
            session.resize(150, 30)
            rebuild.assert_called()

        self.assertEqual(session.app.query_one(DoneTable).row_count, len(rows))

    def test_cell_update_then_show_does_not_rebuild_and_keeps_new_title(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        self._apply(session, view, [_done_row("a", title="old title")])
        self._apply(session, view, [_done_row("a", title="new title")])

        with patch.object(DoneView, "_rebuild_table") as rebuild:
            self._show(session, view)

        rebuild.assert_not_called()
        table = session.app.query_one(DoneTable)
        self.assertEqual(table.get_cell("a", "title"), "new title")


class TestDoneViewRowHeights(_Base):
    def _row_objects(self, session):
        table = session.app.query_one(DoneTable)
        return table, table.ordered_rows

    def test_non_stacked_short_title_rows_have_fixed_height_one(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        self._apply(session, view, [_done_row("a"), _done_row("b")])

        _, rows = self._row_objects(session)

        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row.height, 1)
            self.assertFalse(row.auto_height)

    def test_non_stacked_long_title_row_stays_auto(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        self._apply(session, view, [_done_row("a"), _done_row("b", title=LONG_TITLE)])

        _, rows = self._row_objects(session)

        short, long = rows
        self.assertEqual(short.height, 1)
        self.assertFalse(short.auto_height)
        self.assertTrue(long.auto_height)
        self.assertGreater(long.height, 1)


class TestDoneViewStackedRowHeights(_Base):
    size = (STACKED_WIDTH, 30)

    def test_stacked_row_heights_equal_measured_heights(self):
        session = self._launch()
        view = session.app.query_one(DoneView)
        self._apply(session, view, [_done_row(LONG_ID), _done_row(LONG_ID2, title=LONG_TITLE)])
        table = session.app.query_one(DoneTable)
        self.assertTrue(table._stacked_mode)

        fixed = [row.height for row in table.ordered_rows]
        width = table.ordered_columns[0].width
        cells = {key: table.get_row(key) for key in (LONG_ID, LONG_ID2)}

        def build():
            scratch = DataTable()
            scratch.add_column("c", width=width, key="c")
            for key, row_cells in cells.items():
                scratch.add_row(*row_cells, height=None, key=key)
            session.app.screen.mount(scratch)
            return scratch

        scratch = session.run(build)
        session.pause()
        measured = [row.height for row in scratch.ordered_rows]

        self.assertEqual(fixed, measured)
        self.assertGreater(fixed[1], 1)
