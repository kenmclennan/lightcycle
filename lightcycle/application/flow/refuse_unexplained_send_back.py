from lightcycle.application.errors import UseCaseError


class RefuseUnexplainedSendBackUseCase:
    def __init__(self, store, flow):
        self._store = store
        self._flow = flow

    def execute(self, step_id, outcome, note):
        if note is not None and note.strip():
            return
        t = self._store.get_node(step_id)
        name = self._flow.workflow_for(t)
        if name is None:
            return
        flow = self._flow.load_flow(name)
        if outcome not in flow.step_def(t.stage).sends_back:
            return
        raise UseCaseError(
            "%s (%s) sends work back with outcome %s, so lc done %s %s needs --note giving the "
            "reason: the step that receives the rework reads it. A gate with a PR takes its "
            "change request as a PR comment with /lc at the start of a line instead. "
            "Nothing was stored."
            % (step_id, t.stage, outcome, step_id, outcome)
        )
