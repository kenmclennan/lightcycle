from dataclasses import dataclass, replace

from lightcycle.adapters.tui.design_system import (
    DEPENDENCY_BLOCKED_EXTRA_GLYPH, HUMAN_STEP_GLYPH, STATE_GLYPHS,
)
from lightcycle.adapters.tui.hub import _item_cost_text
from lightcycle.application.flow.engine_steps import engine_display_of
from lightcycle.application.work.behind_reason import behind_reason
from lightcycle.application.work.gate_hold import GateHold
from lightcycle.application.work.priority_rows import select_priority_rows
from lightcycle.application.work.project_of import project_of, short_project_label
from lightcycle.domain.work import is_human_step, item_active_seconds, row_bucket
from lightcycle.domain.work.run_count import RunCount
from lightcycle.render import format_elapsed


@dataclass(frozen=True)
class PriorityRow:
    id: str
    step_id: str
    group: str
    icon: str
    icon_colour: str
    dependency_icon: str
    project: str
    title: str
    step: str
    step_colour: str
    cost: str
    time: str
    run_line: str = ""


class RunLine:
    SUFFIXES = {1: "st", 2: "nd", 3: "rd"}

    @classmethod
    def of(cls, number):
        if number < 2:
            return ""
        suffix = "th" if 11 <= number % 100 <= 13 else cls.SUFFIXES.get(number % 10, "th")
        return "%d%s pass" % (number, suffix)


def _project(store, node):
    owning_id = getattr(node, "item", None) or node.id
    return short_project_label(project_of(store, owning_id))


def _resolved_step(node, flow):
    if not node.stage:
        return ""
    phrase = flow.step_def(node.stage).display or engine_display_of(node.stage)
    return phrase if phrase else node.stage


def _attention_row(store, node, flow):
    escalation = row_bucket(node, flow, True) == "escalation"
    glyph = STATE_GLYPHS["escalation"] if escalation else STATE_GLYPHS["gate"]
    step = _resolved_step(node, flow)
    behind = not escalation and behind_reason(store, node.id) is not None
    held = None if escalation else GateHold(store).note_of(node.id)
    return PriorityRow(
        id=node.id,
        step_id=node.id,
        group="attention",
        icon=glyph.glyph,
        icon_colour=glyph.colour,
        dependency_icon="",
        project=_project(store, node),
        title="",
        step=(
            "stuck · %s" % step if escalation
            else "held · %s" % held if held
            else "behind · %s" % step if behind else step
        ),
        step_colour="amber",
        cost="",
        time="",
    )


def _active_row(store, node, flow):
    glyph = STATE_GLYPHS["active"]
    return PriorityRow(
        id=node.id,
        step_id=node.id,
        group="active",
        icon=glyph.glyph,
        icon_colour=glyph.colour,
        dependency_icon="",
        project=_project(store, node),
        title="",
        step=_resolved_step(node, flow),
        step_colour="dim",
        cost="",
        time="",
    )


def _queued_row(store, node, flow):
    glyph = HUMAN_STEP_GLYPH if is_human_step(node) else STATE_GLYPHS["queued"]
    if node.blocked_by:
        blocker_id = sorted(node.blocked_by)[0]
        return PriorityRow(
            id=node.id,
            step_id=node.id,
            group="queued",
            icon=glyph.glyph,
            icon_colour=glyph.colour,
            dependency_icon=DEPENDENCY_BLOCKED_EXTRA_GLYPH.glyph,
            project=_project(store, node),
            title="",
            step="blocked · %s" % blocker_id,
            step_colour="dim",
            cost="",
            time="",
        )
    return PriorityRow(
        id=node.id,
        step_id=node.id,
        group="queued",
        icon=glyph.glyph,
        icon_colour=glyph.colour,
        dependency_icon="",
        project=_project(store, node),
        title="",
        step=_resolved_step(node, flow),
        step_colour="dim",
        cost="",
        time="",
    )


def _rolled_up_time_text(children):
    total = item_active_seconds(children)
    return format_elapsed(total) if total > 0 else ""


def _row_for(store, row_builder, selected, runs_by_item):
    row = row_builder(store, selected.node, selected.flow)
    children = store.children(selected.owning_node.id)
    runs = runs_by_item.get(selected.owning_node.id, [])
    number = RunCount(selected.node, selected.flow, children, runs).number()
    return replace(
        row, run_line=RunLine.of(number), id=selected.owning_node.id, title=selected.owning_node.title,
        cost=_item_cost_text(children),
        time=_rolled_up_time_text(children),
    )


def build_priority_rows(store, lanes, flow_service, pool_running):
    selection = select_priority_rows(store, lanes, flow_service, pool_running)
    return build_priority_rows_from_selection(store, selection)


def build_priority_rows_from_selection(store, selection):
    selected = selection.attention + selection.active + selection.queued
    runs = store.runs_of_many([s.owning_node.id for s in selected])
    return (
        [_row_for(store, _attention_row, s, runs) for s in selection.attention],
        [_row_for(store, _active_row, s, runs) for s in selection.active],
        [_row_for(store, _queued_row, s, runs) for s in selection.queued],
    )


def assemble_rows(attention_rows, active_rows, queued_rows):
    return attention_rows + active_rows + queued_rows
