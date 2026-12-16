import datetime
import unittest

from lightcycle.domain.flow import Flow
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.work import State
from lightcycle.domain.work.run_count import RunCount
from tests.support.fake_store import FakeStore
from tests.support.ticking_clock import TickingClock

_WORKFLOW = """entry: planner

phase:
  planner              code
  coder                code
  checkpoint-reviewer  code

edges:
  planner              scoped    coder
  coder                done      checkpoint-reviewer
  checkpoint-reviewer  rejected  coder
  checkpoint-reviewer  accepted  planner
"""

_METAS = {
    "planner": {"model": "sonnet"},
    "coder": {"model": "sonnet"},
    "checkpoint-reviewer": {"model": "sonnet"},
}

_DECLARED = _WORKFLOW + "\nrun-count:\n  coder  planner scoped\n"


def _flow(text=_WORKFLOW):
    return Flow.from_graph(parse_graph(text), _METAS)


class _Item:
    def __init__(self):
        self.store = FakeStore(now=TickingClock())
        self.item = self.store.create_item("an item", "a description")
        self.pid = self.store.open_pass(self.item)
        self.store.open_run(self.item, self.pid, "code")

    def step(self, stage, outcome=None, pid=None):
        sid = self.store.create_step(stage=stage, role="agent", item=self.item)
        self.store.set_step_pass(sid, pid or self.pid)
        if outcome:
            self.store.complete_node(sid, outcome)
        return sid

    def close_run(self):
        self.store.close_run(self.store.current_run(self.item, "code").id)

    def count(self, sid, flow):
        return RunCount(
            self.store.get_node(sid), flow, self.store.children(self.item),
            self.store.runs_of(self.item),
        ).number()


def _large_change(item):
    item.step("planner", "scoped")
    item.step("coder", "done")
    item.step("checkpoint-reviewer", "rejected")
    item.step("coder", "done")
    item.step("checkpoint-reviewer", "accepted")
    item.step("planner", "scoped")
    return item.step("coder")


class TestRunCount(unittest.TestCase):
    def test_default_counts_steps_of_the_stage_in_the_current_run(self):
        item = _Item()

        current = _large_change(item)

        self.assertEqual(item.count(current, _flow()), 3)

    def test_a_new_round_restarts_the_count(self):
        item = _Item()
        item.step("coder", "done")
        item.step("coder", "done")
        item.close_run()
        item.store.open_run(item.item, item.pid, "code")
        item.step("planner", "scoped")

        current = item.step("coder")

        self.assertEqual(item.count(current, _flow()), 1)

    def test_only_the_open_rounds_steps_of_the_stage_are_counted(self):
        item = _Item()
        item.step("coder", "done")
        item.close_run()
        item.store.open_run(item.item, item.pid, "code")
        item.step("coder", "done")
        item.step("planner", "scoped")

        current = item.step("coder")

        self.assertEqual(item.count(current, _flow()), 2)

    def test_a_step_created_as_the_previous_run_closed_is_in_the_new_run(self):
        item = _Item()
        item.step("coder", "done")
        item.close_run()
        current = item.step("coder")
        closed = item.store.runs_of(item.item)[0].closed_at
        item.store._get(current)["created_at"] = (
            datetime.datetime.fromisoformat(closed).astimezone(
                datetime.timezone(datetime.timedelta(hours=2))).isoformat())

        self.assertEqual(item.count(current, _flow()), 1)

    def test_a_new_pass_restarts_the_count(self):
        item = _Item()
        item.step("coder", "done")
        second = item.store.open_pass(item.item)

        current = item.step("coder", pid=second)

        self.assertEqual(item.count(current, _flow()), 1)

    def test_declared_line_counts_the_named_closes(self):
        item = _Item()

        current = _large_change(item)

        self.assertEqual(item.count(current, _flow(_DECLARED)), 2)

    def test_declared_count_of_zero_or_one_shows_nothing(self):
        item = _Item()
        first = item.step("coder")
        none_yet = item.count(first, _flow(_DECLARED))
        item.store.complete_node(first, "done")
        item.step("planner", "scoped")

        once = item.count(item.step("coder"), _flow(_DECLARED))

        self.assertEqual((none_yet, once), (0, 1))

    def test_a_counted_stage_in_another_phase_counts_nothing(self):
        item = _Item()
        item.step("planner", "scoped")
        text = _DECLARED.replace("planner              code", "planner              spec")

        self.assertEqual(item.count(item.step("coder"), _flow(text)), 0)

    def test_a_step_with_no_pass_or_an_undeclared_stage_counts_nothing(self):
        item = _Item()
        passless = item.store.create_step(stage="coder", role="agent", item=item.item)
        unknown = item.step("triage")

        self.assertEqual(item.count(passless, _flow()), 0)
        self.assertEqual(item.count(unknown, _flow()), 0)

    def test_a_step_still_open_is_not_a_close(self):
        item = _Item()
        item.step("planner")

        current = item.step("coder")

        self.assertEqual(item.count(current, _flow(_DECLARED)), 0)
        self.assertNotEqual(item.store.get_node(current).state, State.DONE)


if __name__ == "__main__":
    unittest.main()
