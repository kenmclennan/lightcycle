from dataclasses import dataclass

from lightcycle.domain.pool.sleep import awake_elapsed

_PASSING_CONCLUSIONS = ("success", "skipped", "neutral")
_CANCELLED = "cancelled"
_FAILURE_LEVEL = "failure"
_RUNNER_PATH = ".github"
_TIME_LIMIT_MESSAGE = "exceeded the maximum execution time"


MISSING_STATUS = "missing"


@dataclass(frozen=True)
class MissingCheck:
    name: str
    started_at: float
    status: str = MISSING_STATUS
    conclusion: None = None
    url: str = ""
    completed_at: float = 0.0
    workflow: str = ""


def check_label(check):
    if check.workflow:
        return "%s / %s" % (check.workflow, check.name)
    return check.name


def is_concluded(check):
    if not check.conclusion:
        return False
    return check.status == "completed" or check.completed_at > 0


def status_mismatch(check):
    return check.status == "completed" and not check.conclusion


def judged_checks(checks, required=None, since=0.0):
    if required is None:
        return tuple(checks)
    matched = tuple(c for c in checks if c.name in required)
    present = {c.name for c in matched}
    absent = tuple(
        MissingCheck(name=name, started_at=since)
        for name in sorted(required - present)
    )
    return matched + absent


QUEUED_STATUS = "queued"
QUEUED_CEILING_FACTOR = 6


def _check_ceiling(check, ceiling):
    if check.status == QUEUED_STATUS:
        return ceiling * QUEUED_CEILING_FACTOR
    return ceiling


def timed_out_check(checks, now, ceiling, since=0.0, sleeps=()):
    if ceiling is None:
        return None
    return next(
        (c for c in checks
         if not is_concluded(c)
         and (c.started_at if c.started_at > 0 else since) > 0
         and awake_elapsed(c.started_at if c.started_at > 0 else since, now, sleeps) > _check_ceiling(c, ceiling)),
        None,
    )


RUNNING_STATUS = "in_progress"


def running_check_under_ceiling(checks, now, ceiling, since=0.0, sleeps=()):
    if ceiling is None:
        return None
    return next(
        (c for c in checks
         if c.status == RUNNING_STATUS
         and not is_concluded(c)
         and (c.started_at if c.started_at > 0 else since) > 0
         and awake_elapsed(c.started_at if c.started_at > 0 else since, now, sleeps) <= ceiling),
        None,
    )


def _empty_outcome(now, ceiling, since, runs, expected, start_window, quiet_wait, sleeps=()):
    if since <= 0 or runs is None:
        return "pending"
    elapsed = awake_elapsed(since, now, sleeps)
    if runs > 0:
        return "timeout" if ceiling is not None and elapsed > ceiling else "pending"
    if expected is None:
        return "pending"
    if expected:
        return "stalled" if start_window is not None and elapsed > start_window else "pending"
    return "success" if quiet_wait is not None and elapsed > quiet_wait else "pending"


def ci_outcome(
    checks, required=None, now=0.0, ceiling=None, since=0.0, *,
    runs=None, expected=None, start_window=None, quiet_wait=None, sleeps=(),
):
    judged = judged_checks(checks, required, since)
    if not judged:
        return _empty_outcome(
            now, ceiling, since, runs, expected, start_window, quiet_wait, sleeps)
    if failing_checks(judged):
        if running_check_under_ceiling(judged, now, ceiling, since, sleeps) is not None:
            return "pending"
        return "failure"
    if timed_out_check(judged, now, ceiling, since, sleeps) is not None:
        return "timeout"
    if any(not is_concluded(c) for c in judged):
        return "pending"
    return "cancelled" if cancelled_check(judged) else "success"


@dataclass(frozen=True)
class CheckCancel:
    conclusion: str
    annotations: tuple = ()

    @property
    def is_failure(self):
        return bool(self.reason)

    @property
    def reason(self):
        if self.conclusion != _CANCELLED:
            return ""
        failures = tuple(a for a in self.annotations if a.level == _FAILURE_LEVEL)
        if any(a.path == _RUNNER_PATH and _TIME_LIMIT_MESSAGE in a.message for a in failures):
            return "cancelled at its job time limit"
        if any(a.path != _RUNNER_PATH for a in failures):
            return "cancelled after reporting failures"
        return ""


def failing_checks(checks):
    return tuple(
        c for c in checks
        if is_concluded(c)
        and c.conclusion not in _PASSING_CONCLUSIONS
        and (c.conclusion != _CANCELLED or CheckCancel(c.conclusion, c.annotations).is_failure)
    )


def cancelled_check(checks):
    return next((c for c in checks if c.conclusion == _CANCELLED), None)


def unfinished_runs(runs):
    return tuple(r for r in runs if r.status != "completed")
