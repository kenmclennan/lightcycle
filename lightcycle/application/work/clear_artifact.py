import json
from dataclasses import dataclass
from typing import Optional

from lightcycle.application.errors import UseCaseError
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.domain.feedback.review_yield import CAUSED_BY, FOUND_BY
from lightcycle.domain.runs import RUN_FIELDS
from lightcycle.domain.work import State
from lightcycle.domain.work.frozen_inputs import FrozenInputs
from lightcycle.domain.work.node_id import node_id_key


@dataclass(frozen=True)
class ClearArtifactInput:
    node: str
    atype: str
    label: Optional[str] = None
    worker: bool = False
    step: Optional[str] = None


class ClearArtifactUseCase:
    def __init__(self, store, flow):
        self._store = store
        self._flow = flow

    def execute(self, input: ClearArtifactInput):
        self._refuse_non_artifact(input.atype)
        node_type = self._store.type_of(input.node)
        if node_type is None:
            raise UseCaseError("unknown node '%s'" % input.node)
        item = input.node if node_type == "item" else self._store.get_node(input.node).item
        if input.worker:
            self._refuse_foreign_item(input, item)
        nodes = self._matched_nodes(input, node_type)
        if not nodes:
            labeled = "" if input.label is None else " labeled '%s'" % input.label
            raise UseCaseError(
                "'%s' has no '%s' artifact%s to clear" % (input.node, input.atype, labeled))
        if input.worker:
            self._refuse_internal(input, nodes)
        with self._store.transaction():
            for node in nodes:
                self._store.remove_labelled_artifact(node, input.atype, input.label)
            self._strike_from_open_steps(input, item, nodes)
        return nodes

    def _refuse_non_artifact(self, atype):
        if atype == "stack":
            raise UseCaseError("stacked PRs are no longer supported")
        if atype in RUN_FIELDS:
            raise UseCaseError(
                "'%s' is a phase-run field, not an artifact; it cannot be cleared" % atype)
        if atype == "repo":
            raise UseCaseError("'repo' is a field of the item, not an artifact; it cannot be cleared")
        if atype in (CAUSED_BY, FOUND_BY):
            raise UseCaseError(
                "'%s' is set when creating or editing an item: use `lc set <item> --unset %s`"
                % (atype, atype))

    def _refuse_foreign_item(self, input, item):
        if not input.step or self._store.type_of(input.step) != "step":
            raise UseCaseError(
                "cannot tell which step this worker is running, so nothing was cleared")
        if self._store.get_node(input.step).item != item:
            raise UseCaseError(
                "a worker may clear only artifacts on its own item; '%s' is not on it"
                % input.node)

    def _rows(self, node, input):
        return [
            a for a in self._store.item_artifacts(node)
            if a.type == input.atype and a.label == input.label
        ]

    def _matched_nodes(self, input, node_type):
        candidates = {input.node}
        if node_type == "item":
            outputs = ItemOutputs(self._store, self._flow).for_item(input.node)
            for entry in outputs.artifacts:
                if entry.identity == (input.atype, input.label):
                    versions = (entry,) + outputs.history_of(entry)
                    candidates.update(v.step for v in versions if v.step is not None)
        matched = [n for n in candidates if self._rows(n, input)]
        return tuple(sorted(matched, key=node_id_key))

    def _refuse_internal(self, input, nodes):
        for node in nodes:
            if any(a.internal for a in self._rows(node, input)):
                raise UseCaseError(
                    "'%s' is internal on %s; a worker may not clear it" % (input.atype, node))

    def _strike_from_open_steps(self, input, item, nodes):
        sources = {None if node == item else node for node in nodes}
        for stamp in self._store.step_stamps(item):
            if self._store.get_node(stamp.id).state in (State.DONE, State.RUNNING):
                continue
            row = self._store.step_inputs(stamp.id)
            if row is None:
                continue
            frozen_at, raw = row
            body = json.loads(raw)
            stripped = FrozenInputs(body).without(input.atype, input.label, sources)
            if stripped != body:
                self._store.save_step_inputs(stamp.id, frozen_at, json.dumps(stripped))
