import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

import lightcycle.cli as cli_mod
import lightcycle.commands.inspect as inspect_cmds
from lightcycle.cli import cmd_status
from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import FakeLock
from tests.unit.test_cmd_status import FakeContainer

PID = 21


def _health():
    return PhaseHealth(PID, (
        PhaseFailureRecord("monitor", "boom", 0, 10, 3),
        PhaseFailureRecord("close", "bang", 0, 10, 2),
    ))


class TestCmdStatusPhaseFailures(unittest.TestCase):
    def setUp(self):
        self._orig = cli_mod._container
        self.addCleanup(lambda: cli_mod.set_container(self._orig))

    def _run(self, running=True, *argv):
        cli_mod.set_container(FakeContainer(
            store=FakeStore(), lock=FakeLock(running=running, pid=PID),
            phase_health_status=FakePhaseHealthStatus(_health())))
        out = io.StringIO()
        lanes = {"inbox": [], "active": [], "queue": []}
        with mock.patch.object(inspect_cmds, "StatusUseCase") as use_case, \
                mock.patch.object(inspect_cmds, "_flow", lambda: None), \
                redirect_stdout(out):
            use_case.return_value.execute.return_value = mock.Mock(lanes=lanes)
            cmd_status(list(argv))
        return out.getvalue()

    def test_status_prints_a_line_per_failing_phase(self):
        out = self._run()
        lines = [l for l in out.splitlines() if l.startswith("pool phase failing:")]
        self.assertEqual(lines, ["pool phase failing: monitor has failed for 10s (3 ticks): boom"])
        self.assertLess(out.index("pool phase failing"), out.index("== inbox"))
        self.assertNotIn("pool phase failing", self._run(False))
        self.assertNotIn("pool phase failing", self._run(True, "--json"))

    def test_status_prints_a_failing_read(self):
        record = PhaseFailureRecord("list_prs acme/widget", "exit 1: boom", 0, 120, 3, "polls")
        cli_mod.set_container(FakeContainer(
            store=FakeStore(), lock=FakeLock(running=True, pid=PID),
            phase_health_status=FakePhaseHealthStatus(PhaseHealth(PID, (), (record,)))))
        out = io.StringIO()
        lanes = {"inbox": [], "active": [], "queue": []}
        with mock.patch.object(inspect_cmds, "StatusUseCase") as use_case, \
                mock.patch.object(inspect_cmds, "_flow", lambda: None), \
                redirect_stdout(out):
            use_case.return_value.execute.return_value = mock.Mock(lanes=lanes)
            cmd_status([])
        self.assertIn(
            "pool phase failing: list_prs acme/widget has failed for 2m (3 polls): exit 1: boom",
            out.getvalue().splitlines())
