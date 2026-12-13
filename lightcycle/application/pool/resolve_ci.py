from dataclasses import dataclass, field
from typing import Any, List, Optional

from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.pool.pr_lookups import (
    flow_for, run_of, skip_unpinned,
)
from lightcycle.application.pool.skip_idle_ci_watch import SkipIdleCiWatchUseCase
from lightcycle.domain.pool import (
    MISSING_STATUS, CheckCancel, cancelled_check, check_label, ci_outcome, failing_checks, judged_checks, pr_workflows_expected, status_mismatch,
    timed_out_check, unfinished_runs,
)
from lightcycle.domain.pool.sleep import awake_elapsed
from lightcycle.domain.work import State
from lightcycle.ports.github import NotYetRead, PrSync, ReadFailure


@dataclass(frozen=True)
class CiUnread:
    step: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class ResolveCiResponse:
    ci_resolved: List[str] = field(default_factory=list)
    ci_unread: List[CiUnread] = field(default_factory=list)


@dataclass
class _Pass:
    still_unread: set = field(default_factory=set)
    ci_unread: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    awaited: set = field(default_factory=set)
    sleeps: tuple = ()


def _cancelled_identities(judged):
    return frozenset(
        (check_label(c), c.url, c.completed_at) for c in judged if c.conclusion == "cancelled")


@dataclass
class _Verdict:
    pr: str
    key: str
    sha: str
    outcome: str
    checks: Any
    judged: Any
    required: Any
    since: float
    now: float
    runs: Optional[int]
    expectation: Any
    base: str
    sleeps: tuple = ()
    unfinished: tuple = ()


def _run_label(run):
    url = " %s" % run.url if run.url else ""
    return "%s (%s, %s)%s" % (run.name, run.workflow_file, run.status, url)


def _reason(call, failure):
    kind = "not-yet-read" if isinstance(failure, NotYetRead) else "read-failed"
    return "%s-%s" % (call, kind)


