from lightcycle.application.flow.engine_steps import (
    HELD_COMMENT_ORIGIN_LABEL,
    OVERTAKEN_COMMENTS_ORIGIN_LABEL,
    RETRO_ORIGIN_LABEL,
    SCHEDULE_ORIGIN_LABEL,
    SUMMARY_ORIGIN_LABEL,
)

AUTOMATION_LABELS = frozenset({
    SUMMARY_ORIGIN_LABEL, RETRO_ORIGIN_LABEL, HELD_COMMENT_ORIGIN_LABEL, SCHEDULE_ORIGIN_LABEL,
    OVERTAKEN_COMMENTS_ORIGIN_LABEL,
})


def automation_item_ids(store, items):
    labels = store.labels_of_many([i.id for i in items])
    return {item_id for item_id, found in labels.items() if AUTOMATION_LABELS.intersection(found)}
