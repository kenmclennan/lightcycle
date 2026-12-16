import unittest

from rich.color import Color

from lightcycle.adapters.tui.app import PriorityTable
from lightcycle.adapters.tui.design_system import COLOURS
from lightcycle.adapters.tui.priority_list import RunLine, build_priority_rows
from lightcycle.domain.flow import Flow
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.work.gate_hold import GATE_HOLD
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.ticking_clock import TickingClock
from tests.support.tui_harness import launch, make_test_container

_WIDE = (160, 24)
_STACKED = (60, 24)

_METAS = {
    "coder": {"model": "sonnet", "step": "build"},
    "ready-merge": {"step": "ready-merge", "routes": {"changes": "build"}},
}


def _fs():
    return FakeFs(metas=_METAS)


class _Item:
    def __init__(self):
        self.store = FakeStore(now=TickingClock())
        self.item = self.store.create_item("an item", "a description")
        self.pid = self.store.open_pass(self.item)

    def step(self, stage, role="agent"):
        sid = self.store.create_step(stage=stage, role=role, item=self.item)
        self.store.set_step_pass(sid, self.pid)
        return sid

    def done(self, stage, times):
        for _ in range(times):
            self.store.complete_node(self.step(stage), "done")

    def active(self, earlier):
        self.done("build", earlier)
        sid = self.step("build")
        self.store.claim_ready("agent", item=self.item)
        return sid


def _segments(table):
    for line in range(table.size.height):
        for segment in table.render_line(line):
            yield line, segment


def _line_text(table, line):
    return "".join(segment.text for segment in table.render_line(line))


def _painted(table, text):
    found = [(line, seg) for line, seg in _segments(table) if text in seg.text]
    return found[0] if found else None


def _colour_of(segment):
    return segment.style.color.get_truecolor()


def _token(name):
    return Color.parse(COLOURS[name]).get_truecolor()


class TestRunLinePainted(unittest.TestCase):
    def _launch(self, store, size=_WIDE):
        session = launch(make_test_container(store=store, fs=_fs()), size=size)
        self.addCleanup(session.close)
        return session, session.app.query_one(PriorityTable)

    def _assert_line_under(self, table, stage_text, line_text, stage_token):
        stage = _painted(table, stage_text)
        run = _painted(table, line_text)
        self.assertIsNotNone(stage)
        self.assertIsNotNone(run)
        self.assertGreater(run[0], stage[0])
        self.assertEqual(_colour_of(stage[1]), _token(stage_token))
        self.assertEqual(_colour_of(run[1]), _token("dim"))

    def test_active_row_on_its_first_run_has_no_line(self):
        item = _Item()
        item.active(0)

        _session, table = self._launch(item.store)

        self.assertIsNotNone(_painted(table, "build"))
        self.assertIsNone(_painted(table, " pass"))

    def test_active_row_on_its_second_run_paints_a_dim_line(self):
        item = _Item()
        item.active(1)

        _session, table = self._launch(item.store)

        self._assert_line_under(table, "build", "2nd pass", "dim")

    def test_attention_row_on_its_third_run_paints_amber_stage_text_and_a_dim_line(self):
        item = _Item()
        item.done("ready-merge", 2)
        item.step("ready-merge", role="human")

        _session, table = self._launch(item.store)

        self._assert_line_under(table, "ready-merge", "3rd pass", "amber")

    def test_held_gate_row_keeps_the_line(self):
        item = _Item()
        item.done("ready-merge", 1)
        gate = item.step("ready-merge", role="human")
        item.store.add_artifact(gate, GATE_HOLD, "wait", internal=True)

        _session, table = self._launch(item.store)

        self._assert_line_under(table, "held · wait", "2nd pass", "amber")

    def test_stuck_row_paints_an_amber_prefix_and_a_dim_line_in_both_layouts(self):
        for size in (_WIDE, _STACKED):
            with self.subTest(size=size):
                item = _Item()
                item.done("build", 1)
                item.step("build", role="human")

                _session, table = self._launch(item.store, size=size)

                self.assertEqual(table._stacked_mode, size == _STACKED)
                self._assert_line_under(table, "stuck · build", "2nd pass", "amber")

    def test_stacked_held_gate_row_paints_an_amber_prefix_and_a_dim_line(self):
        item = _Item()
        item.done("ready-merge", 1)
        gate = item.step("ready-merge", role="human")
        item.store.add_artifact(gate, GATE_HOLD, "wait", internal=True)

        _session, table = self._launch(item.store, size=_STACKED)

        self.assertTrue(table._stacked_mode)
        self._assert_line_under(table, "held · wait", "2nd pass", "amber")

    def test_stacked_row_paints_the_line(self):
        item = _Item()
        item.active(1)

        _session, table = self._launch(item.store, size=_STACKED)

        self.assertTrue(table._stacked_mode)
        self._assert_line_under(table, "build", "2nd pass", "dim")

    def test_step_column_fits_the_line(self):
        item = _Item()
        item.active(1)

        _session, table = self._launch(item.store)

        self.assertFalse(table._stacked_mode)
        self.assertEqual(_painted(table, "2nd pass")[1].text.strip(), "2nd pass")

    def test_a_row_gaining_the_line_on_refresh_is_rebuilt(self):
        for size in (_WIDE, _STACKED):
            with self.subTest(size=size):
                item = _Item()
                first = item.active(0)
                below = item.store.create_item("the next item", "a description")
                item.store.create_step(stage="build", role="agent", item=below)
                session, table = self._launch(item.store, size=size)
                self.assertIsNotNone(_painted(table, "build"))
                self.assertIsNone(_painted(table, "2nd pass"))
                item.store.complete_node(first, "done")
                item.active(0)

                session.poll_tick()

                self.assertIsNotNone(_painted(table, "2nd pass"))
                self.assertIsNotNone(_painted(table, "an item"))
                next_row = _painted(table, below)[0]
                self.assertGreater(next_row, _painted(table, "2nd pass")[0])
                self.assertEqual(_line_text(table, next_row - 1).strip(), "")


class _FixedFlowService:
    def __init__(self, flow):
        self._flow = flow

    def flow_for(self, node):
        return self._flow


class TestRowUsesDeclaredRunCount(unittest.TestCase):
    def test_row_uses_the_declared_run_count(self):
        flow = Flow.from_graph(
            parse_graph(
                "entry: planner\nedges:\n  planner  scoped  coder\n  coder  done  planner\n"
                "run-count:\n  coder  planner scoped\n"),
            {"planner": {"model": "sonnet"}, "coder": {"model": "sonnet"}},
        )
        item = _Item()
        for _ in range(2):
            item.store.complete_node(item.step("planner"), "scoped")
        for _ in range(2):
            item.done("coder", 1)
        current = item.step("coder")
        item.store.claim_ready("agent", item=item.item)
        lanes = {"inbox": [], "queue": [], "active": [item.store.get_node(current)]}

        _, active, _ = build_priority_rows(item.store, lanes, _FixedFlowService(flow), True)

        self.assertEqual(active[0].run_line, "2nd pass")


class TestRunLineWording(unittest.TestCase):
    def test_ordinal_wording(self):
        expected = {
            0: "", 1: "", 2: "2nd pass", 3: "3rd pass", 4: "4th pass", 11: "11th pass",
            12: "12th pass", 13: "13th pass", 21: "21st pass", 22: "22nd pass",
            23: "23rd pass", 101: "101st pass", 111: "111th pass", 112: "112th pass",
        }

        self.assertEqual({n: RunLine.of(n) for n in expected}, expected)


if __name__ == "__main__":
    unittest.main()
