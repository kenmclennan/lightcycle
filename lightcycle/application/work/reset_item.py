from dataclasses import dataclass
from typing import Tuple

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.work.close_item import (
    RELEASE_PENDING_LABEL,
    TEARDOWN_REFUSED_ARTIFACT,
)
from lightcycle.application.work.held_steps import HeldSteps
from lightcycle.application.work.overtaken_comments import EXPIRED_HOLDS_ARTIFACT
from lightcycle.domain.feedback import RETROED_LABEL
from lightcycle.domain.runs import RunState
from lightcycle.domain.work import State
from lightcycle.domain.work.item_attach import ITEM_ATTACH, ItemAttach
from lightcycle.domain.workflows.identity import parse_pin
from lightcycle.ports.git import GitReadError
from lightcycle.ports.github import ReadFailure


PR_COMMENT = "This item was reset in lightcycle and its work discarded."
_QUIET_COMMENT_ARTIFACT = "quiet-comment"
_ENGINE_ARTIFACTS = (TEARDOWN_REFUSED_ARTIFACT, EXPIRED_HOLDS_ARTIFACT, _QUIET_COMMENT_ARTIFACT)
_ATTEMPT_LABELS = (RELEASE_PENDING_LABEL, RETROED_LABEL)
_POLL_SECONDS = 0.1


@dataclass(frozen=True)
class ResetItemInput:
    item: str


@dataclass(frozen=True)
class ResetFailure:
    action: str
    target: str
    detail: str


@dataclass(frozen=True)
class ResetItemResponse:
    item: str
    state: str
    steps: Tuple[str, ...]
    runs: Tuple[str, ...]
    workers: Tuple[str, ...]
    prs_closed: Tuple[str, ...]
    prs_not_open: Tuple[Tuple[str, str], ...]
    worktrees: Tuple[str, ...]
    branches: Tuple[str, ...]
    remote_branches: Tuple[str, ...]
    dependencies: Tuple[Tuple[str, Tuple[str, ...]], ...]
    kept: Tuple[str, ...]
    failures: Tuple[ResetFailure, ...]


@dataclass(frozen=True)
class _Cleared:
    steps: Tuple[str, ...]
    runs: tuple
    held: tuple
    plans: tuple
    dependencies: tuple
    failures: tuple


