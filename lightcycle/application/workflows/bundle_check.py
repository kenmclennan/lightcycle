import lightcycle.frontmatter as frontmatter
from lightcycle.application.workflows.prompt_check import (
    check_prompt_commands,
    check_step_outcomes,
)
from lightcycle.domain.contracts import FlowContracts
from lightcycle.domain.flow import Flow
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.workflows.lifecycle import parse_lifecycle
from lightcycle.domain.workflows.step_config import step_config_problems
from lightcycle.domain.workflows.step_structure import check_step_structure


def _step_texts(bundle):
    texts = {}
    for role, text in bundle.steps.items():
        _, body = frontmatter.split_frontmatter(text)
        if not body:
            continue
        if body != text:
            body = "\n" * (len(text.splitlines()) - len(body.split("\n"))) + body
        texts["steps/%s.md" % role] = body
    return texts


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


def check_prompts(bundle, cli_surface, json_keys):
    texts = _step_texts(bundle)
    return merge_problems(
        check_prompt_commands(texts, cli_surface, json_keys),
        check_step_outcomes(texts, _declared_outcomes(bundle)),
    )


def check_step_structure_for(bundle, fragment_names):
    return check_step_structure(
        _step_texts(bundle), set(fragment_names) | set(bundle.fragments))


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
