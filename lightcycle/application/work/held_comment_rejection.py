from lightcycle.application.flow.complete_input import CompleteInput


class HeldCommentRejection:
    def __init__(self, store, complete):
        self._store = store
        self._complete = complete

    def execute(self, runs, note):
        for run in runs:
            for hold in self._store.open_holds(run.id):
                if hold.step_id is None or self._store.find_node(hold.step_id) is None:
                    continue
                self._complete.execute(CompleteInput(
                    step=hold.step_id, outcome="reject", note=note))
