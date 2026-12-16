import unittest

from lightcycle.adapters.tui.app import PriorityTable
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.ticking_clock import TickingClock
from tests.support.tui_harness import launch, make_test_container

_WIDE = (160, 30)
_STACKED = (60, 30)
_SHORT = "an item"
_LONG = " ".join("word%02d" % n for n in range(40))


def _painted_text(table):
    return "\n".join(
        "".join(segment.text for segment in table.render_line(line))
        for line in range(table.size.height)
    )


class TestTitleRewrapOnRefresh(unittest.TestCase):
    def _launch(self, size, title=_SHORT):
        store = FakeStore(now=TickingClock())
        item = store.create_item(title, "a description")
        store.create_step(stage="build", role="agent", item=item)
        below = store.create_item("the next item", "a description")
        store.create_step(stage="build", role="agent", item=below)
        session = launch(make_test_container(store=store, fs=FakeFs(metas={})), size=size)
        self.addCleanup(session.close)
        return session, session.app.query_one(PriorityTable), store, item

    def _assert_all_painted(self, table):
        painted = _painted_text(table)
        for word in _LONG.split():
            self.assertIn(word, painted)
        self.assertIn("the next item", painted)

    def test_a_longer_title_on_refresh_is_painted_in_full(self):
        for size in (_WIDE, _STACKED):
            with self.subTest(size=size):
                session, table, store, item = self._launch(size)
                session.press("down")
                selected = table.cursor_row
                store.edit_node(item, title=_LONG)

                session.poll_tick()

                self._assert_all_painted(table)
                self.assertEqual(table.cursor_row, selected)

    def test_a_title_rewrapped_by_a_narrower_terminal_is_painted_in_full(self):
        for start, end in ((_WIDE, (100, 30)), (_STACKED, (50, 30))):
            with self.subTest(start=start, end=end):
                session, table, _store, _item = self._launch(start, title=_LONG)

                session.resize(*end)

                self._assert_all_painted(table)


if __name__ == "__main__":
    unittest.main()
