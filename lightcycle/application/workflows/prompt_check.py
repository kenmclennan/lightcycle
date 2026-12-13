import os

from lightcycle.application.workflows.prompt_commands import json_field_reads, lc_calls
from lightcycle.cli_commands import flags_by_verb
from lightcycle.domain.contracts.json_surface import json_surface
from lightcycle.domain.work import all_states, missing_for_state

_PLACEHOLDER = "<"


def check_prompt_commands(step_texts, cli_surface, json_keys):
    problems = {}
    for name, text in sorted(step_texts.items()):
        messages = []
        for call in lc_calls(text):
            messages += _check_call(call, cli_surface)
        for read in json_field_reads(text):
            if read["field"] not in json_keys:
                messages.append(
                    "line %d: the engine emits no `.%s` - a step reading it gets null"
                    % (read["line"], read["field"])
                )
        if messages:
            problems[name] = messages
    return problems


def check_step_outcomes(step_texts, step_outcomes):
    problems = {}
    for name, text in sorted(step_texts.items()):
        messages = []
        for call in lc_calls(text):
            outcome = call["outcome"]
            if outcome is None:
                continue
            lacking = [
                "%s declares %s" % (stage, ", ".join(declared))
                for stage, declared in step_outcomes.get(name, [])
                if outcome not in declared
            ]
            if lacking:
                messages.append(
                    "line %d: outcome %s is not declared (%s): %s"
                    % (call["line"], outcome, "; ".join(lacking), call["text"])
                )
        if messages:
            problems[name] = messages
    return problems


def _check_call(call, surface):
    verb, flags = call["verb"], call["flags"]
    if verb not in surface:
        return [
            "line %d: `lc %s` is not a command: %s" % (call["line"], verb, call["text"])
        ]
    unknown = sorted(f for f in flags if f not in surface[verb])
    messages = [
        "line %d: `lc %s` does not accept --%s: %s"
        % (call["line"], verb, f, call["text"])
        for f in unknown
    ]
    state = call["state"]
    if state and not state.startswith(_PLACEHOLDER):
        if state not in all_states():
            messages.append(
                "line %d: --state %s is not a state: %s"
                % (call["line"], state, call["text"])
            )
        for need in missing_for_state(state, flags):
            messages.append(
                "line %d: --state %s requires --%s: %s"
                % (call["line"], state, need, call["text"])
            )
    return messages


class PromptSurfaceUnavailable(Exception):
    pass


class EngineFragments:
    def __init__(self, fs):
        self._fs = fs

    def read(self):
        package = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        root = os.path.join(package, "prompts", "fragments")
        fragments = {}
        for rel in self._fs.list_files(root):
            if rel.endswith(".md") and "/" not in rel:
                data = self._fs.read_bytes(os.path.join(root, rel))
                if data is None:
                    raise PromptSurfaceUnavailable(
                        "could not read the engine fragment %s in %s" % (rel, root))
                fragments[rel[: -len(".md")]] = data.decode("utf-8")
        if not fragments:
            raise PromptSurfaceUnavailable("could not list the engine fragments in %s" % root)
        return fragments


def engine_sources():
    return flags_by_verb(), json_surface()


def prompt_drift_detail(drift):
    if not drift:
        return None
    lines = [
        "%d prompt problem(s) - a step following them gets an error or a null:"
        % sum(len(m) for m in drift.values())
    ]
    for step, messages in sorted(drift.items()):
        for message in messages:
            lines.append("  %s %s" % (step, message))
    lines.append(
        "fix the step prompts in the source and push, or pull a ref that targets this engine."
    )
    return "\n".join(lines)
