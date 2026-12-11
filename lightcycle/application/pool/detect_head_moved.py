from dataclasses import dataclass, field
from typing import List

from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.pool.pr_lookups import (
    flow_for, latest_artifact, latest_judged_artifact, run_of, skip_unpinned,
)
from lightcycle.application.work.gate_hold import GateHold, route_name
from lightcycle.domain.work import State
from lightcycle.ports.github import ReadFailure

CI_JUDGED_SHA = "ci-judged-sha"
PR_HEAD_SHA = "pr-head-sha"


@dataclass(frozen=True)
class DetectHeadMovedResponse:
    head_moved: List[str] = field(default_factory=list)


class DetectHeadMovedUseCase:
    def __init__(self, store, github, flow_service, complete):
        self._store = store
        self._github = github
        self._flow_service = flow_service
        self._complete = complete
        self._gate_hold = GateHold(store)

    def _artifact(self, step_id, atype):
        return latest_artifact(self._store, step_id, atype)

    def _judged(self, step, flow, atype):
        return latest_judged_artifact(self._store, flow, step, atype)

    def _judged_sha(self, step, flow):
        return self._judged(step, flow, CI_JUDGED_SHA)

    def _feedback_in_flight(self, step):
        return any(
            node.type == "step" and node.state != State.DONE and node.watched_step == step.id
            for node in self._store.children(step.item)
        )

    def _observe(self, step, flow, sd):
        self._gate_hold.observe(
            step, "PR head moved (would route to %s)" % route_name(flow, step, sd.pr_head_moved))

    def execute(self, reads) -> DetectHeadMovedResponse:
        head_moved = []
        for step in self._store.all_nodes():
            if step.type != "step" or step.state == State.DONE or not step.item:
                continue
            if skip_unpinned(self._store, self._flow_service, step):
                continue
            flow = flow_for(self._flow_service, step)
            sd = flow.step_def(step.stage)
            if sd.pr_merge is None or sd.pr_head_moved is None:
                continue
            run = run_of(self._store, self._flow_service, step)
            pr = run.pr if run else None
            if pr is None:
                continue
            sync = reads.read(pr)
            if isinstance(sync, ReadFailure) or not sync.head_sha:
                continue
            if self._feedback_in_flight(step):
                continue
            recorded = self._artifact(step.id, PR_HEAD_SHA)
            if recorded is None:
                recorded = self._judged_sha(step, flow)
                if recorded is None:
                    self._store.add_artifact(step.id, PR_HEAD_SHA, sync.head_sha, internal=True)
                    continue
                self._store.add_artifact(step.id, PR_HEAD_SHA, recorded, internal=True)
            if recorded != sync.head_sha:
                if self._gate_hold.is_held(step.id):
                    self._observe(step, flow, sd)
                    continue
                self._complete.execute(CompleteInput(step=step.id, outcome=sd.pr_head_moved))
                head_moved.append(step.item)
        return DetectHeadMovedResponse(head_moved=head_moved)
