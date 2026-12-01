import sys
from dataclasses import dataclass, field
from typing import List, Tuple

from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.pool.pr_lookups import (
    active_step_any,
    active_step_at,
    active_step_in_phase,
    false_on_failure,
    flow_for,
    latest_step,
    skip_unpinned,
)
from lightcycle.application.pool.stack_reads import read_stack, record_final_stack
from lightcycle.application.work.gate_hold import GateHold
from lightcycle.application.work.close_item import (
    RELEASE_PENDING_LABEL, CloseItemInput, CloseItemUseCase, TeardownRefused,
)
from lightcycle.domain.flow.hooks import PR_CLOSE, PR_MERGE
from lightcycle.domain.pool import stack_shape
from lightcycle.domain.runs import RunState
from lightcycle.ports.git import GitReadError


@dataclass(frozen=True)
class ResolveMergedPrsResponse:
    merged: List[str] = field(default_factory=list)
    abandoned: List[str] = field(default_factory=list)
    refused: List[Tuple[str, str]] = field(default_factory=list)


class ResolveMergedPrsUseCase:
    def __init__(self, store, github, worktrees, flow_service, complete, check_content_pin):
        self._store = store
        self._github = github
        self._worktrees = worktrees
        self._flow_service = flow_service
        self._complete = complete
        self._check_content_pin = check_content_pin
        self._gate_hold = GateHold(store)

    def _disposition_for_close(self, item, flow, outcome, stage):
        disposition = flow.disposition_for(outcome)
        if disposition is not None:
            return disposition
        step = (
            active_step_at(self._store, item.id, stage)
            or active_step_any(self._store, item.id)
            or latest_step(self._store, item.id)
        )
        if step is not None:
            ParkStepUseCase(self._store).execute(
                ParkInput(
                    step=step.id,
                    observation=(
                        "PR resolved with outcome '%s', but the workflow does not declare "
                        "a disposition for it" % outcome
                    ),
                    decision=(
                        "declare 'disposition: %s completed' or 'disposition: %s abandoned' "
                        "in the workflow bundle" % (outcome, outcome)
                    ),
                )
            )
        return None

    def _held(self, gate, text):
        if gate is None or not self._gate_hold.is_held(gate.id):
            return False
        self._gate_hold.observe(gate, text)
        return True

    def _at_another_gate(self, item, flow, stage):
        active = active_step_any(self._store, item.id)
        return (
            active is not None
            and active.stage != stage
            and active.stage in flow.merge_stages()
        )

    def _expire_holds(self, run):
        for held in self._store.open_holds(run.id):
            if held.step_id is None or self._store.find_node(held.step_id) is None:
                continue
            self._complete.execute(
                CompleteInput(
                    step=held.step_id, outcome="reject",
                    note="the PR closed before a decision was made",
                )
            )

    def _release_refused(self, run, step):
        findings = self._worktrees.phase_release_refusals(run)
        if not findings:
            return False
        text = "; ".join(findings)
        ParkStepUseCase(self._store).execute_once(
            ParkInput(
                step=step.id,
                observation="merged-phase release refused: %s" % text,
                decision=(
                    "commit, push or discard the work named; the release is retried on the next "
                    "tick and clears this on success"
                ),
            )
        )
        return True

    def _routed_step(self, item, flow, stage, phase, hook):
        step = active_step_at(self._store, item.id, stage)
        if step is not None:
            return step, None
        merge_stages = flow.merge_stages()
        routable = [
            s for s in merge_stages
            if flow.step_def(s).phase == phase and getattr(flow.step_def(s), hook)
        ]
        if len(routable) != 1:
            return None, None
        step = active_step_in_phase(self._store, self._flow_service, item.id, phase)
        if step is None or step.stage in merge_stages:
            return None, None
        return step, stage

    def _close_run_and_complete(self, run, state, step, outcome, via_stage=None):
        if self._release_refused(run, step):
            return None
        item = run.item
        held = RELEASE_PENDING_LABEL in self._store.labels_of(item)
        with self._store.transaction():
            self._expire_holds(run)
            self._store.close_run(run.id, state)
            if self._store.get_node(step.id).park:
                self._store.update_metadata(
                    step.id, {"reason": None, "needs": None, "tried": None}
                )
            resp = self._complete.execute(
                CompleteInput(step=step.id, outcome=outcome, via_stage=via_stage)
            )
            if self._worktrees is not None:
                self._store.label_add(item, RELEASE_PENDING_LABEL)
        if self._worktrees is not None:
            try:
                self._worktrees.release_run(run)
            except GitReadError as e:
                print(
                    "warning: merge-path release failed for %s, release-pending marker kept: %s"
                    % (run.id, e),
                    file=sys.stderr,
                )
                return resp
            if not held:
                self._store.label_remove(item, RELEASE_PENDING_LABEL)
        return resp

    def execute(self) -> ResolveMergedPrsResponse:
        merged, abandoned, refused = [], [], []
        close = CloseItemUseCase(self._store, self._worktrees)
        for item in self._store.all_nodes():
            if item.type != "item":
                continue
            if not any(r.pr for r in self._store.open_runs_of(item.id)):
                continue
            if active_step_any(self._store, item.id) is None:
                continue
            if skip_unpinned(self._store, self._flow_service, item):
                continue
            flow = flow_for(self._flow_service, item)
            resolved = False
            merged_by_pr = {}
            for stage in flow.merge_stages():
                sd = flow.step_def(stage)
                phase = sd.phase
                run = self._store.current_run(item.id, phase)
                pr_value = run.pr if run else None
                if pr_value is None:
                    continue
                self._check_content_pin.execute(item, pr_value, phase)
                merge_outcome = sd.pr_merge
                close_outcome = sd.pr_close
                stacked = bool(run.stack)
                if stacked:
                    stack = read_stack(self._github, run.stack)
                    if not stack.layers:
                        continue
                    for layer in stack.layers:
                        if layer.state == "merged":
                            merged_by_pr[layer.url] = True
                    if merge_outcome:
                        merged_by_pr[pr_value] = stack_shape.merge_blocker(stack.layers, pr_value) is None
                        gate = active_step_at(self._store, item.id, stage)
                        if merged_by_pr[pr_value] and not (
                                gate is not None and self._gate_hold.is_held(gate.id)):
                            run = record_final_stack(self._store, run, stack)
                elif merge_outcome and pr_value not in merged_by_pr:
                    merged_by_pr[pr_value] = false_on_failure(self._github.is_merged(pr_value))
                if merge_outcome and merged_by_pr[pr_value]:
                    nxt = flow.next(stage, merge_outcome)
                    if nxt and nxt.to_stage and not nxt.to_terminal:
                        step, via = self._routed_step(item, flow, stage, phase, PR_MERGE)
                        if step is None:
                            continue
                        if via is None and self._held(
                                step, "PR merged (would complete the gate with outcome '%s')"
                                % merge_outcome):
                            continue
                        resp = self._close_run_and_complete(
                            run, RunState.MERGED, step, merge_outcome, via
                        )
                        if resp is None:
                            continue
                        if resp.teardown_refusal:
                            refused.append((item.id, resp.teardown_refusal))
                        merged.append(item.id)
                    else:
                        gate, via = self._routed_step(item, flow, stage, phase, PR_MERGE)
                        if gate is None:
                            continue
                        if via is None and self._held(gate, "PR merged (would close the item)"):
                            continue
                        disposition = self._disposition_for_close(item, flow, merge_outcome, stage)
                        if disposition is None:
                            continue
                        self._expire_holds(run)
                        try:
                            close.execute(
                                CloseItemInput(
                                    item=item.id, reason=merge_outcome, disposition=disposition,
                                    merged_prs=frozenset(p for p, m in merged_by_pr.items() if m),
                                )
                            )
                        except TeardownRefused as e:
                            refused.append((item.id, str(e)))
                            break
                        resolved = True
                        merged.append(item.id)
                elif close_outcome and (
                        stack_shape.abandoned(stack.layers, pr_value) if stacked
                        else false_on_failure(self._github.is_closed_unmerged(pr_value))):
                    if stacked:
                        gate = active_step_at(self._store, item.id, stage)
                        if not (gate is not None and self._gate_hold.is_held(gate.id)):
                            run = record_final_stack(self._store, run, stack)
                    nxt = flow.next(stage, close_outcome)
                    if nxt and nxt.to_stage and not nxt.to_terminal:
                        step, via = self._routed_step(item, flow, stage, phase, PR_CLOSE)
                        if step is None:
                            continue
                        if via is None and self._held(
                                step, "PR closed without merging (would complete the gate "
                                "with outcome '%s')" % close_outcome):
                            continue
                        resp = self._close_run_and_complete(
                            run, RunState.ABANDONED, step, close_outcome, via
                        )
                        if resp is None:
                            continue
                        if resp.teardown_refusal:
                            refused.append((item.id, resp.teardown_refusal))
                        abandoned.append(item.id)
                    else:
                        if self._at_another_gate(item, flow, stage):
                            continue
                        gate = active_step_in_phase(
                            self._store, self._flow_service, item.id, phase
                        )
                        if gate is None:
                            continue
                        if self._held(gate, "PR closed without merging (would close the item)"):
                            continue
                        disposition = self._disposition_for_close(item, flow, close_outcome, stage)
                        if disposition is None:
                            continue
                        self._expire_holds(run)
                        try:
                            close.execute(
                                CloseItemInput(
                                    item=item.id, reason=close_outcome, disposition=disposition,
                                    merged_prs=frozenset(p for p, m in merged_by_pr.items() if m),
                                )
                            )
                        except TeardownRefused as e:
                            refused.append((item.id, str(e)))
                            break
                        resolved = True
                        abandoned.append(item.id)
                if resolved:
                    break
        return ResolveMergedPrsResponse(merged=merged, abandoned=abandoned, refused=refused)
