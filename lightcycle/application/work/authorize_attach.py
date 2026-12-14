from dataclasses import dataclass
from typing import Optional

from lightcycle.application.errors import UseCaseError
from lightcycle.application.work.worker_scope import WorkerScope
from lightcycle.domain.work.outputs import BOOKKEEPING_TYPES
from lightcycle.domain.work.worker_permissions import (
    ENGINE_WRITTEN_TYPES,
    WORKER_RECORD_TYPES,
)


@dataclass(frozen=True)
class AuthorizeAttachInput:
    node: str
    atype: str
    internal: bool = False
    step: Optional[str] = None


class AuthorizeAttachUseCase:
    def __init__(self, store):
        self._store = store

    def execute(self, input: AuthorizeAttachInput) -> None:
        node_type = self._store.type_of(input.node)
        if node_type is None:
            raise UseCaseError("unknown node '%s'" % input.node)
        item = input.node if node_type == "item" else self._store.get_node(input.node).item
        WorkerScope(self._store).refuse_foreign_item(
            input.step, input.node, item, "attach", "attached", "artifacts")
        if input.internal:
            raise UseCaseError("a worker may not attach with --internal")
        if input.atype in WORKER_RECORD_TYPES:
            return
        if input.atype in BOOKKEEPING_TYPES:
            raise UseCaseError(
                "'%s' is engine bookkeeping; a worker may not attach it" % input.atype)
        if any(a.internal and a.type == input.atype
               for a in self._store.item_artifacts(input.node)):
            raise UseCaseError(
                "'%s' is internal on %s; a worker may not attach it" % (input.atype, input.node))
        if input.atype in ENGINE_WRITTEN_TYPES:
            raise UseCaseError(
                "'%s' is written by the engine; a worker may not attach it" % input.atype)
