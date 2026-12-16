import lightcycle.frontmatter as frontmatter
from lightcycle.application.workflows.prompt_check import (
    check_prompt_commands,
    check_step_outcomes,
)
from lightcycle.domain.contracts import FlowContracts
from lightcycle.domain.flow import Flow
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.workflows.includes import IncludeGraph
from lightcycle.domain.workflows.lifecycle import parse_lifecycle
from lightcycle.domain.workflows.step_config import step_config_problems
from lightcycle.domain.workflows.step_structure import IncludeLayout, check_step_structure


class NumberedBody:
    def __init__(self, text):
        _, body = frontmatter.split_frontmatter(text)
        if body and body != text:
            body = "\n" * (len(text.splitlines()) - len(body.split("\n"))) + body
        self.text = body


def _step_texts(bundle):
    texts = {}
    for role, text in bundle.steps.items():
        body = NumberedBody(text).text
        if body:
            texts["steps/%s.md" % role] = body
    return texts


class BundleIncludes:
    def __init__(self, bundle, engine_fragments):
        self._origin = bundle.fragments
        sources = {**engine_fragments, **bundle.fragments}
        self._bodies = {name: NumberedBody(text).text for name, text in sources.items()}
        self._graph = IncludeGraph(_step_texts(bundle), self._bodies)

    def _key(self, name):
        key = "fragments/%s.md" % name
        return key if name in self._origin else "engine %s" % key

    def texts(self):
        return {
            self._key(name): self._bodies[name] for name in self._graph.steps_reaching()
        }

    def stages(self, step_stages):
        return {
            self._key(name): [stage for step in steps for stage in step_stages.get(step, [])]
            for name, steps in self._graph.steps_reaching().items()
        }

    def problems(self):
        problems = {}
        for broken in self._graph.broken():
            problems.setdefault(self._key(broken.fragment), []).append(
                broken.message(self._bodies))
        for name in self._graph.steps_reaching():
            layout = IncludeLayout(self._bodies[name].splitlines()).problems()
            if layout:
                key = self._key(name)
                problems[key] = sorted(
                    problems.get(key, []) + layout, key=IncludeLayout.line_of)
        return problems


def _step_metas(bundle):
    step_metas = {}
    for role, text in bundle.steps.items():
        meta, _ = frontmatter.split_frontmatter(text)
        step_metas[role] = meta
    return step_metas


def _declared_outcomes(bundle):
    step_metas = _step_metas(bundle)
    declared = {}
    for name, text in sorted(bundle.workflows.items()):
        try:
            graph = parse_graph(text)
        except ValueError:
            continue
        flow = Flow.from_graph(graph, step_metas)
        for stage in flow.steps():
            routes = flow.step_def(stage).routes
            if routes:
                declared.setdefault("steps/%s.md" % graph.file_for(stage), []).append(
                    ("%s/%s" % (name, stage), sorted(routes)))
    return declared


def check_prompts(bundle, engine_fragments, cli_surface, json_keys):
    includes = BundleIncludes(bundle, engine_fragments)
    declared = _declared_outcomes(bundle)
    texts = {**_step_texts(bundle), **includes.texts()}
    return merge_problems(
        check_prompt_commands(texts, cli_surface, json_keys),
        check_step_outcomes(texts, {**declared, **includes.stages(declared)}),
    )


def check_step_structure_for(bundle, engine_fragments):
    return merge_problems(
        check_step_structure(
            _step_texts(bundle), set(engine_fragments) | set(bundle.fragments)),
        BundleIncludes(bundle, engine_fragments).problems(),
    )


def merge_problems(*problem_maps):
    merged = {}
    for problems in problem_maps:
        for step, messages in problems.items():
            merged.setdefault(step, []).extend(messages)
    return merged


def undeclared_target_message(frm, outcome, target):
    message = "edge '%s %s %s' targets '%s', which is not a declared stage" % (
        frm, outcome, target, target)
    if target == "primary":
        message += (
            "; 'primary' belongs in the fourth column, and a terminal edge has no target")
    return message


