import re
from dataclasses import dataclass
from typing import Optional

from lightcycle.domain.guidance.detection import validate_element
from lightcycle.domain.work.project_identity import ProjectIdentity

CONVENTIONS_VERSION = 8

CONVENTIONS_TEXT = """# Conventions

Conventions version: """ + str(CONVENTIONS_VERSION) + """

This guidance repo follows the Open Knowledge Format (OKF) 0.2 with the lightcycle profile below.

## Entries

- An entry is one markdown file with front matter. Its id is its path from the repo root without `.md`, for example `testing/pg-tests-use-testcontainers`. Files named `index.md` are never entries.
- `type: Guidance` marks an entry lightcycle may deliver to an agent. Pages without it are ordinary concept pages, linked from entries.
- Every guidance entry has an `applies-to` mapping. An entry without one is malformed and never delivered.
- `applies-to` may hold `facets`, `steps` and `projects`, each written as an inline list on one line: `facets: [kotlin, spring-boot]`. A block list (`- kotlin` on the next line) is malformed.
- `facets`: every facet listed must be declared on the project (`lc project set <repo> --facets ...`). No facets means every project.
- `steps`: a bare name (`write-code`) matches that step in any workflow origin; `<origin>/<step>` matches it in that origin only. No steps means every step.
- `projects`: each value is a registered repo identity (`owner/name`) or the short name of a registered project (`lc project list`). An entry applies to a spawn whose item repo or item project equals a value. No projects means every project. With `facets` as well, both must match.
- A `steps` list names the steps where the decision the entry's `when` field describes is taken, not every step that touches the files the entry is about. An entry about a design choice lists the design steps.
- A universal entry is a stable entry with no `facets` and no `projects`, whatever its `steps`: it applies to every project, so it is delivered at each step it matches. Keep universal entries few and short. The universal entries matching any one step should together stay well inside `guidance-budget-bytes`.
- Every guidance entry carries three required front-matter fields, each one non-empty line, none delivered to a worker: `purpose` (the problem the entry solves), `when` (the circumstances in which it helps) and `why` (why this approach over the alternatives).
- An entry names no item id anywhere in the file. Where a finding came from lives on the `guidance-entry` item.
- A change that touches only `purpose`, `when` and `why` leaves `status`, `verified` and the body byte-identical, and the entry keeps its `stable` status.
- Entries of the ratchet class live in `ratchets/`. A ratchet entry catalogues a mechanical guard whose baseline can only shrink, and its body carries these headings in order, each non-empty: `## Stack`, `## Mechanism`, `## Detection`, `## Baseline`, `## Earned by`, `## Size`. Ratchet entries are otherwise ordinary entries.
- `moved-to: <entry id>` is a plain scalar a `status: deprecated` entry may carry to name the entry that replaces it. The named entry must not itself be deprecated. The old path stays as a stub, since delivery history keys on the id.
- `covers: <issue url>` marks an entry that stands in for an upstream fix until that issue ships.

## Facets

A facet is valid only when this repo has a concept page named for it, anywhere in the tree (for example `languages/kotlin.md`). `lc doctor` reports a project facet or an `applies-to` facet with no page.

A concept page may carry `detected-by`, an inline list on one line of the file names or globs that show a repo uses that facet: `detected-by: [pyproject.toml, *.md]`. A name or glob has no `/`, no spaces and no quotes, and does not start with `.`. It matches a tracked file's base name at any depth. Join names with `+` when all must be present: `package.json+tsconfig.json`. `detected-by` belongs on concept pages only, never on an entry. `lc project scan` reads it to suggest facets for a repo; it never sets them.

## Status

- `status: stable` is delivered once it is on the default branch. Merging the pull request that sets it is the human approval. `verified` is optional free text and is ignored for delivery.
- `status: draft` is never delivered.
- `status: deprecated` is retired and never delivered. To move an entry, write it at the new path and leave the old path as a deprecated stub with `moved-to`. Repoint any stub that named the old id to the new one.

## Delivery

Matching entries are appended to a worker's system prompt at spawn: entries naming the step first, then the rest, each group by id. The entry bodies delivered to one spawn are capped by `guidance-budget-bytes`; an entry that does not fit is skipped whole. Keep entries short so they fit.

A worker cites the entries that changed what it did. An entry delivered many times and never cited is a candidate for removal.

## Changes

Entries change by pull request only. Nothing is written to the default branch directly.

## Checks

`lc guidance-check [--dir PATH] [--mode draft|final] [--base REF]` enforces these rules over every `.md` file changed in `BASE...HEAD`, except files named `index.md` or `CONVENTIONS.md`. It exits 1 on any failure or when it cannot read the base.

Both modes run the same rules:

1. A deleted entry fails: retire it with `status: deprecated` instead.
2. Front matter that is missing, unclosed or malformed fails.
3. A `type: Guidance` entry with no `applies-to` mapping fails.
4. `facets`, `steps` or `projects` that is not an inline list on one line fails.
5. A facet with no `<facet>.md` concept page anywhere in the tree fails.
6. A step that is not a bare name or `<origin>/<step>` fails.
7. A `status` other than `draft`, `stable` or `deprecated` fails.
8. A missing or empty `purpose`, `when` or `why` fails, one failure per field.
9. An item id anywhere in the file fails, one failure per match.
10. A changed file without `type: Guidance` that no changed entry names as a facet fails.
11. `moved-to` on an entry whose status is not `deprecated` fails.
12. `moved-to` naming an id with no entry file in the tree, or an entry whose status is `deprecated`, fails. A stub that did not change is checked too when its `moved-to` names a changed entry that is now `deprecated`.
13. A changed concept page whose `detected-by` is not an inline list on one line of valid names or globs fails.
14. `detected-by` on a `type: Guidance` entry fails.

A changed page without `type: Guidance` that carries `detected-by` is a facet concept page by its own declaration, so rule 10 does not report it.

`lc guidance-check` also prints a warning, never a failure, for each changed universal entry, naming its size, the installed step with the largest universal total, and that total against `guidance-budget-bytes`.

`lc guidance-check` also prints a warning, never a failure, for each `projects` value of a changed entry that names no project registered on this machine. The project registry is per machine and a guidance repo is shared, so the value may be registered elsewhere.
"""

