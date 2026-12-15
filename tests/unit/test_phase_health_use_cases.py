import unittest

from lightcycle.application.pool import PhaseHealthReadingUseCase
from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth
from tests.support.fake_phase_health_status import FakePhaseHealthStatus

PID = 11


def _health(pid=PID):
    return PhaseHealth(pid, (
        PhaseFailureRecord("monitor", "boom", 0, 10, 3),
        PhaseFailureRecord("close", "bang", 0, 10, 2),
    ))


class TestPhaseHealthReading(unittest.TestCase):
    def test_reading_requires_a_running_pool_with_the_holder_pid(self):
        def reading(health, running=True, holder=PID):
            return PhaseHealthReadingUseCase(FakePhaseHealthStatus(health)).reading(
                running, holder, 0)

        self.assertEqual(reading(_health(), running=False), ())
        self.assertEqual(reading(_health(pid=PID + 1)), ())
        self.assertEqual(reading(None), ())
        self.assertEqual([r.phase for r in reading(_health())], ["monitor"])


class TestRecordPhaseHealth(unittest.TestCase):
    def test_recording_stores_the_reads_a_tick_carries(self):
        from lightcycle.application.pool.phase_health import RecordPhaseHealthUseCase

        status = FakePhaseHealthStatus(None)
        reads = (PhaseFailureRecord("list_prs a/b", "boom", 0, 10, 4, "polls"),)

        RecordPhaseHealthUseCase(status).recorded(PID, 10.0, [], reads)

        self.assertEqual(status.load().reads, reads)
