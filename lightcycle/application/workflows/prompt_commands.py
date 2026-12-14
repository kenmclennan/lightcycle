import re
from collections import Counter

from lightcycle.domain.workflows.code_spans import CodeSpans

_LC_CALL = re.compile(r"^lc\s+([a-z][a-z-]*)\b(.*)$", re.S)
_FLAG = re.compile(r"(?<![\w-])--([a-z][a-z-]*)")
_STATE = re.compile(r"--state\s+([a-z_]+)")
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_STEP_OUTCOME = re.compile(r"^\s+STEP\s+([a-z][a-z0-9_-]*)(?=\s|$)")


def _outside_quotes(text):
    return _QUOTED.sub(" ", text)


def lc_calls(text):
    spans = CodeSpans(text)
    by_block = Counter((line_no, span.strip()) for line_no, span in spans.by_block())
    by_line = Counter(
        (line_no, span.strip())
        for line_no, span in spans.by_line()
        if span.startswith("lc")
    )
    calls = []
    for line_no, span in sorted((by_block | by_line).elements(), key=lambda found: found[0]):
        call = _LC_CALL.match(span)
        if call is None:
            continue
        verb, rest = call.group(1), call.group(2)
        rest = _outside_quotes(rest)
        state = _STATE.search(rest)
        outcome = _STEP_OUTCOME.search(rest) if verb == "done" else None
        calls.append(
            {
                "line": line_no,
                "verb": verb,
                "flags": set(_FLAG.findall(rest)),
                "state": state.group(1) if state else None,
                "outcome": outcome.group(1) if outcome else None,
                "text": span,
            }
        )
    return calls


_FIELD_READ = re.compile(r"`\.([a-z][a-z_]*)`")

FILE_EXTENSIONS = frozenset(
    {"feature", "md", "py", "json", "toml", "yml", "yaml", "sh", "tcss", "styles", "txt"}
)
DOT_DIRECTORY_NAMES = frozenset({"github", "worktrees", "git", "venv"})


def json_field_reads(text, skipped=FILE_EXTENSIONS | DOT_DIRECTORY_NAMES):
    reads = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for field in _FIELD_READ.findall(line):
            if field in skipped:
                continue
            reads.append({"line": line_no, "field": field})
    return reads
