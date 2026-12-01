import unittest

from lightcycle.domain.pool import (
    PhaseFailureRecord, PhaseHealth, phase_failure_readings, phase_failure_text,
    phase_health_from_state, phase_health_recorded,
)
from lightcycle.ports.phase_guard import PhaseFailure

PID = 7


def _fail(error="RuntimeError: x", repeats=1, phase="monitor"):
    return PhaseFailure(phase, error, repeats)


def _feed(steps, pid=PID, previous=None):
    health = previous
    for now, failures in steps:
        health = phase_health_recorded(health, pid, now, failures)
    return health


class TestPhaseHealth(unittest.TestCase):
    def test_a_phase_failing_three_ticks_is_reported_and_two_is_not(self):
        steps = [
            (100, [_fail("RuntimeError: id 1")]),
            (105, [_fail("RuntimeError: id 2")]),
            (110, [_fail("RuntimeError: id 3")]),
        ]
        self.assertEqual(phase_failure_readings(_feed(steps[:1])), ())
        self.assertEqual(phase_failure_readings(_feed(steps[:2])), ())
        readings = phase_failure_readings(_feed(steps))
        self.assertEqual(len(readings), 1)
        self.assertEqual(
            (readings[0].ticks, readings[0].first_at, readings[0].last_at, readings[0].error),
            (3, 100, 110, "RuntimeError: id 3"))
        by_repeats = _feed([(100, [_fail(repeats=1)]), (105, [_fail(repeats=2)]),
                            (110, [_fail(repeats=3)])])
        self.assertEqual(phase_failure_readings(by_repeats)[0].ticks, 3)

    def test_a_recovered_phase_is_dropped_and_a_changed_error_keeps_the_clock(self):
        three = _feed([(100, [_fail()]), (105, [_fail()]), (110, [_fail()])])
        recovered = phase_health_recorded(three, PID, 115, [])
        self.assertEqual(recovered.failures, ())
        again = phase_health_recorded(recovered, PID, 120, [_fail()])
        self.assertEqual((again.failures[0].ticks, again.failures[0].first_at), (1, 120))
        changed = phase_health_recorded(three, PID, 115, [_fail("ValueError: y")])
        self.assertEqual(
            (changed.failures[0].ticks, changed.failures[0].first_at, changed.failures[0].error),
            (4, 100, "ValueError: y"))
        restarted = phase_health_recorded(three, PID + 1, 115, [_fail(repeats=5)])
        self.assertEqual((restarted.failures[0].ticks, restarted.failures[0].first_at), (1, 115))
        gap = _feed([(100, [_fail()]), (105, []), (110, [_fail()])])
        self.assertEqual(gap.failures[0].ticks, 1)

    def test_readings_put_the_longest_failing_phase_first(self):
        health = PhaseHealth(PID, (
            PhaseFailureRecord("b", "e", 0, 10, 3),
            PhaseFailureRecord("a", "e", 0, 30, 4),
            PhaseFailureRecord("c", "e", 0, 10, 3),
        ))
        self.assertEqual([r.phase for r in phase_failure_readings(health)], ["a", "b", "c"])
        self.assertEqual(phase_failure_readings(None), ())

    def test_phase_failure_text_is_one_short_line(self):
        short = PhaseFailureRecord("monitor", "RuntimeError: x", 0, 20, 5)
        self.assertEqual(
            phase_failure_text(short), "monitor has failed for 20s (5 ticks): RuntimeError: x")
        long = PhaseFailureRecord("monitor", "line one\n" + "y" * 300, 0, 20, 5)
        text = phase_failure_text(long)
        self.assertNotIn("\n", text)
        error = text.split("): ", 1)[1]
        self.assertTrue(error.endswith("..."))
        self.assertEqual(len(error), 203)

    def test_malformed_state_reads_as_none(self):
        good = {"pid": 1, "failures": [
            {"phase": "m", "error": "e", "first_at": 1, "last_at": 2, "ticks": 3}]}
        self.assertIsNone(phase_health_from_state([]))
        self.assertIsNone(phase_health_from_state({"failures": []}))
        self.assertIsNone(phase_health_from_state({"pid": 1, "failures": "x"}))
        bad = {"pid": 1, "failures": [dict(good["failures"][0], first_at="x")]}
        self.assertIsNone(phase_health_from_state(bad))
        health = phase_health_from_state(good)
        self.assertEqual(phase_health_from_state(health.as_dict()), health)
