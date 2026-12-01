import time
import traceback

from lightcycle.ports.phase_guard import PhaseFailure, PhaseGuardPort


class PhaseGuard(PhaseGuardPort):
    def __init__(self, worker_log, clock=time.time):
        self._worker_log = worker_log
        self._clock = clock
        self._seen = {}
        self._failures = []

    def run(self, phase, fn, fallback):
        try:
            result = fn()
        except Exception as e:
            self._record(phase, e)
            return fallback
        self._seen.pop(phase, None)
        return result

    def take_failures(self):
        failures = self._failures
        self._failures = []
        return failures

    def _record(self, phase, exc):
        error = "%s: %s" % (type(exc).__name__, exc)
        previous = self._seen.get(phase)
        repeats = previous[1] + 1 if previous is not None and previous[0] == error else 1
        self._seen[phase] = (error, repeats)
        self._failures.append(PhaseFailure(phase, error, repeats))
        stamp = time.strftime("%H:%M:%S", time.localtime(self._clock()))
        if repeats == 1:
            self._worker_log.append_run_log(
                "%s  %-7s  %s raised, the tick continues:\n%s" % (
                    stamp, "phase", phase, traceback.format_exc()))
        else:
            self._worker_log.append_run_log(
                "%s  %-7s  %s still failing (%d ticks): %s\n" % (
                    stamp, "phase", phase, repeats, error))
