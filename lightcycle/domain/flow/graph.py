import re
from dataclasses import dataclass, field
from types import MappingProxyType

from lightcycle.domain.flow.hooks import HOOK_MIN_ARITY
from lightcycle.domain.workflows.front_matter_keys import WORKFLOW_KEYS


_SECTIONS = ("nodes", "edges", "hooks", "signals", "display", "pass-end", "disposition", "run-count")
HEADINGS = ("entry", "requires", "provides", "workspace", "phase") + _SECTIONS
_WORD_HEAD = re.compile(r"[a-z0-9-]+:?")
_SCALAR_KEYS = ("entry", "requires", "provides", "workspace")


class _ColonlessKeys:
    @staticmethod
    def is_key_line(line):
        if not line or line[0] in " \t":
            return False
        return line.split(None, 1)[0].rstrip(":") in _SCALAR_KEYS

    @classmethod
    def find(cls, lines, body_start):
        found = []
        in_fence = False
        for index in range(body_start, len(lines)):
            line = lines[index]
            if not line.strip() or line[0] in " \t":
                continue
            if line.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence or ":" in line or not cls.is_key_line(line):
                continue
            above = lines[index - 1] if index > body_start else ""
            below = lines[index + 1] if index + 1 < len(lines) else ""
            if (not above.strip() or cls.is_key_line(above)) and (
                    not below.strip() or cls.is_key_line(below)):
                found.append((index + 1, line.strip()))
        return found


def _expect(parts, count, line_no, section, shape):
    if len(parts) != count:
        raise ValueError(
            "line %d: %s expected '%s' (%d token(s)), got %d: %r"
            % (line_no, section, shape, count, len(parts), " ".join(parts))
        )
    return parts


@dataclass(frozen=True)
class WorkflowGraph:
    entry: str
    requires: frozenset = field(default_factory=frozenset)
    provides: frozenset = field(default_factory=frozenset)
    workspace: str = "project"
    workspace_declared: bool = False
    nodes: dict = field(default_factory=dict)
    edges: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    signals: dict = field(default_factory=dict)
    workspaces: dict = field(default_factory=dict)
    phases: dict = field(default_factory=dict)
    primary: dict = field(default_factory=dict)
    display: dict = field(default_factory=dict)
    pass_ends: frozenset = field(default_factory=frozenset)
    disposition: dict = field(default_factory=dict)
    run_counts: dict = field(default_factory=dict)
    hook_lines: tuple = ()
    heading_lines: tuple = ()
    front_matter_key_lines: tuple = ()
    colonless_key_lines: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "nodes", MappingProxyType(dict(self.nodes)))
        object.__setattr__(
            self, "edges", MappingProxyType({k: MappingProxyType(dict(v)) for k, v in self.edges.items()})
        )
        object.__setattr__(
            self, "hooks",
            MappingProxyType({k: tuple(tuple(occ) for occ in v) for k, v in self.hooks.items()}),
        )
        object.__setattr__(
            self, "signals", MappingProxyType({k: MappingProxyType(dict(v)) for k, v in self.signals.items()})
        )
        object.__setattr__(self, "workspaces", MappingProxyType(dict(self.workspaces)))
        object.__setattr__(self, "phases", MappingProxyType(dict(self.phases)))
        object.__setattr__(self, "primary", MappingProxyType(dict(self.primary)))
        object.__setattr__(self, "display", MappingProxyType(dict(self.display)))
        object.__setattr__(self, "disposition", MappingProxyType(dict(self.disposition)))
        object.__setattr__(self, "run_counts", MappingProxyType(dict(self.run_counts)))

    def file_for(self, stage):
        return self.nodes.get(stage, stage)

    def display_for(self, stage):
        return self.display.get(stage)

    def primary_outcome(self, stage):
        return self.primary.get(stage)

    def workspace_for(self, stage):
        return self.workspaces.get(stage, self.workspace)

    def phase_for(self, stage):
        return self.phases.get(stage)

    def ends_pass(self, stage, outcome):
        return (stage, outcome) in self.pass_ends

    def workspace_for_phase(self, phase):
        for stage, ph in self.phases.items():
            if ph == phase:
                return self.workspace_for(stage)
        return self.workspace

    def target(self, stage, outcome):
        return (self.edges.get(stage) or {}).get(outcome)

    def hook_occurrences(self, name):
        return self.hooks.get(name, ())

    def disposition_for(self, outcome):
        return self.disposition.get(outcome)


