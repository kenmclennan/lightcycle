import json
from dataclasses import dataclass, replace
from typing import Optional

from lightcycle.domain.work.timestamp import parse_timestamp

SOURCE_TRUSTED = "trusted"
SOURCE_BOT = "bot"
SOURCE_OTHER = "other"
SOURCE_MIXED = "mixed"
SOURCE_UNKNOWN = "unknown"

VIA_CHANGE_REQUEST = "change-request"
VIA_PR_COMMENT = "pr-comment"

REVIEW_FINDINGS = "review-findings"
REWORK_DECISION = "rework-decision"
CAUSED_BY = "caused-by"
FOUND_BY = "found-by"

FINDING_KEYS = ("severity", "kind", "file", "line", "summary")
FOUND_BY_MAX = 40
BOT_SUFFIX = "[bot]"


@dataclass(frozen=True)
class CommentAuthor:
    key: str
    author: str
    source: str


@dataclass(frozen=True)
class ReviewEscape:
    trigger_step: str
    item: str
    run_id: str
    verdict_step: str
    via: str
    at: str
    note: Optional[str]
    source: str
    authors: Optional[str]
    comments: Optional[str] = None

    def comment_authors(self):
        return [CommentAuthor(**c) for c in json.loads(self.comments or "[]")]

    def narrowed_to(self, reworked, rows):
        if self.comments is None or not reworked:
            return self
        batch = [c.key for c in self.comment_authors()]
        keys = [k for k in batch if k in reworked] + [k for k in reworked if k not in batch]
        known = {c.key: c for r in rows if r.item == self.item for c in r.comment_authors()}
        named = [known[k] for k in keys if k in known and known[k].author]
        classes = {c.source for c in named} or {SOURCE_UNKNOWN}
        return replace(
            self, note="\n".join(keys), authors=authors_text(c.author for c in named),
            source=classes.pop() if len(classes) == 1 else SOURCE_MIXED)

    def closed_by_feedback(self, step):
        if self.via != VIA_CHANGE_REQUEST or step is None:
            return False
        if step.watched_step != self.trigger_step:
            return False
        closed = parse_timestamp(step.closed_at)
        return closed is None or parse_timestamp(self.at) <= closed

    def with_rework_note(self, request):
        return replace(self, note="\n".join(n for n in (self.note, request.note) if n))


def _login_class(login, trusted):
    folded = login.casefold()
    if folded.endswith(BOT_SUFFIX):
        return SOURCE_BOT
    if folded in trusted:
        return SOURCE_TRUSTED
    return SOURCE_OTHER


def classify_source(authors, trusted):
    logins = sorted({a for a in authors if a})
    if not logins:
        return SOURCE_UNKNOWN
    classes = {_login_class(a, trusted) for a in logins}
    return classes.pop() if len(classes) == 1 else SOURCE_MIXED


def authors_text(authors):
    logins = sorted({a for a in authors if a})
    return ",".join(logins) if logins else None


def latest_passing_verdict(candidates):
    best = None
    for step in candidates:
        if best is None or (step.closed_at or "", step.id) > (best.closed_at or "", best.id):
            best = step
    return best


def parse_rework_decision(text):
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError("rework-decision is not valid JSON: %s" % e)
    if not isinstance(data, dict):
        raise ValueError("rework-decision must be a JSON object")
    extra = sorted(set(data) - {"sha", "path"})
    if extra:
        raise ValueError("rework-decision has unknown key(s): %s" % ", ".join(extra))
    sha = data.get("sha")
    if not isinstance(sha, str) or not sha:
        raise ValueError("rework-decision needs a non-empty string 'sha'")
    if "path" not in data:
        return sha, None
    path = data["path"]
    if not isinstance(path, str) or not path:
        raise ValueError("rework-decision 'path', when present, must be a non-empty string")
    return sha, path


def parse_findings(text):
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError("review-findings is not valid JSON: %s" % e)
    if not isinstance(data, list):
        raise ValueError("review-findings must be a JSON array")
    for index, element in enumerate(data):
        problem = _finding_problem(element)
        if problem:
            raise ValueError("review-findings[%d] %s" % (index, problem))
    return data


def _finding_problem(element):
    if not isinstance(element, dict):
        return "must be an object"
    keys = set(element)
    missing = [k for k in FINDING_KEYS if k not in keys]
    extra = sorted(keys - set(FINDING_KEYS))
    if missing:
        return "is missing %s" % ", ".join(missing)
    if extra:
        return "has unknown key(s) %s" % ", ".join(extra)
    for key in ("severity", "kind", "summary"):
        value = element[key]
        if not isinstance(value, str) or not value.strip():
            return "%s must be a non-empty string" % key
    if "\n" in element["summary"] or "\r" in element["summary"]:
        return "summary must be a single line"
    file, line = element["file"], element["line"]
    if file is not None and not isinstance(file, str):
        return "file must be a string or null"
    if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
        return "line must be a positive integer or null"
    if file is None and line is not None:
        return "line must be null when file is null"
    return None


def found_by_problem(token):
    if not token or any(ch.isspace() for ch in token):
        return "found-by must be a non-empty token without whitespace"
    if len(token) > FOUND_BY_MAX:
        return "found-by must be at most %d characters" % FOUND_BY_MAX
    return None
