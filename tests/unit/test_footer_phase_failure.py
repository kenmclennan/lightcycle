import datetime
import unittest

from lightcycle.adapters.tui.design_system import COLOURS, FOOTER_GLYPHS
from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth, TickTiming
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from tests.support.fake_tick_timing_status import FakeTickTimingStatus
from tests.support.tui_harness import FakeLock, launch, make_test_container
from tests.unit.test_hub_footer_pool_transition import _colour_of, _rendered_segment

NOW = datetime.datetime(2026, 1, 1, 12, 0, 0)
PID = 4242


def _health(extra=False):
    records = [PhaseFailureRecord("monitor", "boom", 0, 90, 18)]
    if extra:
        records.append(PhaseFailureRecord("close", "bang", 0, 30, 6))
    return PhaseHealth(PID, tuple(records))


def _timing(durations=(1.0,), finished_ago=5.0):
    now = NOW.timestamp()
    ticks = tuple((now - finished_ago - i, d) for i, d in enumerate(durations))
    return TickTiming(PID, now - finished_ago, ticks)


class TestFooterPhaseFailure(unittest.TestCase):
    def _segment(self, health, timing=None, running=True, press=()):
        container = make_test_container(
            lock=FakeLock(running=running, pid=PID),
            phase_health_status=FakePhaseHealthStatus(health),
            tick_timing_status=FakeTickTimingStatus(timing))
        session = launch(container, now=lambda: NOW)
        self.addCleanup(session.close)
        for key in press:
            session.press(key)
        _, text, style = _rendered_segment(session, "#status-pool")
        return text, style

    def test_a_failing_phase_shows_in_the_pool_segment(self):
        glyph = FOOTER_GLYPHS["pool-phase-failing"].glyph
        text, style = self._segment(_health())
        self.assertEqual(text, "%s pool phase failing · monitor 1m (p)" % glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())
        text, _ = self._segment(_health(extra=True))
        self.assertEqual(text, "%s pool phase failing · monitor 1m +1 (p)" % glyph)
        self.assertEqual(tuple(FOOTER_GLYPHS["pool-phase-failing"]), ("▲", "amber"))

    def test_stalled_lagging_and_transitions_win_over_a_failing_phase(self):
        text, _ = self._segment(_health(), timing=_timing(finished_ago=200))
        self.assertIn("pool stalled", text)
        text, _ = self._segment(_health(), timing=_timing([9.0, 9.0, 9.0, 1.0]))
        self.assertIn("pool lagging", text)
        text, _ = self._segment(_health(), running=False, press=("p",))
        self.assertIn("pool starting", text)
        text, _ = self._segment(_health(), running=False)
        self.assertIn("pool not running", text)
    def test_a_failing_read_shows_in_the_pool_segment(self):
        glyph = FOOTER_GLYPHS["pool-phase-failing"].glyph
        read = PhaseFailureRecord("list_prs acme/widget", "exit 1: boom", 0, 120, 3, "polls")
        text, _ = self._segment(PhaseHealth(PID, (), (read,)))
        self.assertEqual(text, "%s pool phase failing · list_prs acme/widget 2m (p)" % glyph)
        text, _ = self._segment(PhaseHealth(
            PID, (PhaseFailureRecord("monitor", "boom", 0, 30, 6),), (read,)))
        self.assertEqual(
            text, "%s pool phase failing · list_prs acme/widget 2m +1 (p)" % glyph)
