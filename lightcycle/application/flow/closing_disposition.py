def closing_disposition(store, flow, item, outcome):
    declared = None
    if store.item_workflow(item.id):
        declared = flow.flow_for(item).disposition_for(outcome)
    return declared or "completed"
