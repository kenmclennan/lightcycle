from dataclasses import dataclass

from lightcycle.domain.pool.tick_timing import tick_age_text

PHASE_FAILURE_REPORT_TICKS = 3
ERROR_TEXT_LIMIT = 200


@dataclass(frozen=True)
class PhaseFailureRecord:
    phase: str
    error: str
    first_at: float
    last_at: float
    ticks: int

    def as_dict(self) -> dict:
        return {
            "phase": self.phase,
            "error": self.error,
            "first_at": self.first_at,
            "last_at": self.last_at,
            "ticks": self.ticks,
        }


@dataclass(frozen=True)
class PhaseHealth:
    pid: int
    failures: tuple

    def as_dict(self) -> dict:
        return {"pid": self.pid, "failures": [r.as_dict() for r in self.failures]}


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _record_from_state(raw):
    if not isinstance(raw, dict):
        return None
    phase = raw.get("phase")
    error = raw.get("error")
    first_at = raw.get("first_at")
    last_at = raw.get("last_at")
    ticks = raw.get("ticks")
    if not isinstance(phase, str) or not isinstance(error, str):
        return None
    if not _is_number(first_at) or not _is_number(last_at) or not _is_number(ticks):
        return None
    return PhaseFailureRecord(phase, error, first_at, last_at, int(ticks))


def phase_health_from_state(state):
    if not isinstance(state, dict):
        return None
    pid = state.get("pid")
    failures = state.get("failures")
    if not _is_number(pid) or not isinstance(failures, list):
        return None
    records = []
    for raw in failures:
        record = _record_from_state(raw)
        if record is None:
            return None
        records.append(record)
    return PhaseHealth(int(pid), tuple(records))


def phase_health_recorded(previous, pid, now, failures):
    kept = {}
    if previous is not None and previous.pid == pid:
        kept = {r.phase: r for r in previous.failures}
    records = []
    for failure in failures:
        earlier = kept.get(failure.phase)
        if earlier is None:
            records.append(PhaseFailureRecord(failure.phase, failure.error, now, now, 1))
        else:
            records.append(PhaseFailureRecord(
                failure.phase, failure.error, earlier.first_at, now, earlier.ticks + 1))
    return PhaseHealth(pid, tuple(records))


def phase_failure_readings(health):
    if health is None:
        return ()
    reportable = [r for r in health.failures if r.ticks >= PHASE_FAILURE_REPORT_TICKS]
    return tuple(sorted(reportable, key=lambda r: (-(r.last_at - r.first_at), r.phase)))


def phase_failure_duration_text(record):
    return tick_age_text(max(0, int(record.last_at - record.first_at)))


def phase_failure_text(record):
    error = " ".join(record.error.split())
    if len(error) > ERROR_TEXT_LIMIT:
        error = error[:ERROR_TEXT_LIMIT] + "..."
    return "%s has failed for %s (%d ticks): %s" % (
        record.phase, phase_failure_duration_text(record), record.ticks, error)
