import datetime
from dataclasses import dataclass
from typing import Optional

from lightcycle.application.flow.engine_steps import (
    HELD_COMMENT_ORIGIN_LABEL,
    OVERTAKEN_COMMENTS_ORIGIN_LABEL,
    RETRO_ORIGIN_LABEL,
    SCHEDULE_ORIGIN_LABEL,
    SUMMARY_ORIGIN_LABEL,
)
from lightcycle.application.work.item_partition import is_closed_item
from lightcycle.domain.work import ItemCost, item_cost, parse_timestamp

AUTOMATION_LABELS = frozenset({
    SUMMARY_ORIGIN_LABEL, RETRO_ORIGIN_LABEL, HELD_COMMENT_ORIGIN_LABEL, SCHEDULE_ORIGIN_LABEL,
    OVERTAKEN_COMMENTS_ORIGIN_LABEL,
})


def automation_item_ids(store, items):
    labels = store.labels_of_many([i.id for i in items])
    return {item_id for item_id, found in labels.items() if AUTOMATION_LABELS.intersection(found)}


@dataclass(frozen=True)
class AutomationInput:
    day: Optional[datetime.date] = None


@dataclass(frozen=True)
class AutomationTotal:
    count: int
    spend: ItemCost


def _closed_on(item, day):
    if day is None:
        return True
    parsed = parse_timestamp(item.closed_at)
    return parsed is not None and parsed.date() == day


class AutomationUseCase:
    def __init__(self, store):
        self._store = store

    def execute(self, input: AutomationInput) -> AutomationTotal:
        closed = [
            i for i in self._store.all_items_including_done()
            if is_closed_item(i) and _closed_on(i, input.day)
        ]
        ids = automation_item_ids(self._store, closed)
        items = [i for i in closed if i.id in ids]
        by_item = self._store.children_of_many([i.id for i in items])
        children = [s for i in items for s in by_item[i.id]]
        return AutomationTotal(count=len(items), spend=item_cost(children))
