import difflib
import re

from lightcycle.domain.contracts.step_contract import StepContract
from lightcycle.domain.flow.graph import HEADINGS
from lightcycle.domain.workflows.front_matter_keys import WORKFLOW_KEYS
from lightcycle.domain.flow.hooks import (
    HOOK_MIN_ARITY, PR_CLOSE, PR_FEEDBACK, PR_FEEDBACK_ROUTE, PR_MERGE, RETIRED_HOOKS,
    cap_target_occurrences,
)
from lightcycle.domain.work.detail import (
    EXECUTION_FIELDS,
    IN_PREFIX,
    OUT_PREFIX,
    RESERVED_INPUT_NAMES,
    detail_shape_problem,
    kind_of,
    parse_detail,
)
from lightcycle.domain.work.step_focus import parse_presents, presents_artifact


_PRINCIPAL_OUTPUT = re.compile(r"^[a-z0-9-]+$")


class FlowContracts:
    _DISPOSITIONS = ("completed", "abandoned")

    def __init__(self, flow, graph, step_metas):
        self._flow = flow
        self._graph = graph
        self._steps = flow.steps()
        self._contract = {
            s: StepContract.from_meta(step_metas.get(graph.file_for(s))) for s in self._steps
        }
        self._provided = set(graph.requires) | set(graph.provides)
        self._metas = {s: step_metas.get(graph.file_for(s)) or {} for s in self._steps}

    def _required(self):
        return {s: self._contract[s].required_inputs() for s in self._steps}

    def _produced(self):
        return {s: self._contract[s].required_outputs() for s in self._steps}

    def entries(self):
        req = self._required()
        return [s for s in self._steps if req[s] <= self._provided]

    def _guaranteed(self):
        prod, entries = self._produced(), set(self.entries())
        universe = set().union(self._provided, *prod.values()) if self._steps else set()
        incoming = {s: [] for s in self._steps}
        for src in self._steps:
            for nxt in self._flow.step_def(src).routes.values():
                if not nxt:
                    continue
                if nxt in incoming:
                    incoming[nxt].append(src)
        ga = {s: set(universe) for s in self._steps}
        for _ in range(len(self._steps) + 2):
            for s in self._steps:
                ctxs = []
                if s in entries:
                    ctxs.append(set(self._provided))
                for src in incoming[s]:
                    ctxs.append(ga[src] | prod[src])
                ga[s] = set(universe) if not ctxs else set.intersection(*ctxs)
        return ga

    def _reachable(self):
        reach, stack = set(), list(self.entries())
        while stack:
            s = stack.pop()
            if s in reach:
                continue
            reach.add(s)
            stack += [
                n for n in self._flow.step_def(s).routes.values()
                if n and self._flow.step_def(n).owner
            ]
        return reach

    def unreachable(self):
        reach = self._reachable()
        return [s for s in self._steps if s not in reach]

    def missing(self):
        req, ga, reach = self._required(), self._guaranteed(), self._reachable()
        return {s: sorted(req[s] - ga[s]) for s in self._steps if s in reach and req[s] - ga[s]}

    def terminals(self):
        targets = set()
        for s in self._steps:
            targets.update(t for t in self._flow.step_def(s).routes.values() if t)
        return sorted(t for t in targets if not self._flow.step_def(t).owner)

    def _source_stages(self):
        g = self._graph
        stages = set(g.edges) | set(g.nodes) | set(g.signals)
        if g.entry:
            stages.add(g.entry)
        for occs in g.hooks.values():
            for occ in occs:
                if occ:
                    stages.add(occ[0])
        return stages

    def unresolved_steps(self):
        return sorted(s for s in self._source_stages() if not self._flow.step_def(s).owner)

    def phase_gaps(self):
        if not self._graph.phases:
            return []
        return sorted(s for s in self._steps if self._flow.step_def(s).phase is None)

    def unknown_phases(self):
        return sorted(s for s in self._graph.phases if not self._flow.step_def(s).owner)

    def undeclared_edge_targets(self):
        g = self._graph
        declared = set(g.edges) | set(g.nodes) | set(g.display) | set(g.phases)
        if g.entry:
            declared.add(g.entry)
        declared.update(self._flow.steps())
        undeclared = []
        for frm, outcomes in g.edges.items():
            for outcome, target in outcomes.items():
                if target and target not in declared:
                    undeclared.append((frm, outcome, target))
        return sorted(undeclared)

    def unknown_display(self):
        known = set(self._steps) | set(self.terminals())
        return sorted(s for s in self._graph.display if s not in known)

    def unknown_pass_ends(self):
        known = set(self._steps) | set(self.terminals())
        return sorted(
            "%s %s" % (stage, outcome)
            for stage, outcome in self._graph.pass_ends
            if stage not in known
        )

    def unreachable_pass_ends(self):
        return sorted(
            "%s %s" % (stage, outcome)
            for stage, outcome in self._graph.pass_ends
            if stage in set(self._steps) | set(self.terminals())
            and outcome not in (self._graph.edges.get(stage) or {})
        )

    def run_count_problems(self):
        owned = set(self._flow.steps())
        problems = []
        for stage, (counted, outcome) in self._graph.run_counts.items():
            if stage not in owned:
                problems.append((stage, "stage is not one this workflow runs"))
            if counted not in owned:
                problems.append(
                    (stage, "counted stage '%s' is not one this workflow runs" % counted))
            elif outcome not in (self._graph.edges.get(counted) or {}):
                problems.append(
                    (stage, "counted stage '%s' declares no outcome '%s'" % (counted, outcome)))
        return sorted(problems)

    def phase_conflicts(self):
        groups = {}
        for stage, phase in self._graph.phases.items():
            if not self._flow.step_def(stage).owner:
                continue
            groups.setdefault(phase, set()).add(self._flow.workspace_of(stage))
        return {p: sorted(ws) for p, ws in groups.items() if len(ws) > 1}

    def _collect_hook_phase_mismatch(self, mismatches, hook, occ, target_index):
        if len(occ) < HOOK_MIN_ARITY[hook]:
            return
        gate, target = occ[0], occ[target_index]
        if not self._flow.step_def(target).owner:
            return
        gate_phase = self._flow.step_def(gate).phase
        target_phase = self._flow.step_def(target).phase
        if gate_phase and target_phase and gate_phase != target_phase:
            mismatches.append((hook, gate, gate_phase, target, target_phase))

    def hook_phase_mismatches(self):
        mismatches = []
        for occ in self._graph.hook_occurrences(PR_FEEDBACK):
            self._collect_hook_phase_mismatch(mismatches, PR_FEEDBACK, occ, 1)
        for hook, occ, target_index in cap_target_occurrences(self._graph):
            self._collect_hook_phase_mismatch(mismatches, hook, occ, target_index)
        return sorted(mismatches)

    def _collect_unresolved_hook_target(self, unresolved, hook, occ, target_index, known):
        if len(occ) < HOOK_MIN_ARITY[hook]:
            return
        gate, target = occ[0], occ[target_index]
        if target not in known:
            unresolved.append((hook, gate, target))

    def unresolved_hook_targets(self):
        unresolved = []
        owned = set(self._steps)
        known = owned | set(self.terminals())
        for occ in self._graph.hook_occurrences(PR_FEEDBACK):
            self._collect_unresolved_hook_target(unresolved, PR_FEEDBACK, occ, 1, owned)
        for hook, occ, target_index in cap_target_occurrences(self._graph):
            self._collect_unresolved_hook_target(unresolved, hook, occ, target_index, known)
        return sorted(unresolved)

    def feedback_route_problems(self):
        graph = self._graph
        gates_of = {}
        for occ in graph.hook_occurrences(PR_FEEDBACK):
            if len(occ) >= HOOK_MIN_ARITY[PR_FEEDBACK]:
                gates_of.setdefault(occ[1], []).append(occ[0])
        problems = []
        for occ in graph.hook_occurrences(PR_FEEDBACK_ROUTE):
            if len(occ) < HOOK_MIN_ARITY[PR_FEEDBACK_ROUTE]:
                continue
            stage, outcome, watched = occ[0], occ[1], occ[2]
            gates = gates_of.get(stage, [])
            if not gates:
                problems.append((
                    stage, outcome,
                    "%s is not the feedback step of any pr_feedback hook, so it watches no gate"
                    % stage))
            if outcome not in (graph.edges.get(stage) or {}):
                problems.append((
                    stage, outcome, "%s is not an outcome of %s (no edges: line)" % (outcome, stage)))
            for gate in gates:
                gate_edges = graph.edges.get(gate) or {}
                if watched not in gate_edges:
                    problems.append((
                        stage, outcome,
                        "%s does not accept the outcome %s that %s would close it with"
                        % (gate, watched, outcome)))
                elif not gate_edges[watched]:
                    problems.append((
                        stage, outcome,
                        "%s routes %s to no next step, so the routed close would leave "
                        "nothing to work on" % (gate, watched)))
                elif graph.ends_pass(gate, watched):
                    problems.append((
                        stage, outcome,
                        "%s %s ends the pass, which a routed close cannot undo" % (gate, watched)))
        return sorted(problems)

    def malformed_hook_occurrences(self):
        malformed = []
        for hook, min_len in HOOK_MIN_ARITY.items():
            for occ in self._graph.hook_occurrences(hook):
                if occ and len(occ) < min_len:
                    malformed.append((hook, occ[0], len(occ), min_len))
        return sorted(malformed)

    def unknown_hooks(self):
        return [
            [line, name] for line, name in self._graph.hook_lines
            if name not in HOOK_MIN_ARITY and name not in RETIRED_HOOKS
        ]

    def unknown_headings(self):
        return [[line, text] for line, text in self._graph.heading_lines]

    def unknown_front_matter_keys(self):
        return [[line, key] for line, key in self._graph.front_matter_key_lines]

    def colonless_keys(self):
        return [[line, text] for line, text in self._graph.colonless_key_lines]

    @staticmethod
    def colonless_key_message(workflow, line, text):
        word, _, rest = text.partition(" ")
        fix = ("%s: %s" % (word, rest.strip())).strip()
        return "workflows/%s.md line %d: '%s' has no colon (did you mean `%s`?)" % (
            workflow, line, text, fix)

    @staticmethod
    def unknown_front_matter_key_message(workflow, line, key):
        message = "workflows/%s.md line %d: unknown front-matter key '%s'" % (workflow, line, key)
        close = difflib.get_close_matches(key, WORKFLOW_KEYS, n=1)
        if close:
            message += " (did you mean '%s:'?)" % close[0]
        return message

    @staticmethod
    def unknown_heading_message(workflow, line, text):
        message = "workflows/%s.md line %d: unknown section heading '%s'" % (workflow, line, text)
        bare = text[:-1] if text.endswith(":") else text
        if bare.lower() in HEADINGS:
            message += " (did you mean '%s:'?)" % bare.lower()
        return message

    @staticmethod
    def unknown_hook_message(workflow, line, hook):
        return "workflows/%s.md line %d: unknown hook '%s'" % (workflow, line, hook)

    def presents_problems(self):
        produced = set()
        for stage in self._steps:
            produced.update(self._contract[stage].produced_types())
        problems = []
        for stage in self._steps:
            step_def = self._flow.step_def(stage)
            value = step_def.presents
            if value is None:
                continue
            if step_def.detail:
                if step_def.owner != "human":
                    problems.append(
                        (stage, "presents is only for human steps, but this step is not one"))
                elif str(value).strip() not in step_def.detail:
                    problems.append((
                        stage,
                        "presents %r is not in the step's detail list" % str(value).strip()))
                elif str(value).strip() == "report":
                    problems.append((
                        stage,
                        "presents 'report' is this gate's own closing report, null while the "
                        "gate is open; present in:report for the previous step's report"))
                continue
            if step_def.owner != "human":
                problems.append((stage, "presents is only for human steps, but this step is not one"))
            elif parse_presents(value) is None:
                problems.append((
                    stage,
                    "presents %r is not one of: pr, description, artifact:<name>" % value))
            elif presents_artifact(value) not in produced | {None}:
                problems.append((
                    stage,
                    "presents %r names an artifact no step in the workflow produces" % value))
        return sorted(problems)

    def disposition_problems(self):
        problems = []
        hooked = set()
        for stage in self._flow.merge_stages():
            step_def = self._flow.step_def(stage)
            for hook, outcome in ((PR_MERGE, step_def.pr_merge), (PR_CLOSE, step_def.pr_close)):
                if (
                    outcome
                    and self._flow.closes_item(stage, outcome)
                    and self._flow.disposition_for(outcome) is None
                ):
                    hooked.add((stage, outcome))
                    problems.append((stage, (
                        "%s outcome '%s' closes the item but declares no disposition; "
                        "add '%s completed' or '%s abandoned' under disposition:"
                        % (hook, outcome, outcome, outcome))))
        for stage in self._steps:
            for outcome in self._flow.step_def(stage).routes:
                if (
                    (stage, outcome) not in hooked
                    and self._flow.next(stage, outcome) is None
                    and self._flow.disposition_for(outcome) is None
                ):
                    problems.append((stage, (
                        "edge outcome '%s' can close the item but declares no disposition; "
                        "add '%s completed' or '%s abandoned' under disposition:"
                        % (outcome, outcome, outcome))))
        return sorted(problems)

    def disposition_value_problems(self):
        return sorted(
            (outcome, "disposition %r is not one of: %s" % (value, ", ".join(self._DISPOSITIONS)))
            for outcome, value in self._graph.disposition.items()
            if value not in self._DISPOSITIONS
        )

    def principal_output_problems(self):
        declared = {
            s: self._flow.step_def(s).principal_output for s in self._steps
            if self._flow.step_def(s).principal_output is not None}
        problems = []
        for stage, value in declared.items():
            if not _PRINCIPAL_OUTPUT.match(value):
                problems.append((
                    stage, "principal-output %r must match [a-z0-9-]+" % value))
        phases = {}
        for stage in self._steps:
            phase = self._flow.step_def(stage).phase
            if phase is not None:
                phases.setdefault(phase, []).append(stage)
        for phase, stages in sorted(phases.items()):
            carriers = sorted(
                s for s in stages if "pr" in self._contract[s].produced_types())
            if not carriers:
                continue
            values = {s: declared[s] for s in sorted(stages) if s in declared}
            if not values:
                problems.append((phase, (
                    "phase %r carries a PR (stage %s produces pr) but none of its stages "
                    "declares principal-output; stages: %s"
                    % (phase, carriers[0], ", ".join(sorted(stages))))))
            elif len(set(values.values())) > 1:
                problems.append((phase, (
                    "phase %r stages disagree on principal-output: %s"
                    % (phase, ", ".join("%s: %s" % kv for kv in values.items())))))
        return sorted(problems)

    def detail_problems(self):
        produced_anywhere = set()
        for stage in self._steps:
            produced_anywhere.update(self._contract[stage].produced_types())
        problems = []
        for stage in self._steps:
            raw = self._metas[stage].get("detail")
            if raw is None:
                continue
            shape = detail_shape_problem(raw)
            if shape is not None:
                problems.append((stage, shape))
                continue
            own_produces = set(self._contract[stage].produced_types())
            own_accepts = {r.type for r in self._contract[stage].accepts}
            for name in parse_detail(raw):
                kind = kind_of(name)
                if kind == "output":
                    wanted = name[len(OUT_PREFIX):]
                    if wanted not in own_produces:
                        problems.append((
                            stage, "detail %r is not in the step's own produces" % name))
                elif kind == "input":
                    wanted = name[len(IN_PREFIX):]
                    if (
                        wanted not in own_accepts
                        and wanted not in produced_anywhere
                        and wanted not in RESERVED_INPUT_NAMES
                    ):
                        problems.append((
                            stage,
                            "detail %r names an input the step does not accept and no step "
                            "in the workflow produces" % name))
                elif name not in EXECUTION_FIELDS:
                    problems.append((stage, "detail %r is not a known name" % name))
        return sorted(problems)

    def ok(self):
        return (
            not self.missing()
            and not self.phase_gaps() and not self.unknown_phases() and not self.phase_conflicts()
            and not self.unknown_display()
            and not self.undeclared_edge_targets()
            and not self.unknown_pass_ends() and not self.unreachable_pass_ends()
            and not self.hook_phase_mismatches()
            and not self.unresolved_hook_targets()
            and not self.malformed_hook_occurrences()
            and not self.unknown_hooks()
            and not self.unknown_headings()
            and not self.unknown_front_matter_keys()
            and not self.colonless_keys()
            and not self.feedback_route_problems()
            and not self.presents_problems()
            and not self.detail_problems()
            and not self.principal_output_problems()
            and not self.disposition_problems()
            and not self.disposition_value_problems()
            and not self.run_count_problems()
        )

    def as_dict(self):
        return {
            "steps": self._steps,
            "provided": sorted(self._provided),
            "req": self._required(),
            "opt": {s: self._contract[s].optional_inputs() for s in self._steps},
            "prod": self._produced(),
            "entries": self.entries(),
            "unreachable": self.unreachable(),
            "missing": self.missing(),
            "terminals": self.terminals(),
            "phase_gaps": self.phase_gaps(),
            "unknown_phases": self.unknown_phases(),
            "phase_conflicts": self.phase_conflicts(),
            "unknown_display": self.unknown_display(),
            "undeclared_edge_targets": self.undeclared_edge_targets(),
            "unknown_pass_ends": self.unknown_pass_ends(),
            "unreachable_pass_ends": self.unreachable_pass_ends(),
            "hook_phase_mismatches": self.hook_phase_mismatches(),
            "unresolved_hook_targets": self.unresolved_hook_targets(),
            "malformed_hook_occurrences": self.malformed_hook_occurrences(),
            "feedback_route_problems": self.feedback_route_problems(),
            "unknown_hooks": self.unknown_hooks(),
            "unknown_headings": self.unknown_headings(),
            "unknown_front_matter_keys": self.unknown_front_matter_keys(),
            "colonless_keys": self.colonless_keys(),
            "presents_problems": self.presents_problems(),
            "detail_problems": self.detail_problems(),
            "principal_output_problems": self.principal_output_problems(),
            "disposition_problems": self.disposition_problems(),
            "disposition_value_problems": self.disposition_value_problems(),
            "run_count_problems": self.run_count_problems(),
            "ok": self.ok(),
        }
