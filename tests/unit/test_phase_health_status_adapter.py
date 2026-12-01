import contextlib
import io
import os
import tempfile
import unittest

from lightcycle.adapters.phase_health_status import PhaseHealthStatusAdapter
from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth


class FakeConfig:
    def __init__(self, root):
        self._root = root

    def data_root(self):
        return self._root


class TestPhaseHealthStatusAdapter(unittest.TestCase):
    def test_the_file_round_trips_and_a_write_error_is_not_raised(self):
        root = os.path.join(tempfile.mkdtemp(), "data")
        status = PhaseHealthStatusAdapter(FakeConfig(root))
        self.assertIsNone(status.load())
        health = PhaseHealth(3, (PhaseFailureRecord("monitor", "boom", 1.0, 9.0, 3),))
        status.save(health)
        self.assertEqual(status.load(), health)

        with open(os.path.join(root, "phase-health.json"), "w") as f:
            f.write("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(status.load())

        blocker = os.path.join(tempfile.mkdtemp(), "file")
        with open(blocker, "w") as f:
            f.write("x")
        blocked = PhaseHealthStatusAdapter(FakeConfig(blocker))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            blocked.save(health)
        self.assertIn("warning", err.getvalue())