class ResetItemUseCase:
    def __init__(
        self, store, workers, worktrees, github, complete, clock, sleep, grace_seconds
    ):
        self._store = store
        self._workers = workers
        self._worktrees = worktrees
        self._github = github
        self._complete = complete
        self._clock = clock
        self._sleep = sleep
        self._grace_seconds = grace_seconds
        self._held = HeldSteps(store, workers)

    def execute(self, input: ResetItemInput) -> ResetItemResponse:
        with self._store.transaction():
            self._refuse(input.item)
            cleared = self._clear(input.item)
        failures = list(cleared.failures)
        stopped = self._stop_workers(cleared, failures)
        closed, not_open = self._close_prs(cleared.runs, failures)
        worktrees, branches, remotes = self._discard(cleared.plans, failures)
        return ResetItemResponse(
            item=input.item,
            state=str(self._store.get_node(input.item).state),
            steps=cleared.steps,
            runs=tuple(run.id for run in cleared.runs),
            workers=stopped,
            prs_closed=closed,
            prs_not_open=not_open,
            worktrees=worktrees,
            branches=branches,
            remote_branches=remotes,
            dependencies=cleared.dependencies,
            kept=tuple(dict.fromkeys(
                a.type for a in self._store.item_artifacts(input.item) if not a.internal)),
            failures=tuple(failures),
        )

    def _refuse(self, item):
        kind = self._store.type_of(item)
        if kind is None:
            raise UseCaseError("unknown node '%s'" % item)
        if kind != "item":
            raise UseCaseError("'%s' is a step; lc reset takes an item" % item)
        if self._store.get_node(item).state == State.DONE:
            raise UseCaseError("%s is closed; run lc reopen %s first" % (item, item))
        attempted = (
            self._steps_of(item)
            or self._store.passes_of(item)
            or self._store.runs_of(item)
        )
        if not attempted:
            raise UseCaseError("%s has never been activated; nothing to reset" % item)

    def _steps_of(self, item):
        return [c for c in self._store.children(item) if c.type == "step"]

    def _clear(self, item):
        held = tuple(self._held.of_item(item))
        steps = self._steps_of(item)
        runs = tuple(self._store.runs_of(item))
        self._reject_held_comments(runs)
        plans, failures = self._plan(runs)
        dependencies = tuple(
            (s.id, tuple(s.blocked_by))
            for s in steps if s.state != State.DONE and s.blocked_by
        )
        self._remove_attached(item, steps)
        for step in steps:
            self._store.delete(step.id)
        self._store.discard_attempt(item)
        for atype in _ENGINE_ARTIFACTS:
            self._store.remove_artifact(item, atype)
        for label in _ATTEMPT_LABELS:
            self._store.label_remove(item, label)
        self._restore_selector(item)
        return _Cleared(
            steps=tuple(s.id for s in steps),
            runs=runs,
            held=held,
            plans=plans,
            dependencies=dependencies,
            failures=failures,
        )

    def _reject_held_comments(self, runs):
        for run in runs:
            for hold in self._store.open_holds(run.id):
                if hold.step_id is None or self._store.find_node(hold.step_id) is None:
                    continue
                self._complete.execute(CompleteInput(
                    step=hold.step_id, outcome="reject", note="the item was reset"))

    def _plan(self, runs):
        plans, failures = [], []
        for run in runs:
            if run.branch is None:
                continue
            try:
                plans.append(self._worktrees.discard_plan(run))
            except (UseCaseError, ValueError, GitReadError) as e:
                failures.append(ResetFailure(
                    "discard-run", run.id, "branch %s: %s" % (run.branch, e)))
        return tuple(plans), tuple(failures)

    def _remove_attached(self, item, steps):
        recorded = {
            ItemAttach.parse(a.value)
            for step in steps
            for a in self._store.item_artifacts(step.id)
            if a.type == ITEM_ATTACH
        }
        by_identity = {}
        for artifact in self._store.item_artifacts(item):
            by_identity.setdefault((artifact.type, artifact.label), []).append(artifact)
        for (atype, label), artifacts in by_identity.items():
            if all(ItemAttach.of(atype, label, a.value) in recorded for a in artifacts):
                self._store.remove_labelled_artifact(item, atype, label)

    def _restore_selector(self, item):
        parsed = parse_pin(self._store.item_workflow(item))
        if parsed is not None:
            origin, name, _sha = parsed
            self._store.edit_node(item, workflow="%s/%s" % (origin, name))

    def _stop_workers(self, cleared, failures):
        for step in cleared.steps:
            self._workers.forget_step(step)
        for _step, worker in cleared.held:
            self._workers.mark_halted(worker.spawnid)
            self._workers.kill(worker.pid)
        deadline = self._clock() + self._grace_seconds
        stopped = []
        for _step, worker in cleared.held:
            if self._exited(worker.pid, deadline):
                stopped.append(worker.spawnid)
            else:
                failures.append(ResetFailure(
                    "stop-worker", worker.spawnid,
                    "pid %s is still alive after %ss" % (worker.pid, self._grace_seconds)))
        return tuple(stopped)

    def _exited(self, pid, deadline):
        while True:
            self._workers.reap()
            if not self._workers.pid_alive(pid):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(_POLL_SECONDS)

    def _close_prs(self, runs, failures):
        merged = {run.pr for run in runs if run.pr and run.state == RunState.MERGED}
        closed, not_open = [], []
        for pr in dict.fromkeys(run.pr for run in runs if run.pr):
            if pr in merged:
                not_open.append((pr, "merged"))
                continue
            found = self._github.close_pr(pr, PR_COMMENT)
            if isinstance(found, ReadFailure):
                failures.append(ResetFailure("close-pr", pr, found.stderr.strip()))
            elif found == "OPEN":
                closed.append(pr)
            else:
                not_open.append((pr, found.lower()))
        return tuple(closed), tuple(not_open)

    def _discard(self, plans, failures):
        worktrees, branches, remotes = [], [], []
        distinct = {(p.target, p.path, p.branch): p for p in plans}
        for plan in distinct.values():
            result = self._worktrees.discard(plan)
            worktrees += [result.worktree] if result.worktree else []
            branches += [result.branch] if result.branch else []
            remotes += [result.remote_branch] if result.remote_branch else []
            failures.extend(ResetFailure(*f) for f in result.failures)
        return tuple(worktrees), tuple(branches), tuple(remotes)
