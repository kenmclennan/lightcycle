import json
import os
from dataclasses import dataclass

from lightcycle.application.errors import UseCaseError
from lightcycle.domain.feedback import Reflection
from lightcycle.domain.work.artifact import provided_path


@dataclass(frozen=True)
class ReflectInput:
    step: str
    feedback: str = ""


@dataclass(frozen=True)
class ReflectResponse:
    reflection: Reflection


class ReflectUseCase:
    def __init__(self, store, fs, worktrees, flow):
        self._store = store
        self._fs = fs
        self._worktrees = worktrees
        self._flow = flow

    def _spec_hash(self, tid):
        t = self._store.get_node(tid)
        item = t.item or tid
        workflow = self._flow.workflow_for(t)
        if workflow is None:
            raise UseCaseError(
                "item %s has no pinned workflow, so its spec cannot be identified" % item
            )
        provided = self._flow.provided_types(t)
        if provided is None:
            raise UseCaseError(
                "item %s's workflow %s could not be loaded, so its spec cannot be identified"
                % (item, workflow)
            )
        spec = provided_path(self._store.item_artifacts(item), provided)
        if spec is None:
            return "unknown"
        path = spec
        if not os.path.isabs(spec):
            try:
                path = os.path.join(self._worktrees.context_path(), spec)
            except UseCaseError:
                return "unknown"
        data = self._fs.read_bytes(path)
        return Reflection.spec_hash_of(data) if data is not None else "unknown"

    def execute(self, input: ReflectInput) -> ReflectResponse:
        reflection = Reflection.create(input.step, input.feedback, self._spec_hash(input.step))
        self._store.add_artifact(
            input.step, "reflection", json.dumps(reflection.as_dict()), internal=True
        )
        return ReflectResponse(reflection=reflection)
