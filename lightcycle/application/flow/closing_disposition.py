from lightcycle.application.flow.engine_steps import ENGINE_STEP_DISPOSITIONS, engine_outcomes_for_node


def closing_disposition(store, flow, item, step, outcome):
    declared = None
    if store.item_workflow(item.id):
        declared = flow.flow_for(item).disposition_for(outcome)
    if declared is None and engine_outcomes_for_node(store, step) is not None:
        declared = ENGINE_STEP_DISPOSITIONS.get(step.stage, {}).get(outcome)
    return declared or "completed"
