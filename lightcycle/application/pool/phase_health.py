from lightcycle.domain.pool import phase_failure_readings, phase_health_recorded


class RecordPhaseHealthUseCase:
    def __init__(self, phase_health_status):
        self._status = phase_health_status

    def recorded(self, pid, now, failures, reads=()):
        self._status.save(
            phase_health_recorded(self._status.load(), pid, now, failures, reads))


class PhaseHealthReadingUseCase:
    def __init__(self, phase_health_status):
        self._status = phase_health_status

    def reading(self, running, holder_pid, now):
        if not running:
            return ()
        health = self._status.load()
        if health is None or health.pid != holder_pid:
            return ()
        return phase_failure_readings(health)
