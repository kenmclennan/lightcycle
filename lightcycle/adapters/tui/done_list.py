from dataclasses import dataclass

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
        children_by_item = store.children_of_many(stale_ids)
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
