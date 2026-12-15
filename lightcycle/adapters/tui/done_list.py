from dataclasses import dataclass
from typing import Any

from lightcycle.application.work.done import DoneInput, DoneUseCase
from lightcycle.adapters.tui.hub import _item_cost_text, _item_wall_active
from lightcycle.application.work.project_of import short_project_label, short_repo_label
from lightcycle.render import format_wall_and_active


@dataclass(frozen=True)
class DoneRow:
    id: str
    project: str
    repo: str
    title: str
    cost: str
    time: str


def _cost_and_time_text(children, history_of, item, cache, now):
    cached = cache.get(item.id)
    if cached is not None and cached[0] == item.closed_at:
        return cached[1], cached[2]
    cost_text = _item_cost_text(children)
    wall_active = _item_wall_active(history_of, item, children, now)
    time_text = format_wall_and_active(*wall_active) if wall_active is not None else ""
    cache[item.id] = (item.closed_at, cost_text, time_text)
    return cost_text, time_text


def build_done_rows(store, human_node_rows, now, cache):
    rows = []
    stale_ids = [
        r.step.id for r in human_node_rows
        if cache.get(r.step.id) is None or cache[r.step.id][0] != r.step.closed_at
    ]
    children_by_item = {}
    history_by_step = {}
    if stale_ids:
        children_by_item = store.step_usages_of_many(stale_ids)
        history_by_step = store.history_of_many(
            [s.id for steps in children_by_item.values() for s in steps]
        )
    for r in human_node_rows:
        cost_text, time_text = _cost_and_time_text(
            children_by_item.get(r.step.id, []), lambda tid: history_by_step[tid], r.step, cache, now,
        )
        rows.append(DoneRow(
            id=r.step.id, project=short_project_label(r.project),
            repo=short_repo_label(r.repo), title=r.step.title,
            cost=cost_text, time=time_text,
        ))
    return rows


@dataclass(frozen=True)
class DoneLoadRequest:
    project: Any
    text: Any
    day_filter: Any
    category: str
    now: Any
    cache: dict

    @property
    def key(self):
        return (self.project, self.category, self.text, self.day_filter, self.now.date())


@dataclass(frozen=True)
class DoneLoadResult:
    request_key: tuple
    signature: tuple
    rows: list
    total: int
    filtered_count: int
    counts: Any
    day_counts: list


class DoneLoad:
    def __init__(self, store):
        self._store = store

    def execute(self, request):
        signature = self._store.closed_items_signature()
        use_case = DoneUseCase(self._store)
        response = use_case.execute(DoneInput(
            project=request.project, text=request.text, day_filter=request.day_filter,
            category=request.category,
        ))
        counts = use_case.counts()
        category_counts = use_case.counts(request.category)
        day_counts = use_case.day_counts(request.project, request.category)
        rows = build_done_rows(self._store, response.rows, request.now, request.cache)
        return DoneLoadResult(
            request_key=request.key, signature=signature, rows=rows,
            total=category_counts.total, filtered_count=len(rows),
            counts=counts, day_counts=day_counts,
        )
