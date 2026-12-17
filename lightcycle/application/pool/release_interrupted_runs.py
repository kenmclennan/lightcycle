from dataclasses import dataclass, field
from typing import List, Tuple

from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.pool.pr_lookups import active_step_any
from lightcycle.application.work.close_item import RELEASE_PENDING_LABEL
from lightcycle.application.services.worktree import ReleaseRefused
from lightcycle.domain.runs import RunState
from lightcycle.domain.work import State
from lightcycle.ports.git import GitReadError


@dataclass(frozen=True)
class ReleaseInterruptedRunsResponse:
    released: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)


class ReleaseInterruptedRunsUseCase:
    def __init__(self, store, worktrees, hold_notes):
        self._store = store
        self._worktrees = worktrees
        self._hold_notes = hold_notes
        self._pending = None

    def _releasable(self, item_id):
        runs = self._store.runs_of(item_id)
        open_runs = [r for r in runs if r.state == RunState.OPEN]
        open_branches = {r.branch for r in open_runs if r.branch}
        open_paths = {self._worktrees.path_for_run(r) for r in open_runs}
        found = []
        for run in runs:
            if run.state == RunState.OPEN or not run.branch:
                continue
            if run.branch in open_branches:
                continue
            if self._worktrees.path_for_run(run) in open_paths:
                continue
            found.append(run)
        return found

    def _candidates(self):
        found = []
        for item in self._store.all_items():
            step = active_step_any(self._store, item.id)
            if step is None or step.state not in (State.QUEUED, State.RUNNING):
                continue
            found.extend(self._releasable(item.id))
        return found

    def _try_release(self, run, released, failed):
        try:
            if self._worktrees.release_interrupted(run):
                released.append(run.id)
            return True
        except ReleaseRefused as e:
            self._refuse(run, e.findings, failed)
        except GitReadError as e:
            failed.append((run.id, str(e)))
        return False

    def _refuse(self, run, findings, failed):
        text = "; ".join(findings)
        step = active_step_any(self._store, run.item)
        if step is None or step.state == State.RUNNING:
            failed.append((run.id, text))
            return
        ParkStepUseCase(self._store).execute_once(
            ParkInput(
                step=step.id,
                observation="interrupted release refused: %s" % text,
                decision=(
                    "commit, push or discard the work named, then lc set %s --state ready; "
                    "the release is retried on every tick" % step.id
                ),
            )
        )

    def _release_marked(self, released, failed):
        for item in self._store.items_with_label(RELEASE_PENDING_LABEL):
            clean = True
            for run in self._releasable(item.id):
                if not self._try_release(run, released, failed):
                    clean = False
            if clean:
                self._store.label_remove(item.id, RELEASE_PENDING_LABEL)

    def execute(self) -> ReleaseInterruptedRunsResponse:
        if self._pending is None:
            self._pending = self._candidates()
        released = []
        failed = []
        remaining = []
        for run in self._pending:
            if not self._try_release(run, released, failed):
                remaining.append(run)
        self._pending = remaining
        self._release_marked(released, failed)
        self._hold_notes.execute()
        return ReleaseInterruptedRunsResponse(released=released, failed=failed)