def check_bundle_references(bundle):
    step_metas = _step_metas(bundle)
    problems = {}
    for name, text in bundle.workflows.items():
        try:
            graph = parse_graph(text)
        except ValueError as e:
            problems[name] = ["parse error: %s" % e]
            continue
        flow = Flow.from_graph(graph, step_metas)
        contracts = FlowContracts(flow, graph, step_metas)
        messages = []
        if contracts.unresolved_steps():
            messages.append(
                "unresolved step reference(s): %s" % ", ".join(contracts.unresolved_steps())
            )
        if contracts.phase_gaps():
            messages.append("stages missing a phase: %s" % ", ".join(contracts.phase_gaps()))
        if contracts.unknown_phases():
            messages.append(
                "phase declared for a non-owned stage (only owned stages carry a phase; "
                "fileless terminals do not): %s" % ", ".join(contracts.unknown_phases())
            )
        for phase, workspaces in sorted(contracts.phase_conflicts().items()):
            messages.append("phase %r spans workspaces: %s" % (phase, ", ".join(workspaces)))
        for hook, gate, gate_phase, target, target_phase in contracts.hook_phase_mismatches():
            messages.append(
                "%s on %r (phase %r) targets %r in a different phase (%r)"
                % (hook, gate, gate_phase, target, target_phase)
            )
        for hook, gate, target in contracts.unresolved_hook_targets():
            messages.append(
                "%s on %r targets %r, which resolves to nothing" % (hook, gate, target)
            )
        for hook, gate, got, want in contracts.malformed_hook_occurrences():
            messages.append(
                "%s on %r has %d token(s), needs at least %d" % (hook, gate, got, want)
            )
        for line, hook in contracts.unknown_hooks():
            messages.append(contracts.unknown_hook_message(name, line, hook))
        for line, text in contracts.unknown_headings():
            messages.append(contracts.unknown_heading_message(name, line, text))
        for line, key in contracts.unknown_front_matter_keys():
            messages.append(contracts.unknown_front_matter_key_message(name, line, key))
        for line, text in contracts.colonless_keys():
            messages.append(contracts.colonless_key_message(name, line, text))
        for stage, outcome, problem in contracts.feedback_route_problems():
            messages.append("pr_feedback_route on %r %r: %s" % (stage, outcome, problem))
        for frm, outcome, target in contracts.undeclared_edge_targets():
            messages.append(undeclared_target_message(frm, outcome, target))
        if contracts.unknown_display():
            messages.append(
                "display phrase declared for a stage this bundle does not reference: %s"
                % ", ".join(contracts.unknown_display())
            )
        for stage, message in contracts.presents_problems():
            messages.append("step %r: %s" % (stage, message))
        for stage, message in contracts.detail_problems():
            messages.append("step %r: %s" % (stage, message))
        for stage, message in contracts.principal_output_problems():
            messages.append("%s: %s" % (stage, message))
        for stage, message in contracts.disposition_problems():
            messages.append("step %r: %s" % (stage, message))
        for outcome, message in contracts.disposition_value_problems():
            messages.append("outcome %r: %s" % (outcome, message))
        if contracts.unknown_pass_ends():
            messages.append(
                "pass-end declared for a stage this bundle does not reference: %s"
                % ", ".join(contracts.unknown_pass_ends())
            )
        if contracts.unreachable_pass_ends():
            messages.append(
                "pass-end names an outcome the stage cannot emit (no such edge): %s"
                % ", ".join(contracts.unreachable_pass_ends())
            )
        for stage, message in contracts.run_count_problems():
            messages.append("run-count: '%s': %s" % (stage, message))
        try:
            lifecycle = parse_lifecycle(frontmatter.split_frontmatter(text)[0])
        except ValueError:
            lifecycle = None
        declared = lifecycle.config_keys() if lifecycle is not None else ()
        stage_files = [(s, graph.file_for(s)) for s in flow.steps()]
        messages.extend(step_config_problems(name, stage_files, step_metas, declared))
        if messages:
            problems[name] = messages
    return problems