class ResolveCiUseCase:
    def __init__(
        self, store, github, flow_service, complete, *, clock, poll_seconds, ci_ceiling_seconds,
        ci_start_window_seconds, ci_no_workflows_wait_seconds, wall_clock, views, trusted_authors,
        review_bots, ci_unconfirmed_note_polls,
    ):
        self._store = store
        self._github = github
        self._flow_service = flow_service
        self._complete = complete
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._ci_ceiling_seconds = ci_ceiling_seconds
        self._ci_start_window_seconds = ci_start_window_seconds
        self._ci_no_workflows_wait_seconds = ci_no_workflows_wait_seconds
        self._ci_unconfirmed_note_polls = ci_unconfirmed_note_polls
        self._wall_clock = wall_clock
        self._views = views
        self._skip_idle = SkipIdleCiWatchUseCase(
            store, github, flow_service, complete, trusted_authors=trusted_authors,
            review_bots=review_bots)
        self._unread = {}
        self._unread_run = {}
        self._noted = {}
        self._first_epoch = {}
        self._first_judged = {}
        self._cancel_parked = {}
        self._lagging = {}
        self._expected = {}
        self._unfinished_since = {}
        self._mismatch_noted = set()
        ci_ceiling_seconds()
        ci_start_window_seconds()
        ci_no_workflows_wait_seconds()
        ci_unconfirmed_note_polls()

    def _note_unread(self, step, reason, failure, still_unread, ci_unread, key=None):
        key = key or step.id
        now = self._clock()
        since, _, logged = self._unread.get(key, (now, reason, None))
        still_unread.add(key)
        self._unread[key] = (since, reason, logged)
        run_reason, run_since = self._unread_run.get(key, (reason, now))
        if run_reason != reason:
            run_since = now
        self._unread_run[key] = (reason, run_since)
        if now - run_since > self._ci_ceiling_seconds() and self._store.get_node(step.id).role == "engine":
            self._park_unread(step, reason, failure, int(now - run_since))
            self._unread_run.pop(key, None)
            return
        if now - since > self._poll_seconds() and reason != logged:
            logged = reason
            ci_unread.append(CiUnread(step.id, reason, getattr(failure, "stderr", "") or ""))
        self._unread[key] = (since, reason, logged)

    def _park_unread(self, step, reason, failure, elapsed):
        pr_value = run_of(self._store, self._flow_service, step).pr
        text = getattr(failure, "stderr", "") or "none reported"
        ParkStepUseCase(self._store).execute(ParkInput(
            step=step.id,
            observation=(
                "poll-ci could not read GitHub for PR %s: %s has failed for %ds, past the ceiling of "
                "%ds (ci-check-ceiling-seconds). Last error: %s."
            ) % (pr_value, reason, elapsed, self._ci_ceiling_seconds(), text),
            decision=(
                "Find out why GitHub cannot be read - for example run gh auth status and check the token "
                "has the scopes the poll needs (the rules read needs the repository administration or "
                "rules scope) - fix it, then unblock this step. Unblocking restarts the wait for a fresh ceiling."
            ),
            tried="Re-read on every poll for %ds." % elapsed,
        ))

    def _note_unconfirmed(self, step, pr_value, key):
        now = self._clock()
        since = self._unread[key][0]
        interval = self._ci_unconfirmed_note_polls() * self._poll_seconds()
        last = self._noted.get(key, since)
        if now - last <= interval:
            return
        self._noted[key] = now
        self._store.note_condition(
            step.id,
            "poll-ci is waiting for a GitHub poll to confirm %s; no poll has confirmed it for more "
            "than %d poll intervals (ci-unconfirmed-note-polls)"
            % (pr_value, self._ci_unconfirmed_note_polls()),
        )

    def _note_mismatch(self, step, judged, key):
        if key in self._mismatch_noted:
            return
        odd = next((c for c in judged if status_mismatch(c)), None)
        if odd is None:
            return
        self._mismatch_noted.add(key)
        self._store.note_condition(
            step.id,
            "poll-ci is holding check '%s' pending: GitHub reports it completed with no conclusion"
            % check_label(odd),
        )

    def _required(self, pr_value):
        sync = self._github.pr_sync_state(pr_value)
        if not isinstance(sync, PrSync):
            return None, _reason("sync", sync), sync
        value = self._github.required_checks(sync.base_key)
        if isinstance(value, ReadFailure):
            return None, _reason("rules", value), value
        return value, None, None

    def _expectation(self, step, pr_value, sha, still_unread, ci_unread, key):
        cached = self._expected.get(key)
        if cached and cached[0] == sha:
            return cached[1]
        sources = self._github.workflow_sources(pr_value, sha)
        if isinstance(sources, ReadFailure):
            self._note_unread(step, _reason("workflow-sources", sources), sources, still_unread, ci_unread, key)
            return None
        files = self._github.changed_files(pr_value, sha)
        if isinstance(files, ReadFailure):
            self._note_unread(step, _reason("changed-files", files), files, still_unread, ci_unread, key)
            return None
        sync = self._github.pr_sync_state(pr_value)
        if isinstance(sync, ReadFailure):
            self._note_unread(step, _reason("sync", sync), sync, still_unread, ci_unread, key)
            return None
        base = sync.base_key.partition("@")[2]
        expectation = (pr_workflows_expected(sources, base, files), base)
        self._expected[key] = (sha, expectation)
        return expectation

    def _park_stalled(self, step, where, sha, window, base, expectation, elapsed):
        names = ", ".join(expectation.expected)
        unreadable = ", ".join(expectation.unreadable) or "none"
        ParkStepUseCase(self._store).execute(ParkInput(
            step=step.id,
            observation=(
                "No workflow run appeared for %s within %ds (ci-start-window-seconds) although "
                "these workflows should run for base %s: %s. Could not read or parse: %s. %s."
            ) % (sha, window, base, names, unreadable, where),
            decision=(
                "Open the PR's Actions tab and find out why nothing started (a merge conflict also "
                "stops pull_request runs). Fix or re-run the workflows, or confirm they do not run "
                "on this PR, then unblock this step; unblocking restarts the wait for a fresh window."
            ),
            tried="Listed workflow runs for the head on every poll for %ds." % elapsed,
        ))

    def _park_unfinished(self, step, where, sha, window, runs, elapsed):
        labels = ", ".join(_run_label(r) for r in runs)
        ParkStepUseCase(self._store).execute(ParkInput(
            step=step.id,
            observation=(
                "Every reported check passed on %s, but workflow run(s) %s had not finished within "
                "%ds (ci-start-window-seconds), %s."
            ) % (sha, labels, window, where),
            decision=(
                "Open each run on the PR's Actions tab and find out why it has not started or "
                "finished (a saturated or offline runner pool leaves a run queued with no jobs). "
                "Re-run or cancel it, then unblock this step; unblocking restarts the wait for a "
                "fresh window."
            ),
            tried=(
                "Listed the head's pull_request and pull_request_target workflow runs on every "
                "poll for %ds." % elapsed
            ),
        ))

    def _park_cancelled(self, step, where, sha, check):
        url = " (%s)" % check.url if check.url else ""
        ParkStepUseCase(self._store).execute(ParkInput(
            step=step.id,
            observation=(
                "Check '%s'%s was cancelled on %s, %s, and no other check failed; GitHub records no "
                "job time limit and no failure on a file for it, so no code change is called for."
            ) % (check_label(check), url, sha, where),
            decision=(
                "Rerun the cancelled job, then unblock this step; unblocking waits up to the CI check ceiling "
                "for a newer result and parks again only if the same cancelled result is still the latest."
            ),
            tried="Judged every check on the head; none failed and the cancelled one is not a failure.",
        ))

    def _park_head_lag(self, step, pr_value, head, branch, elapsed):
        ParkStepUseCase(self._store).execute(ParkInput(
            step=step.id,
            observation=(
                "The head of PR %s has stayed at %s while its branch is at %s for %ds "
                "(ci-start-window-seconds), so CI has not been judged."
            ) % (pr_value, head, branch, elapsed),
            decision=(
                "Check why GitHub has not moved the PR head to the branch (a push that did not "
                "reach the PR, a closed or reopened PR), then unblock this step; unblocking "
                "restarts the wait for a fresh window."
            ),
            tried="Compared the PR head with its branch ref on every poll for %ds." % elapsed,
        ))

    def _hold_for_lag(self, step, pr_value, key, head, ctx):
        now = self._clock()
        since, noted = self._lagging.get(key, (now, False))
        branch = self._github.pr_view(pr_value)
        branch_sha = getattr(branch, "branch_sha", "")
        window = self._ci_start_window_seconds()
        if window is not None and now - since > window:
            self._lagging.pop(key, None)
            if self._store.get_node(step.id).role == "engine":
                self._park_head_lag(step, pr_value, head, branch_sha, int(now - since))
            return
        if not noted:
            self._store.note_condition(
                step.id,
                "poll-ci is holding CI for %s: the PR head is %s but its branch is at %s"
                % (pr_value, head, branch_sha),
            )
        self._lagging[key] = (since, True)

    def _already_closed(self, step):
        return self._store.get_node(step.id).state == State.DONE

    def _judge(self, step, pr_value, key, ctx):
        epoch = self._first_epoch.setdefault(key, self._views.poll_epoch())
        ctx.seen.add(key)
        ctx.awaited.add(pr_value)
        if not self._views.confirmed_after(pr_value, epoch):
            held_sha = self._github.head_sha(pr_value)
            if held_sha and not isinstance(held_sha, ReadFailure):
                self._github.check_runs(pr_value, held_sha)
            self._note_unread(step, "view-not-confirmed", None, ctx.still_unread, ctx.ci_unread, key)
            self._note_unconfirmed(step, pr_value, key)
            return None
        sha = self._github.head_sha(pr_value)
        if isinstance(sha, ReadFailure):
            self._note_unread(step, _reason("head", sha), sha, ctx.still_unread, ctx.ci_unread, key)
            return None
        if not sha:
            return None
        lag = self._github.head_lags_branch(pr_value)
        if isinstance(lag, (ReadFailure, NotYetRead)):
            self._note_unread(step, _reason("head-lag", lag), lag, ctx.still_unread, ctx.ci_unread, key)
            return None
        if lag:
            self._hold_for_lag(step, pr_value, key, sha, ctx)
            return None
        self._lagging.pop(key, None)
        checks = self._github.check_runs(pr_value, sha)
        if isinstance(checks, ReadFailure):
            self._note_unread(
                step, _reason("checks", checks), checks, ctx.still_unread, ctx.ci_unread, key)
            return None
        required, reason, failure = self._required(pr_value)
        if reason is not None:
            self._note_unread(step, reason, failure, ctx.still_unread, ctx.ci_unread, key)
            return None
        ceiling = self._ci_ceiling_seconds()
        now = self._wall_clock()
        judged_sha, since = self._first_judged.get(key, (None, now))
        if judged_sha != sha:
            since = now
        self._first_judged[key] = (sha, since)
        judged = judged_checks(checks, required, since)
        self._note_mismatch(step, judged, key)
        runs = None
        expectation = None
        base = ""
        if not judged:
            runs = self._github.workflow_runs(pr_value, sha)
            if isinstance(runs, ReadFailure):
                self._note_unread(
                    step, _reason("workflow-runs", runs), runs, ctx.still_unread, ctx.ci_unread, key)
                return None
            if runs == 0:
                found = self._expectation(
                    step, pr_value, sha, ctx.still_unread, ctx.ci_unread, key)
                if found is None:
                    return None
                expectation, base = found
        outcome = ci_outcome(
            checks, required, now, ceiling, since, runs=runs, sleeps=ctx.sleeps,
            expected=expectation.expected if expectation else None,
            start_window=self._ci_start_window_seconds(),
            quiet_wait=self._ci_no_workflows_wait_seconds(),
        )
        outcome = self._hold_stale_cancel(key, sha, outcome, judged, now, ceiling, since, ctx)
        pending_runs = ()
        if outcome == "success" and judged and required is None:
            listed = self._github.pr_workflow_runs(pr_value, sha)
            if isinstance(listed, ReadFailure):
                self._note_unread(
                    step, _reason("workflow-run-list", listed), listed, ctx.still_unread, ctx.ci_unread, key)
                return None
            pending_runs = unfinished_runs(listed)
            outcome = self._hold_unfinished(step, pr_value, key, sha, pending_runs, now, ctx, outcome)
        return _Verdict(
            pr_value, key, sha, outcome, checks, judged, required, since, now, runs, expectation,
            base, sleeps=ctx.sleeps, unfinished=pending_runs,
        )

    def _hold_unfinished(self, step, pr_value, key, sha, pending_runs, now, ctx, outcome):
        if not pending_runs:
            self._unfinished_since.pop(key, None)
            return outcome
        held = self._unfinished_since.get(key)
        if held is None or held[0] != sha:
            held = (sha, now)
            self._unfinished_since[key] = held
            self._store.note_condition(
                step.id,
                "poll-ci is holding CI for %s: every reported check passed on %s, but workflow "
                "run(s) %s have not finished"
                % (pr_value, sha, ", ".join(_run_label(r) for r in pending_runs)),
            )
        window = self._ci_start_window_seconds()
        if window is not None and awake_elapsed(held[1], now, ctx.sleeps) > window:
            return "stalled"
        return "pending"

    def _hold_stale_cancel(self, key, sha, outcome, judged, now, ceiling, since, ctx):
        entry = self._cancel_parked.get(key)
        if entry is None:
            return outcome
        if entry[0] != sha:
            del self._cancel_parked[key]
            return outcome
        if outcome != "cancelled":
            return outcome
        if awake_elapsed(since, now, ctx.sleeps) > ceiling:
            return outcome
        current = _cancelled_identities(judged)
        if current and current <= entry[1]:
            return "pending"
        return outcome

    def _head_still(self, v):
        return self._github.head_sha(v.pr) == v.sha

    def _park_for(self, step, v, where):
        if v.outcome == "stalled":
            if not self._head_still(v):
                return False
            if v.unfinished:
                start = self._unfinished_since.get(v.key, (v.sha, v.now))[1]
                self._park_unfinished(
                    step, where, v.sha, self._ci_start_window_seconds(), v.unfinished,
                    int(awake_elapsed(start, v.now, v.sleeps)),
                )
            else:
                self._park_stalled(
                    step, where, v.sha, self._ci_start_window_seconds(), v.base, v.expectation,
                    int(awake_elapsed(v.since, v.now, v.sleeps)),
                )
            self._first_judged.pop(v.key, None)
            self._expected.pop(v.key, None)
            self._unfinished_since.pop(v.key, None)
            return True
        if not self._head_still(v):
            return False
        judged = judged_checks(v.checks, v.required, v.since)
        self._park_cancelled(step, where, v.sha, cancelled_check(judged))
        self._cancel_parked[v.key] = (v.sha, _cancelled_identities(judged))
        self._first_judged.pop(v.key, None)
        return True

    def _timeout_note(self, v, where):
        ceiling = self._ci_ceiling_seconds()
        hung = timed_out_check(v.judged, v.now, ceiling, v.since, v.sleeps)
        url = " %s" % hung.url if hung and hung.url else ""
        if hung is None:
            return (
                "CI timed out on %s: %d workflow run(s) listed for the head but no check run "
                "appeared after %ds, past the ceiling of %ds (ci-check-ceiling-seconds), %s."
            ) % (v.sha, v.runs, int(awake_elapsed(v.since, v.now, v.sleeps)), ceiling, where)
        if hung.status == MISSING_STATUS:
            return (
                "CI timed out on %s: required check '%s' never appeared after %ds, past the "
                "ceiling of %ds (ci-check-ceiling-seconds), %s."
            ) % (v.sha, hung.name, int(awake_elapsed(v.since, v.now, v.sleeps)), ceiling, where)
        started = hung.started_at if hung.started_at > 0 else v.since
        return (
            "CI timed out on %s: check '%s'%s still %s after %ds, past the "
            "ceiling of %ds (ci-check-ceiling-seconds), %s."
        ) % (v.sha, check_label(hung), url, hung.status.replace("_", " "), int(awake_elapsed(started, v.now, v.sleeps)),
             ceiling, where)

    def _failure_note(self, v, where):
        failing = failing_checks(judged_checks(v.checks, v.required, v.since))
        described = []
        for fc in failing:
            clause = "check '%s'%s" % (check_label(fc), " %s" % fc.url if fc.url else "")
            reason = CheckCancel(fc.conclusion, fc.annotations).reason
            described.append("%s (%s)" % (clause, reason) if reason else clause)
        clauses = ", ".join(described) or "check 'unknown'"
        return "CI failed on %s: %s, %s." % (v.sha, clauses, where)

    def _finish(self, step, sd, v, ci_resolved):
        where = "PR %s" % v.pr
        if v.outcome == "pending":
            return
        if v.outcome in ("stalled", "cancelled"):
            self._park_for(step, v, where)
            return
        if v.outcome == "success" and sd.ci_success:
            self._store.add_artifact(step.id, "ci-judged-sha", v.sha, internal=True)
            note = "CI succeeded on %s." % v.sha if v.judged else (
                "no CI checks are defined for this repo; none appeared on %s." % v.sha)
            if self._already_closed(step):
                return
            done = self._complete.execute(CompleteInput(
                step=step.id, outcome=sd.ci_success, note=note,
            ))
            if done.next_step:
                self._skip_idle.execute(step, done.next_step, v.pr, v.sha)
            ci_resolved.append(step.item)
        elif v.outcome == "timeout" and sd.ci_failure:
            if not self._head_still(v):
                return
            self._store.add_artifact(step.id, "ci-judged-sha", v.sha, internal=True)
            note = self._timeout_note(v, where)
            if self._already_closed(step):
                return
            self._complete.execute(CompleteInput(step=step.id, outcome=sd.ci_failure, note=note))
            ci_resolved.append(step.item)
        elif v.outcome == "failure" and sd.ci_failure:
            if not self._head_still(v):
                return
            self._store.add_artifact(step.id, "ci-judged-sha", v.sha, internal=True)
            note = self._failure_note(v, where)
            if self._already_closed(step):
                return
            self._complete.execute(CompleteInput(step=step.id, outcome=sd.ci_failure, note=note))
            ci_resolved.append(step.item)

    def execute(self, sleeps=()) -> ResolveCiResponse:
        ci_resolved = []
        ctx = _Pass(sleeps=tuple(sleeps))
        for step in self._store.all_nodes():
            if step.type != "step" or step.state == State.DONE or step.role != "engine":
                continue
            if skip_unpinned(self._store, self._flow_service, step):
                continue
            flow = flow_for(self._flow_service, step)
            sd = flow.step_def(step.stage)
            if sd.ci_success is None and sd.ci_failure is None:
                continue
            run = run_of(self._store, self._flow_service, step)
            pr_value = run.pr if run else None
            if not pr_value:
                continue
            v = self._judge(step, pr_value, step.id, ctx)
            if v is not None:
                self._finish(step, sd, v, ci_resolved)
        for key in [k for k in self._unread if k not in ctx.still_unread]:
            del self._unread[key]
        for key in [k for k in self._unread_run if k not in ctx.still_unread]:
            del self._unread_run[key]
        for key in [k for k in self._noted if k not in ctx.still_unread]:
            del self._noted[key]
        self._views.hold_prs(ctx.awaited)
        for key in [k for k in self._first_epoch if k not in ctx.seen]:
            del self._first_epoch[key]
        for key in [k for k in self._first_judged if k not in ctx.seen]:
            del self._first_judged[key]
        for key in [k for k in self._lagging if k not in ctx.seen]:
            del self._lagging[key]
        for key in [k for k in self._expected if k not in ctx.seen]:
            del self._expected[key]
        for key in [k for k in self._unfinished_since if k not in ctx.seen]:
            del self._unfinished_since[key]
        for key in list(self._cancel_parked):
            node = self._store.find_node(key)
            if node is None or node.state == State.DONE:
                del self._cancel_parked[key]
        self._mismatch_noted &= ctx.seen
        return ResolveCiResponse(ci_resolved=ci_resolved, ci_unread=ctx.ci_unread)