def parse_graph(text):
    entry = None
    requires = frozenset()
    provides = frozenset()
    workspace = "project"
    workspace_declared = False
    nodes, edges, hooks, signals, workspaces, phases = {}, {}, {}, {}, {}, {}
    primary = {}
    display = {}
    pass_ends = set()
    disposition = {}
    run_counts = {}
    hook_lines = []
    heading_lines = []
    front_matter_key_lines = []
    section = None
    lines = text.splitlines()
    in_front = bool(lines) and lines[0].strip() == "---" and any(
        entry_line.strip() == "---" for entry_line in lines[1:]
    )
    in_fence = False
    body_start = 0
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        if in_front:
            if line_no > 1 and line.strip() == "---":
                in_front = False
                body_start = line_no
            elif line_no > 1 and line[0] not in " \t#-":
                fm_key = line.split(":", 1)[0].strip()
                if ":" not in line or fm_key not in WORKFLOW_KEYS:
                    front_matter_key_lines.append((line_no, fm_key))
        elif line[0] not in " \t":
            if line.startswith(("```", "~~~")):
                in_fence = not in_fence
            elif not in_fence:
                stripped = line.strip()
                bare = stripped[:-1] if stripped.endswith(":") else stripped
                shaped = _WORD_HEAD.fullmatch(stripped) or bare.lower() in HEADINGS
                exact = stripped.endswith(":") and stripped[:-1] in HEADINGS
                following = next((x for x in lines[line_no:] if x.strip()), "")
                if shaped and not exact and following[:1] in (" ", "\t"):
                    heading_lines.append((line_no, stripped))
        if line[0] not in " \t":
            head = line.split(":", 1)[0].strip()
            value = line.split(":", 1)[1].strip() if ":" in line else ""
            if head == "entry":
                entry = value
            elif head == "requires":
                requires = frozenset(value.split())
            elif head == "provides":
                provides = frozenset(value.split())
            elif head == "workspace" and value:
                if len(value.split()) > 1:
                    raise ValueError(
                        "line %d: workspace expected a single workspace name or a section "
                        "head, got %r" % (line_no, value)
                    )
                workspace = value
                workspace_declared = True
            elif head == "workspace":
                section = "workspace"
            elif head in ("phase",) + _SECTIONS and value:
                raise ValueError(
                    "line %d: %s is a section head and takes no value on its line, got %r"
                    % (line_no, head, value)
                )
            elif head == "phase":
                section = "phase"
            elif head in _SECTIONS and line.rstrip().endswith(":"):
                section = head
            else:
                section = None
            continue
        parts = line.split()
        if section == "nodes":
            stage, step_file = _expect(parts, 2, line_no, "nodes", "<stage> <file>")
            nodes[stage] = step_file
        elif section == "edges":
            if not 2 <= len(parts) <= 4:
                raise ValueError(
                    "line %d: edges expected '<from> <outcome> [<target>] [primary]' "
                    "(2 to 4 token(s)), got %d: %r"
                    % (line_no, len(parts), " ".join(parts))
                )
            frm, outcome = parts[0], parts[1]
            target = parts[2] if len(parts) > 2 else None
            edges.setdefault(frm, {})[outcome] = target
            if len(parts) > 3 and parts[3] == "primary":
                primary[frm] = outcome
        elif section == "hooks":
            if len(parts) == 1 and parts[0] in HOOK_MIN_ARITY:
                raise ValueError(
                    "line %d: hooks: '%s' is alone on its line, needs %d token(s) after it"
                    % (line_no, parts[0], HOOK_MIN_ARITY[parts[0]])
                )
            hooks.setdefault(parts[0], []).append(parts[1:])
            hook_lines.append((line_no, parts[0]))
        elif section == "signals":
            stage, name, decl = _expect(parts, 3, line_no, "signals", "<stage> <name> <decl>")
            signals.setdefault(stage, {})[name] = decl
        elif section == "workspace":
            stage, ws = _expect(parts, 2, line_no, "workspace", "<stage> <workspace>")
            workspaces[stage] = ws
        elif section == "phase":
            stage, ph = _expect(parts, 2, line_no, "phase", "<stage> <phase>")
            phases[stage] = ph
        elif section == "display":
            fields = line.split(maxsplit=1)
            if len(fields) != 2:
                raise ValueError(
                    "line %d: display expected '<stage> <phrase>' (2 token(s)), got %d: %r"
                    % (line_no, len(fields), line.strip())
                )
            stage, phrase = fields
            display[stage] = phrase
        elif section == "pass-end":
            stage, outcome = _expect(parts, 2, line_no, "pass-end", "<stage> <outcome>")
            pass_ends.add((stage, outcome))
        elif section == "disposition":
            outcome, value = _expect(parts, 2, line_no, "disposition", "<outcome> <value>")
            disposition[outcome] = value
        elif section == "run-count":
            stage, counted, outcome = _expect(
                parts, 3, line_no, "run-count", "<stage> <counted stage> <outcome>")
            if stage in run_counts:
                raise ValueError(
                    "line %d: run-count declares stage '%s' more than once" % (line_no, stage))
            run_counts[stage] = (counted, outcome)
    colonless_key_lines = _ColonlessKeys.find(lines, body_start)
    return WorkflowGraph(
        entry=entry, requires=requires, provides=provides, workspace=workspace,
        workspace_declared=workspace_declared,
        nodes=nodes, edges=edges, hooks=hooks, signals=signals,
        workspaces=workspaces, phases=phases, primary=primary, display=display,
        pass_ends=frozenset(pass_ends), disposition=disposition,
        run_counts=run_counts,
        hook_lines=tuple(hook_lines), heading_lines=tuple(heading_lines),
        front_matter_key_lines=tuple(front_matter_key_lines),
        colonless_key_lines=tuple(colonless_key_lines),
    )