STEP = re.compile(r"^([a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*$")
LIST = re.compile(r"^\[(.*)\]$")
ITEM_ID = re.compile(r"\b([A-Z][A-Z0-9]*)-\d+(?:\.\d+)*\b")
NON_ITEM = {"UTF", "SHA", "ISO", "RFC", "CVE", "TLS", "SSL", "HTTP", "AES", "IEEE", "PEP"}
CONTEXT = ("purpose", "when", "why")
SKIPPED_NAMES = ("index.md", "CONVENTIONS.md")


def parse(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None
    top, nested, section = {}, {}, None
    for raw in lines[1:end]:
        if not raw.strip():
            continue
        if raw.strip().startswith("-"):
            continue
        key, sep, value = raw.strip().partition(":")
        if not sep:
            return None
        if raw[0] in " \t":
            if section is None:
                return None
            nested.setdefault(section, {})[key.strip()] = value.strip()
        else:
            top[key.strip()] = value.strip()
            section = key.strip() if not value.strip() else None
    return top, nested


def item_ids(text):
    return [m.group(0) for m in ITEM_ID.finditer(text) if m.group(1) not in NON_ITEM]


def inline_list(value):
    match = LIST.match(value)
    if not match:
        return None
    return [item.strip() for item in match.group(1).split(",") if item.strip()]


def project_names(identities):
    names = set()
    for identity in identities:
        names.add(identity)
        names.add(ProjectIdentity.short_name(identity))
    return names


def is_checked_path(path):
    name = path.rsplit("/", 1)[-1]
    return path.endswith(".md") and name not in SKIPPED_NAMES


def _detected_by_failures(path, value):
    items = inline_list(value)
    if items is None:
        return ["%s: detected-by must be an inline list on one line" % path]
    return [
        "%s: detected-by '%s' is not a file name or glob" % (path, item)
        for item in items
        if not validate_element(item)
    ]


@dataclass(frozen=True)
class MovedToChain:
    path: str
    target: str
    live_entry: Optional[str]

    @classmethod
    def from_stub(cls, path, target, entry_ids, read_head):
        top = cls._deprecated_front_matter(target, entry_ids, read_head)
        if top is None:
            return None
        visited = {path[:-3], target}
        while True:
            hop = top.get("moved-to")
            if hop not in entry_ids or hop in visited:
                return cls(path, target, None)
            visited.add(hop)
            top = cls._deprecated_front_matter(hop, entry_ids, read_head)
            if top is None:
                return cls(path, target, hop)

    @classmethod
    def retired_target_failures(cls, paths, entry_ids, read_head):
        failures = []
        for path in paths:
            target = cls._stub_target(path, read_head)
            chain = None if target is None else cls.from_stub(path, target, entry_ids, read_head)
            if chain is not None:
                failures.append(chain.failure())
        return failures

    @classmethod
    def inbound_stub_failures(cls, changed, entry_ids, read_head):
        retired = {
            path[:-3] for path in changed
            if cls._deprecated_front_matter(path[:-3], entry_ids, read_head) is not None
        }
        if not retired:
            return []
        paths = ["%s.md" % entry_id for entry_id in sorted(entry_ids)]
        stubs = [
            path for path in paths
            if path not in changed and cls._stub_target(path, read_head) in retired
        ]
        return cls.retired_target_failures(stubs, entry_ids, read_head)

    @staticmethod
    def _deprecated_front_matter(entry_id, entry_ids, read_head):
        if entry_id not in entry_ids:
            return None
        parsed = parse(read_head("%s.md" % entry_id))
        if parsed is None or parsed[0].get("status") != "deprecated":
            return None
        return parsed[0]

    @staticmethod
    def _stub_target(path, read_head):
        parsed = parse(read_head(path))
        if parsed is None:
            return None
        top = parsed[0]
        if top.get("type") != "Guidance" or top.get("status") != "deprecated":
            return None
        return top.get("moved-to")

    def failure(self):
        refused = "%s: moved-to '%s' names a deprecated entry" % (self.path, self.target)
        if self.live_entry is None:
            return "%s and its chain reaches no live entry - repoint it or remove moved-to" % refused
        return "%s - repoint it to the live entry '%s'" % (refused, self.live_entry)


def check_entries(mode, changed, deleted, facet_pages, entry_ids, read_head, read_base):
    failures = []

    for path in deleted:
        base_text = read_base(path)
        old = parse(base_text) if base_text is not None else None
        if old and old[0].get("type") == "Guidance":
            failures.append("%s: entry deleted - retire it with status: deprecated instead" % path)

    parsed = {}
    texts = {}
    for path in changed:
        texts[path] = read_head(path)
        result = parse(texts[path])
        if result is None:
            failures.append("%s: front matter missing or malformed" % path)
            continue
        parsed[path] = result

    facets_named = set()
    for path, (top, nested) in parsed.items():
        if top.get("type") != "Guidance":
            continue
        if "applies-to" not in top:
            failures.append("%s: no applies-to mapping" % path)
        applies = nested.get("applies-to", {})
        for key in ("facets", "steps", "projects"):
            if key in applies and inline_list(applies[key]) is None:
                failures.append("%s: applies-to %s must be an inline list on one line" % (path, key))
        for facet in inline_list(applies.get("facets", "[]")) or []:
            facets_named.add(facet)
            if facet not in facet_pages:
                failures.append("%s: facet '%s' has no concept page %s.md" % (path, facet, facet))
        for step in inline_list(applies.get("steps", "[]")) or []:
            if not STEP.match(step):
                failures.append("%s: step '%s' is not <step> or <origin>/<step>" % (path, step))
        status = top.get("status")
        if status not in ("draft", "stable", "deprecated"):
            failures.append("%s: status '%s' is not draft, stable or deprecated" % (path, status))
        for field in CONTEXT:
            if not top.get(field):
                failures.append("%s: missing or empty front-matter field '%s'" % (path, field))
        if "moved-to" in top:
            if status != "deprecated":
                failures.append("%s: moved-to is only allowed on a status: deprecated entry" % path)
            elif top["moved-to"] not in entry_ids:
                failures.append("%s: moved-to '%s' names no entry in the tree" % (path, top["moved-to"]))
            else:
                chain = MovedToChain.from_stub(path, top["moved-to"], entry_ids, read_head)
                if chain is not None:
                    failures.append(chain.failure())
        for found in item_ids(texts[path]):
            failures.append(
                "%s: names item id '%s' - record its origin on the item's finding artifact instead"
                % (path, found)
            )

    for path, (top, _) in parsed.items():
        if "detected-by" not in top:
            continue
        if top.get("type") == "Guidance":
            failures.append("%s: detected-by belongs on a concept page, not an entry" % path)
            continue
        failures.extend(_detected_by_failures(path, top["detected-by"]))

    for path, (top, _) in parsed.items():
        stem = path.rsplit("/", 1)[-1][:-3]
        if top.get("type") != "Guidance" and "detected-by" not in top and stem not in facets_named:
            failures.append("%s: no type: Guidance and no entry names it as a facet" % path)

    return failures
