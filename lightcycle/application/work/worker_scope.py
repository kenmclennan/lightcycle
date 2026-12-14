from lightcycle.application.errors import UseCaseError


class WorkerScope:
    def __init__(self, store):
        self._store = store

    def refuse_foreign_item(self, step, node, item, verb, done, noun):
        if not step or self._store.type_of(step) != "step":
            raise UseCaseError(
                "cannot tell which step this worker is running, so nothing was %s" % done)
        if self._store.get_node(step).item != item:
            raise UseCaseError(
                "a worker may %s only %s on its own item; '%s' is not on it" % (verb, noun, node))
