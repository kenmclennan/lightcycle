from dataclasses import dataclass
from typing import Dict, Optional

from lightcycle.application.workflows.bundle_check import undeclared_target_message
from lightcycle.domain.contracts import FlowContracts
from lightcycle.domain.flow import Flow


@dataclass(frozen=True)
class FlowCheckInput:
    workflow: Optional[str] = None


@dataclass(frozen=True)
class FlowCheckResponse:
    owner: Dict[str, str]
    routes: Dict[str, Dict[str, str]]
    analysis: dict
    hooks: Dict[str, list]


class FlowCheckUseCase:
    def __init__(self, flow):
        self._flow = flow

    def execute(self, input: FlowCheckInput) -> FlowCheckResponse:
        role_metas = self._flow.role_metas(input.workflow)
        graph = self._flow.load_graph(input.workflow)
        flow = Flow.from_graph(graph, role_metas)
        steps = flow.steps()
        owner = {s: flow.step_def(s).owner for s in steps}
        routes = {
            s: {
                o: transition.to_stage
                for o in sorted(flow.step_def(s).routes.keys())
                if (transition := flow.next(s, o)) is not None
            }
            for s in steps
        }
        return FlowCheckResponse(
            owner=owner,
            routes=routes,
            analysis=FlowContracts(flow, graph, role_metas).as_dict(),
            hooks=flow.hooks(),
        )


class CompositionLines:
    def __init__(self, analysis: dict, workflow_name: str):
        self._an = analysis
        self._workflow_name = workflow_name

    def missing_lines(self) -> list:
        return [
            "composition: step '%s' needs %s, not guaranteed upstream" % (s, ", ".join(miss))
            for s, miss in sorted(self._an["missing"].items())
        ]

    def rule_lines(self) -> list:
        an = self._an
        name = self._workflow_name
        lines = []
        if an["phase_gaps"]:
            lines.append("phase: stages missing a phase: %s" % ", ".join(an["phase_gaps"]))
        if an["unknown_phases"]:
            lines.append(
                "phase: phase declared for a non-owned stage (only owned stages carry a phase; "
                "fileless terminals do not): %s" % ", ".join(an["unknown_phases"])
            )
        for phase, workspaces in sorted(an["phase_conflicts"].items()):
            lines.append("phase: phase '%s' spans workspaces: %s" % (phase, ", ".join(workspaces)))
        for hook, gate, gate_phase, target, target_phase in an["hook_phase_mismatches"]:
            lines.append(
                "phase: %s on '%s' (phase '%s') targets '%s' in a different phase ('%s')"
                % (hook, gate, gate_phase, target, target_phase)
            )
        for hook, gate, target in an["unresolved_hook_targets"]:
            lines.append("%s on '%s' targets '%s', which resolves to nothing" % (hook, gate, target))
        for frm, outcome, target in an["undeclared_edge_targets"]:
            lines.append(undeclared_target_message(frm, outcome, target))
        if an["unknown_display"]:
            lines.append(
                "display phrase declared for a stage this bundle does not reference: %s"
                % ", ".join(an["unknown_display"])
            )
        if an["unknown_pass_ends"]:
            lines.append(
                "pass-end: declared for a stage this bundle does not reference: %s"
                % ", ".join(an["unknown_pass_ends"])
            )
        if an["unreachable_pass_ends"]:
            lines.append(
                "pass-end: names an outcome the stage cannot emit (no such edge): %s"
                % ", ".join(an["unreachable_pass_ends"])
            )
        for hook, gate, got, want in an["malformed_hook_occurrences"]:
            lines.append("step '%s': %s has %d token(s), needs at least %d" % (gate, hook, got, want))
        for line, hook in an["unknown_hooks"]:
            lines.append(FlowContracts.unknown_hook_message(name, line, hook))
        for line, text in an["unknown_headings"]:
            lines.append(FlowContracts.unknown_heading_message(name, line, text))
        for line, key in an["unknown_front_matter_keys"]:
            lines.append(FlowContracts.unknown_front_matter_key_message(name, line, key))
        for line, text in an["colonless_keys"]:
            lines.append(FlowContracts.colonless_key_message(name, line, text))
        for stage, outcome, message in an["feedback_route_problems"]:
            lines.append("step '%s': pr_feedback_route '%s': %s" % (stage, outcome, message))
        for stage, message in (
                an["presents_problems"] + an["detail_problems"] + an["disposition_problems"]):
            lines.append("step '%s': %s" % (stage, message))
        for stage, message in an["run_count_problems"]:
            lines.append("run-count: '%s': %s" % (stage, message))
        for step, message in an["principal_output_problems"]:
            if message.startswith("phase "):
                lines.append(message)
            else:
                lines.append("step '%s': %s" % (step, message))
        for outcome, message in an["disposition_value_problems"]:
            lines.append("outcome '%s': %s" % (outcome, message))
        return lines
