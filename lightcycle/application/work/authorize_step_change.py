from dataclasses import dataclass
from typing import Optional

from lightcycle.application.errors import UseCaseError
from lightcycle.application.work.worker_scope import WorkerScope
from lightcycle.ports.workers import RegistryUnreadable


@dataclass(frozen=True)
class AuthorizeStepChangeInput:
    node: str
    verb: str
    done: str
    spawnid: Optional[str] = None


class AuthorizeStepChangeUseCase:
    def __init__(self, store, workers):
        self._store = store
        self._workers = workers

    def execute(self, input: AuthorizeStepChangeInput) -> None:
        node_type = self._store.type_of(input.node)
        item = input.node if node_type == "item" else self._store.get_node(input.node).item
        acting = self._acting_step(input.spawnid)
        WorkerScope(self._store).refuse_foreign_item(
            acting, input.node, item, input.verb, input.done, "steps")
        if input.verb == "close" and node_type == "item":
            raise UseCaseError(
                "a worker may close only steps on its own item; '%s' is an item" % input.node)
        if node_type == "step" and input.node not in (acting, self._store.get_node(acting).watched_step):
            raise UseCaseError(
                "a worker may %s only the step it is running and the gate that step watches; "
                "'%s' is neither" % (input.verb, input.node))

    def _acting_step(self, spawnid):
        if not spawnid:
            return None
        try:
            return self._workers.step_for(spawnid)
        except RegistryUnreadable:
            return None
