from lightcycle.application.services.flow import FlowService
from lightcycle.domain.work import State
from lightcycle.domain.workflows.identity import parse_pin


class ClosedItemFlowService(FlowService):
    def workflow_for(self, node):
        item_id = self._item_id(node)
        stage = node.stage if getattr(node, "type", None) == "step" else None
        if (item_id, stage) not in self._fallback_cache:
            self._fallback_cache[(item_id, stage)] = self._readable_workflow(node, item_id, stage)
        return self._fallback_cache[(item_id, stage)]

    def step_skill(self, node):
        stored = super().workflow_for(node)
        if stored is None or not self._loads(stored):
            return None
        return super().step_skill(node)

    def _readable_workflow(self, node, item_id, stage):
        stored = super().workflow_for(node)
        if self._workflow_source is None or not stored or parse_pin(stored) is None:
            return stored
        if self._loads(stored) or self._store.get_item(item_id).state != State.DONE:
            return stored
        return self._installed(stored, stage) or stored

    def _installed(self, stored, stage):
        origin, name, _sha = parse_pin(stored)
        try:
            installed = self.resolve_selection("%s/%s" % (origin, name))
            flow = self.load_flow(installed)
        except ValueError:
            return None
        if stage and not flow.declared(stage):
            return None
        return installed
