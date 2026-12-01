import unittest

from lightcycle.adapters.phase_guard import PhaseGuard
from lightcycle.application.pool.no_op_gates import NoOpFs
from lightcycle.ports.phase_guard import PhaseFailure


class RecordingLog(NoOpFs):
    def __init__(self):
        self.entries = []

    def append_run_log(self, text):
        self.entries.append(text)


def _raiser(exc):
    def fn():
        raise exc
    return fn


class TestPhaseGuard(unittest.TestCase):
    def setUp(self):
        self.log = RecordingLog()
        self.guard = PhaseGuard(self.log)

    def test_a_raising_phase_returns_the_fallback_and_logs_the_traceback(self):
        fallback = object()

        result = self.guard.run("monitor", _raiser(RuntimeError("boom")), fallback)

        self.assertIs(result, fallback)
        self.assertIn("monitor raised", self.log.entries[0])
        self.assertIn("RuntimeError: boom", self.log.entries[0])
        self.assertIn("Traceback", self.log.entries[0])
        self.assertEqual(
            self.guard.take_failures(), [PhaseFailure("monitor", "RuntimeError: boom", 1)])
        self.assertEqual(self.guard.take_failures(), [])

    def test_a_clean_phase_returns_its_value(self):
        self.assertEqual(self.guard.run("monitor", lambda: 7, None), 7)
        self.assertEqual(self.guard.take_failures(), [])
        self.assertEqual(self.log.entries, [])

    def test_a_repeated_failure_logs_one_line_not_a_traceback(self):
        fn = _raiser(RuntimeError("boom"))
        self.guard.run("monitor", fn, None)
        self.guard.run("monitor", fn, None)

        self.assertIn("still failing (2 ticks)", self.log.entries[1])
        self.assertNotIn("Traceback", self.log.entries[1])
        self.assertEqual(self.guard.take_failures()[-1].repeats, 2)

        self.guard.run("monitor", lambda: None, None)
        self.guard.run("monitor", fn, None)

        self.assertIn("Traceback", self.log.entries[2])
        self.assertEqual(self.guard.take_failures()[-1].repeats, 1)

    def test_a_different_error_logs_a_fresh_traceback(self):
        self.guard.run("monitor", _raiser(RuntimeError("boom")), None)
        self.guard.run("monitor", _raiser(ValueError("other")), None)

        self.assertIn("Traceback", self.log.entries[1])
        self.assertIn("ValueError: other", self.log.entries[1])
        self.assertEqual(self.guard.take_failures()[-1].repeats, 1)

    def test_a_keyboard_interrupt_is_not_caught(self):
        with self.assertRaises(KeyboardInterrupt):
            self.guard.run("monitor", _raiser(KeyboardInterrupt()), None)
