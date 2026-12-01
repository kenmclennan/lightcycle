import unittest

from lightcycle.application.pool import TickInput
from lightcycle.cli import _tick_event_lines
from tests.unit.test_tick_phase_isolation import _Raises, _tick


class TestPhaseFailureLines(unittest.TestCase):
    def test_a_phase_failure_gets_a_tick_line(self):
        tick = _tick(monitor=_Raises())

        first = _tick_event_lines(tick.execute(TickInput(now=1000.0)), "12:00:00")
        second = _tick_event_lines(tick.execute(TickInput(now=1005.0)), "12:00:05")

        self.assertEqual(
            [l for l in first if "phase" in l],
            ["12:00:00  phase    monitor failed: RuntimeError: bad record"])
        self.assertEqual(
            [l for l in second if "phase" in l],
            ["12:00:05  phase    monitor failed: RuntimeError: bad record (2 ticks)"])

    def test_a_healthy_tick_has_no_phase_line(self):
        lines = _tick_event_lines(_tick().execute(TickInput(now=1000.0)), "12:00:00")

        self.assertEqual([l for l in lines if "phase" in l], [])
