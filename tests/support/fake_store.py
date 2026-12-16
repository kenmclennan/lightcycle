import copy
import datetime
import json
import uuid
from contextlib import contextmanager
from dataclasses import asdict, replace

from lightcycle.ports.store import (
    ItemText,
    NodeNotFoundError,
    ProjectEntry,
    StoreError,
    StorePort,
)
from lightcycle.domain.feedback import (
    DISPATCHED,
    HELD,
    RETRO_ORIGIN_LABEL,
    RETROED_LABEL,
    HeldComment,
    can_transition,
)
from lightcycle.domain.health.integrity_node import IntegrityArtifact, IntegrityNode
from lightcycle.domain.money import Cost
from lightcycle.domain.pool import ToolUsage
from lightcycle.domain.runs import Pass, PhaseRun, pass_id, run_id
from lightcycle.domain.work.open_successors import open_successors
from lightcycle.domain.work.item import ItemFields
from lightcycle.domain.work.outputs import ArtifactRecord, StepStamp
from lightcycle.domain.work.step_usage import StepUsage
from lightcycle.domain.work.step_when import StepWhen
from lightcycle.domain.work import (
    Artifact, DailySummary, Item, NodeView, Park, State, Step, StepSession, default_kind_for, derive_state,
    item_blocked_by, roll_up,
    drop_condition_lines,
    merge_condition_note,
)

_DEFAULT_CONTEXT_TYPES = frozenset({"spec"})

_RAW_STORAGE_STATE = {
    State.BACKLOGGED: "backlogged",
    State.BLOCKED: "backlogged",
    State.QUEUED: "ready",
    State.WAITING: "ready",
    State.RUNNING: "in_progress",
    State.DONE: "done",
}


def _new_id():
    suffix = uuid.uuid4().hex[:8]
    if suffix.isdigit():
        suffix = "a" + suffix[1:]
    return "fake-" + suffix


def _label_value(labels, prefix):
    for l in labels:
        if l.startswith(prefix):
            return l[len(prefix):]
    return None


def labels_for(*, role=None, stage=None, project=None):
    parts = []
    if role:
        parts.append("for:%s" % role)
    if stage:
        parts.append("stage:%s" % stage)
    if project:
        parts.append("project:%s" % project)
    return parts


def record_to_step(record, blocked_by=None):
    labels = record.get("labels") or []
    meta = record.get("metadata") or {}
    deps = record.get("dep_count") or 0
    role = _label_value(labels, "for:")
    return Step(
        id=record["id"],
        item=record.get("parent"),
        stage=_label_value(labels, "stage:"),
        pass_id=record.get("pass_id"),
        role=role,
        state=derive_state(
            "step", record.get("state") == "done", record.get("assignee"), deps, role, []
        ),
        claimed_by=record.get("assignee"),
        model=meta.get("model"),
        effort=meta.get("effort"),
        outcome=record.get("outcome"),
        notes=record.get("notes"),
        watched_step=meta.get("watched_step"),
        park=Park(
            reason=meta.get("reason"), needs=meta.get("needs"), tried=meta.get("tried")
        ),
        deps=deps,
        blocked_by=list(blocked_by or []),
        created_at=record.get("created_at"),
        fired_at=meta.get("fired_at"),
        closed_at=record.get("closed_at"),
        active_seconds=meta.get("active_seconds"),
        usage_input_tokens=meta.get("usage_input_tokens") or 0,
        usage_output_tokens=meta.get("usage_output_tokens") or 0,
        usage_cache_read_tokens=meta.get("usage_cache_read_tokens") or 0,
        usage_cache_creation_tokens=meta.get("usage_cache_creation_tokens") or 0,
        usage_cost_usd=Cost.from_usd(meta.get("usage_cost_usd") or 0.0),
        usage_cost_basis=meta.get("usage_cost_basis"),
        usage_rates_used=meta.get("usage_rates_used"),
        usage_thinking_tokens=meta.get("usage_thinking_tokens"),
        usage_api_calls=meta.get("usage_api_calls"),
        turn_count=meta.get("turn_count") or 0,
        previous_step=record.get("previous_step"),
        report=record.get("report"),
        log_path=record.get("log_path"),
    )


def record_to_item(record, own_blockers=None, child_states=(), step_blockers=()):
    meta = record.get("metadata") or {}
    own_blockers = list(own_blockers or [])
    child_states = list(child_states)
    blocked_by = item_blocked_by(
        record["id"], own_blockers, roll_up(child_states), list(step_blockers)
    )
    return Item(
        id=record["id"],
        artifacts=tuple(Artifact.from_dict(a) for a in (meta.get("artifacts") or [])),
        title=record.get("title", ""),
        description=record.get("description"),
        state=derive_state(
            "item", record.get("state") == "done", None, bool(own_blockers), None,
            child_states,
        ),
        repo=record.get("repo"),
        project=_label_value(record.get("labels") or [], "project:"),
        workflow=record.get("workflow"),
        outcome=record.get("outcome"),
        disposition=record.get("disposition"),
        note=record.get("note"),
        deps=len(blocked_by),
        blocked_by=blocked_by,
        created_at=record.get("created_at"),
        closed_at=record.get("closed_at"),
    )


_TX_ATTRS = (
    "_records", "_labels", "_passes", "_runs", "_deps",
    "_history", "_projects", "_tool_usage", "_backfill_log", "_usage_accrual_state",
    "_counters", "_daily_summaries", "_holds",
    "_schedule_run_requests", "_step_inputs", "_sessions", "_artifact_seq", "_feedback_cutoffs",
    "_pool_updates", "_escapes",
)


class FakeStore(StorePort):
    def __init__(self, now=None, config=None, strict_shortcode=False):
        self._records = {}
        self._labels = {}
        self._passes = []
        self._runs = []
        self._escapes = {}
        self._deps = {}
        self._history = {}
        self._projects = {}
        self._tool_usage = {}
        self._backfill_log = {}
        self._usage_accrual_state = {}
        self._gh_calls = {}
        self._counters = {}
        self._daily_summaries = {}
        self._schedule_run_requests = set()
        self._holds = {}
        self._feedback_cutoffs = {}
        self._pool_updates = {}
        self._step_inputs = {}
        self._sessions = {}
        self._artifact_seq = 0
        self._now = now or (lambda: datetime.datetime.now().astimezone().isoformat())
        self._config = config
        self._tx_depth = 0
        self._strict_shortcode = strict_shortcode

    def bind_config(self, config):
        self._config = config

    @contextmanager
    def transaction(self):
        snapshot = {a: copy.deepcopy(getattr(self, a)) for a in _TX_ATTRS}
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                for a, v in snapshot.items():
                    setattr(self, a, v)
            raise
        else:
            self._tx_depth -= 1

    def _new_record(self, **fields):
        b = {
            "id": _new_id(),
            "title": "",
            "type": "step",
            "labels": [],
            "state": "ready",
            "assignee": None,
            "claim_epoch": 0,
            "metadata": {},
            "parent": None,
            "dep_count": 0,
            "outcome": None,
            "notes": None,
            "closed_at": None,
            "description": None,
            "created_at": self._now(),
        }
        b.update(fields)
        return b

    def _get(self, tid):
        try:
            return self._records[tid]
        except KeyError:
            raise NodeNotFoundError("unknown node '%s'" % tid)

    def _blocked_by(self, tid):
        return [
            bid for bid in self._deps.get(tid, ())
            if bid in self._records and self._records[bid].get("state") != "done"
        ]

    def _to_step(self, record):
        return record_to_step(record, self._blocked_by(record["id"]))

    def _to_item(self, record):
        steps = [
            r for r in self._records.values()
            if r.get("parent") == record["id"] and r.get("type") == "step"
        ]
        child_states = [self._to_step(r).state for r in steps]
        step_blockers = [
            (r["id"], self._blocked_by(r["id"])) for r in steps if r.get("state") != "done"
        ]
        return record_to_item(
            record, self._blocked_by(record["id"]), child_states, step_blockers
        )

    def _to_node(self, record):
        if record.get("type") == "item":
            return self._to_item(record)
        return self._to_step(record)

    def item_artifacts(self, item_id):
        b = self._records.get(item_id)
        if b is None:
            return []
        return [Artifact.from_dict(a) for a in ((b.get("metadata") or {}).get("artifacts") or [])]

    def _set_repo(self, item_id, value):
        record = self._get(item_id)
        if record.get("type") == "step":
            raise StoreError(
                "'%s' is a step - repo belongs to its item '%s'" % (item_id, record["parent"])
            )
        record["repo"] = value

    def default_kind_for(self, atype):
        context_types = (
            self._config.context_artifact_types() if self._config is not None
            else _DEFAULT_CONTEXT_TYPES
        )
        return default_kind_for(atype, context_types=context_types)

    def add_artifact(self, item_id, atype, value, label=None, internal=False, kind=None):
        if atype == "repo":
            self._set_repo(item_id, value)
            return
        b = self._get(item_id)
        meta = dict(b.get("metadata") or {})
        artifacts = list(meta.get("artifacts") or [])
        resolved_kind = kind if kind is not None else self.default_kind_for(atype)
        self._artifact_seq += 1
        entry = {"type": atype, "value": value, "kind": resolved_kind, "seq": self._artifact_seq}
        if label is not None:
            entry["label"] = label
        if internal:
            entry["internal"] = internal
        artifacts.append(entry)
        meta["artifacts"] = artifacts
        b["metadata"] = meta

    def replace_artifact(self, item_id, atype, value, label=None, internal=False, kind=None):
        if atype == "repo":
            self._set_repo(item_id, value)
            return
        b = self._get(item_id)
        meta = dict(b.get("metadata") or {})
        artifacts = [
            a for a in (meta.get("artifacts") or [])
            if not (a.get("type") == atype and a.get("label") == label)
        ]
        resolved_kind = kind if kind is not None else self.default_kind_for(atype)
        self._artifact_seq += 1
        entry = {"type": atype, "value": value, "kind": resolved_kind, "seq": self._artifact_seq}
        if label is not None:
            entry["label"] = label
        if internal:
            entry["internal"] = internal
        artifacts.append(entry)
        meta["artifacts"] = artifacts
        b["metadata"] = meta

    def remove_artifact(self, item_id, atype):
        b = self._get(item_id)
        meta = dict(b.get("metadata") or {})
        meta["artifacts"] = [
            a for a in (meta.get("artifacts") or []) if a.get("type") != atype
        ]
        b["metadata"] = meta

    def remove_labelled_artifact(self, item_id, atype, label):
        b = self._get(item_id)
        meta = dict(b.get("metadata") or {})
        meta["artifacts"] = [
            a for a in (meta.get("artifacts") or [])
            if not (a.get("type") == atype and a.get("label") == label)
        ]
        b["metadata"] = meta

    def artifacts_of_type(self, atype):
        found = []
        for item_id, b in self._records.items():
            for a in ((b.get("metadata") or {}).get("artifacts") or []):
                if a.get("type") == atype:
                    found.append((a.get("seq", 0), item_id, Artifact.from_dict(a)))
        return [(item_id, artifact) for _seq, item_id, artifact in sorted(
            found, key=lambda f: f[0])]

    def record_escape(self, escape):
        self._escapes.setdefault(escape.trigger_step, escape)

    def escapes_since(self, since_date):
        return sorted(
            (e for e in self._escapes.values() if e.at[:10] >= since_date),
            key=lambda e: (e.at, e.trigger_step))

    def all_nodes(self):
        return self.all_steps() + self.all_items()

    def integrity_nodes(self):
        return [
            IntegrityNode(
                n.id, n.type, getattr(n, "item", None) if n.type == "step" else None, n.state,
                getattr(n, "watched_step", None),
                tuple(
                    IntegrityArtifact(a.type, a.value)
                    for a in getattr(n, "artifacts", ())
                    if a.type in ("resolves", "filed-from")))
            for n in self.all_steps_including_done() + self.all_items_including_done()
        ]

    def all_items(self):
        return [self._to_item(b) for b in self._records.values()
                if b.get("type") == "item" and b.get("state") != "done"]

    def all_items_including_done(self):
        return [self._to_item(b) for b in self._records.values()
                if b.get("type") == "item"]

    def items_with_label(self, label):
        return [i for i in self.all_items_including_done() if label in self.labels_of(i.id)]

    def all_steps_including_done(self):
        return [self._to_step(b) for b in self._records.values()
                if b.get("type") == "step"]

    def step_whens(self):
        return [StepWhen(s.id, s.item, s.stage, s.created_at)
                for s in self.all_steps_including_done()]

    def item_texts(self):
        return [
            ItemText(
                id=b["id"], title=b.get("title", ""),
                description=b.get("description"), notes=b.get("notes"),
            )
            for b in self._records.values()
            if b.get("type") == "item"
        ]

    def all_steps(self):
        return [self._to_step(b) for b in self._records.values()
                if b.get("type") == "step" and b.get("state") != "done"]

    def type_of(self, tid):
        try:
            self.get_step(tid)
            return "step"
        except NodeNotFoundError:
            pass
        try:
            self.get_item(tid)
            return "item"
        except NodeNotFoundError:
            return None

    def get_item(self, tid):
        record = self._records.get(tid)
        if record is None or record.get("type") != "item":
            raise NodeNotFoundError("unknown item '%s'" % tid)
        return self._to_item(record)

    def item_fields(self, item_id):
        item = self.get_item(item_id)
        return ItemFields(
            id=item.id, title=item.title, description=item.description, repo=item.repo,
            workflow=item.workflow,
        )

    def step_stamps(self, item_id):
        return [
            StepStamp(id=s.id, stage=s.stage, pass_id=s.pass_id, at=s.closed_at or s.created_at)
            for s in self.children(item_id) if s.type == "step"
        ]

    def item_workflow(self, item_id):
        try:
            record = self._get(item_id)
        except NodeNotFoundError:
            return None
        if record.get("type") != "item":
            return None
        return record.get("workflow")

    def item_workflows_of_many(self, item_ids):
        return {i: self.item_workflow(i) for i in dict.fromkeys(item_ids)}

    def nodes_of_many(self, tids):
        return {
            t: n for t in dict.fromkeys(tids) if (n := self.find_node(t)) is not None
        }

    def get_step(self, tid):
        record = self._get(tid)
        if record.get("type") != "step":
            raise NodeNotFoundError("unknown step '%s'" % tid)
        return self._to_step(record)

    def get_node(self, tid):
        return self._to_node(self._get(tid))

    def find_node(self, tid):
        try:
            return self.get_node(tid)
        except NodeNotFoundError:
            return None

    def node_view(self, tid):
        t = self.get_node(tid)
        item = getattr(t, "item", None) or t.id
        arts = self.item_artifacts(item)
        return NodeView(step=t, item_artifacts=list(arts))

    def present_types(self, step):
        item = getattr(step, "item", None) or step.id
        present = {a.type for a in self.item_artifacts(item)}
        if self._get(item).get("repo"):
            present.add("repo")
        for run in self.open_runs_of(item):
            if run.branch:
                present.add("branch")
            if run.pr:
                present.add("pr")
        return present

    def closed_items(self):
        return [self._to_item(b) for b in self._records.values()
                if b.get("type") == "item" and b.get("state") == "done"]

    def closed_items_signature(self):
        closed = [b for b in self._records.values()
                  if b.get("type") == "item" and b.get("state") == "done"]
        stamps = [b.get("closed_at") for b in closed if b.get("closed_at")]
        return (len(closed), max(stamps) if stamps else None)

    def snapshot_nodes(self):
        result = []
        for tid, b in self._records.items():
            if b.get("type") == "item":
                d = self._to_item(b).as_dict()
                d["type"] = "item"
            else:
                d = self._to_step(b).as_dict()
                d["type"] = "step"
            d["blocked_by"] = list(self._deps.get(tid, ()))
            d["labels"] = b.get("labels") or []
            result.append(d)
        return result

    def ensure_ready(self):
        pass

    def reclaim(self, tid):
        if self._get(tid).get("state") != _RAW_STORAGE_STATE[State.RUNNING]:
            return
        self.update_state(tid, State.QUEUED)
        self.assign(tid, "")

    def note(self, tid, text):
        b = self._get(tid)
        existing = b.get("notes")
        b["notes"] = (existing + "\n" + text) if existing else text

    def note_condition(self, tid, text):
        b = self._get(tid)
        b["notes"] = merge_condition_note(b.get("notes") or "", text, self._now())

    def clear_condition(self, tid, prefix):
        b = self._get(tid)
        if b.get("notes"):
            b["notes"] = drop_condition_lines(b["notes"], prefix) or None

    def set_notes(self, tid, text):
        self._get(tid)["notes"] = text or None

    def reopen(self, tid):
        b = self._get(tid)
        if b.get("state") != "done":
            return
        b["state"] = "in_progress"
        b["outcome"] = None
        b["closed_at"] = None
        if b.get("type") == "item":
            b["disposition"] = None
            b["note"] = None

    def complete_node(self, tid, reason, disposition=None, note=None):
        b = self._get(tid)
        if b.get("state") == "done":
            return
        b["state"] = "done"
        b["outcome"] = reason
        if b.get("type") == "item" and disposition is not None:
            b["disposition"] = disposition
            if note is not None:
                b["note"] = note
        b["closed_at"] = self._now()
        self._record_history(tid, State.DONE)
        for other_id, blockers in self._deps.items():
            if tid in blockers:
                other = self._records.get(other_id)
                if other and other.get("state") != "done":
                    other["dep_count"] = max(0, (other.get("dep_count") or 0) - 1)

    def complete_step_atomic(self, step, outcome, expected_assignee, next_step_spec):
        expected = expected_assignee or ""
        b = self._get(step)
        if b.get("state") == "done":
            return (False, None)
        assignee = b.get("assignee") or ""
        never_claimed = not assignee and not b.get("claim_epoch")
        if expected and not never_claimed and assignee != expected:
            return (False, None)
        self.complete_node(step, outcome)
        new_id = None
        if next_step_spec is not None:
            item = b.get("parent")
            if not open_successors(step, self.children(item)):
                new_id = self.create_step(**next_step_spec.as_kwargs())
        return (True, new_id)

    def release(self):
        pass

    def update_metadata(self, tid, meta):
        b = self._get(tid)
        merged = dict(b.get("metadata") or {})
        merged.update(meta)
        b["metadata"] = merged

    def set_model(self, tid, model):
        b = self._get(tid)
        meta = dict(b.get("metadata") or {})
        meta["model"] = model
        b["metadata"] = meta

    def set_effort(self, tid, effort):
        b = self._get(tid)
        meta = dict(b.get("metadata") or {})
        meta["effort"] = effort
        b["metadata"] = meta

    def label_add(self, tid, label):
        b = self._records.get(tid)
        if b is not None:
            if label not in b["labels"]:
                b["labels"].append(label)
            return
        labels = self._labels.setdefault(tid, [])
        if label not in labels:
            labels.append(label)

    def label_remove(self, tid, label):
        b = self._records.get(tid)
        if b is not None:
            b["labels"] = [l for l in b["labels"] if l != label]
            return
        self._labels[tid] = [l for l in self._labels.get(tid, []) if l != label]

    def labels_of(self, tid):
        b = self._records.get(tid)
        if b is not None:
            return list(b.get("labels") or [])
        return list(self._labels.get(tid, []))

    def labels_of_many(self, tids):
        return {t: self.labels_of(t) for t in dict.fromkeys(tids)}

    def children_of_many(self, item_ids):
        return {i: self.children(i) for i in dict.fromkeys(item_ids)}

    def step_usages_of_many(self, item_ids):
        return {i: [StepUsage.of(s) for s in self.children(i)] for i in dict.fromkeys(item_ids)}

    def history_of_many(self, tids):
        return {t: self.history(t) for t in dict.fromkeys(tids)}

    def update_state(self, tid, state):
        record = self._get(tid)
        record["state"] = _RAW_STORAGE_STATE.get(state, state)
        if record.get("type") != "item" and state != State.DONE:
            record["outcome"] = None
            record["closed_at"] = None
        self._record_history(tid, state)

    def _record_history(self, tid, state):
        self._history.setdefault(tid, []).append((str(state), self._now()))

    def assign(self, tid, assignee):
        self._get(tid)["assignee"] = assignee or None

    def dep_add(self, node_id, blocked_by):
        if node_id not in self._deps:
            self._deps[node_id] = set()
        self._deps[node_id].add(blocked_by)
        blocker = self._records.get(blocked_by)
        if blocker and blocker.get("state") != "done":
            b = self._get(node_id)
            b["dep_count"] = (b.get("dep_count") or 0) + 1

    def dep_remove(self, node_id, blocked_by):
        deps = self._deps.get(node_id)
        if not deps or blocked_by not in deps:
            return False
        deps.discard(blocked_by)
        blocker = self._records.get(blocked_by)
        if blocker and blocker.get("state") != "done":
            b = self._get(node_id)
            b["dep_count"] = max(0, (b.get("dep_count") or 0) - 1)
        return True

    def _ready_records(self):
        return [
            b
            for b in self._records.values()
            if b.get("state") == "ready"
            and not b.get("assignee")
            and not (b.get("dep_count") or 0)
            and b.get("type") == "step"
        ]

    def ready_steps(self):
        return [self._to_node(b) for b in self._ready_records()]

    def claim_ready(self, role, assignee=None, item=None, stage=None, exclude=()):
        candidates = [
            b for b in self._ready_records()
            if b["id"] not in exclude
            if "for:%s" % role in (b.get("labels") or [])
            and (item is None or b.get("parent") == item)
            and (stage is None or "stage:%s" % stage in (b.get("labels") or []))
        ]
        if not candidates:
            return None
        b = candidates[0]
        b["assignee"] = assignee or role
        b["state"] = "in_progress"
        b["claim_epoch"] = (b.get("claim_epoch") or 0) + 1
        self._record_history(b["id"], State.RUNNING)
        return self._to_node(b)

    def record_gh_calls(self, spawnid, step, calls):
        self._gh_calls[spawnid] = (step, calls)
        b = self._get(step)
        meta = dict(b.get("metadata") or {})
        meta["usage_api_calls"] = sum(c for s, c in self._gh_calls.values() if s == step)
        b["metadata"] = meta

    def accrue_active_seconds(self, step_ids, seconds):
        for tid in step_ids:
            b = self._records.get(tid)
            if b is None:
                continue
            meta = dict(b.get("metadata") or {})
            meta["active_seconds"] = (meta.get("active_seconds") or 0) + seconds
            b["metadata"] = meta

    def _add_usage(self, tid, input_tokens, output_tokens, cache_read_tokens,
                      cache_creation_tokens, cost_usd, cost_basis, thinking_tokens,
                      rates_used=None):
        b = self._get(tid)
        meta = dict(b.get("metadata") or {})
        meta["usage_input_tokens"] = (meta.get("usage_input_tokens") or 0) + input_tokens
        meta["usage_output_tokens"] = (meta.get("usage_output_tokens") or 0) + output_tokens
        meta["usage_cache_read_tokens"] = (
            (meta.get("usage_cache_read_tokens") or 0) + cache_read_tokens
        )
        meta["usage_cache_creation_tokens"] = (
            (meta.get("usage_cache_creation_tokens") or 0) + cache_creation_tokens
        )
        meta["usage_cost_usd"] = (meta.get("usage_cost_usd") or 0.0) + cost_usd
        if cost_basis is not None:
            meta["usage_cost_basis"] = cost_basis
        if rates_used is not None:
            meta["usage_rates_used"] = json.dumps(asdict(rates_used))
        if thinking_tokens is not None:
            meta["usage_thinking_tokens"] = (
                (meta.get("usage_thinking_tokens") or 0) + thinking_tokens
            )
        b["metadata"] = meta

    def _add_attribution(self, tid, turn_count, tool_usage):
        b = self._get(tid)
        meta = dict(b.get("metadata") or {})
        meta["turn_count"] = (meta.get("turn_count") or 0) + turn_count
        b["metadata"] = meta
        for tool, usage in tool_usage.items():
            existing = self._tool_usage.get((tid, tool), ToolUsage())
            self._tool_usage[(tid, tool)] = ToolUsage(
                calls=existing.calls + usage.calls, bytes=existing.bytes + usage.bytes
            )

    def tool_usage_for(self, step_id):
        return {
            tool: usage for (tid, tool), usage in self._tool_usage.items() if tid == step_id
        }

    def usage_backfilled_logs(self):
        return set(self._backfill_log)

    def record_backfilled_usage(self, log_file, step_id, usage, attribution):
        if log_file in self._backfill_log:
            return False
        stored = step_id is not None and step_id in self._records
        if stored:
            self._add_usage(
                step_id, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                usage.cache_creation_tokens, usage.cost_usd.to_usd(), usage.cost_basis,
                usage.thinking_tokens, rates_used=usage.rates_used,
            )
            self._add_attribution(step_id, attribution.turn_count, attribution.tool_usage)
        self._backfill_log[log_file] = (step_id, usage.has_result_line)
        return stored

    def record_live_usage(
        self, spawnid, resume,
        tid, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
        cost_usd, cost_basis, thinking_tokens, turn_count, tool_usage,
        rates_used=None,
    ):
        self._usage_accrual_state[spawnid] = resume
        if input_tokens or output_tokens or cache_read_tokens or cache_creation_tokens:
            self._add_usage(
                tid, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                cost_usd, cost_basis, thinking_tokens, rates_used=rates_used,
            )
        if turn_count or tool_usage:
            self._add_attribution(tid, turn_count, tool_usage)

    def record_step_cost(self, step_id, cost_usd, cost_basis):
        meta = dict(self._get(step_id).get("metadata") or {})
        meta["usage_cost_usd"] = (meta.get("usage_cost_usd") or 0.0) + cost_usd
        if meta.get("usage_cost_basis") is None:
            meta["usage_cost_basis"] = cost_basis
        self._get(step_id)["metadata"] = meta

    def usage_accrual_state(self, spawnid):
        return self._usage_accrual_state.get(spawnid)

    def clear_usage_accrual_state(self, spawnid):
        self._usage_accrual_state.pop(spawnid, None)

    def _seed_unclassified_backfill_row(self, log_file, step_id):
        self._backfill_log[log_file] = (step_id, None)

    def unclassified_backfill_logs(self):
        return [
            (log_file, step_id)
            for log_file, (step_id, had_result_line) in self._backfill_log.items()
            if had_result_line is None
        ]

    def reclassify_backfilled_log(self, log_file, step_id, usage, attribution):
        recovered = False
        if not usage.has_result_line and step_id is not None and step_id in self._records:
            self._add_usage(
                step_id, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                usage.cache_creation_tokens, usage.cost_usd.to_usd(), usage.cost_basis,
                usage.thinking_tokens, rates_used=usage.rates_used,
            )
            recovered = True
        self._backfill_log[log_file] = (step_id, usage.has_result_line)
        return recovered

    def logs_for_step(self, step_id):
        return [
            log_file for log_file, (sid, _) in self._backfill_log.items() if sid == step_id
        ]

    def overwrite_usage_and_attribution(self, step_id, usage_totals, turn_count, tool_usage_totals):
        b = self._get(step_id)
        meta = dict(b.get("metadata") or {})
        meta["usage_input_tokens"] = usage_totals.input_tokens
        meta["usage_output_tokens"] = usage_totals.output_tokens
        meta["usage_cache_read_tokens"] = usage_totals.cache_read_tokens
        meta["usage_cache_creation_tokens"] = usage_totals.cache_creation_tokens
        meta["usage_cost_usd"] = usage_totals.cost_usd.to_usd()
        meta["usage_cost_basis"] = usage_totals.cost_basis
        meta["usage_rates_used"] = (
            json.dumps(asdict(usage_totals.rates_used)) if usage_totals.rates_used is not None else None
        )
        meta["usage_thinking_tokens"] = usage_totals.thinking_tokens
        meta["turn_count"] = turn_count
        b["metadata"] = meta
        for key in [k for k in self._tool_usage if k[0] == step_id]:
            del self._tool_usage[key]
        for tool, usage in tool_usage_totals.items():
            self._tool_usage[(step_id, tool)] = usage

    def history(self, tid):
        return list(self._history.get(tid, []))

    def _daily_summary_row(self, day):
        b = self._daily_summaries.get(day)
        if b is None:
            return None
        return DailySummary(
            day=day, summary=b.get("summary"), generated_at=b.get("generated_at"),
            summarized_count=b.get("summarized_count", 0), dirty_since=b.get("dirty_since"),
            step_id=b.get("step_id"), spawn_count=b.get("spawn_count"),
        )

    def day_summary(self, day):
        return self._daily_summary_row(day)

    def mark_day_summary_dirty(self, day):
        b = self._daily_summaries.setdefault(day, {"summarized_count": 0})
        if b.get("dirty_since") is None:
            b["dirty_since"] = self._now()

    def finish_day_summary(self, day, summary, summarized_count, clear_dirty):
        b = self._daily_summaries[day]
        b["summary"] = summary
        b["generated_at"] = self._now()
        b["summarized_count"] = summarized_count
        b["step_id"] = None
        b["spawn_count"] = None
        if clear_dirty:
            b["dirty_since"] = None

    def request_schedule_run(self, schedule_id):
        self._schedule_run_requests.add(schedule_id)

    def schedule_run_requested(self, schedule_id):
        return schedule_id in self._schedule_run_requests

    def clear_schedule_run_request(self, schedule_id):
        self._schedule_run_requests.discard(schedule_id)

    def create_step(self, *, stage=None, role=None, item=None, deps=None,
                    id=None, previous=None):
        if item is None:
            raise ValueError("create_step requires an item")
        fields = dict(
            type="step",
            parent=item,
            labels=labels_for(role=role, stage=stage),
            previous_step=previous,
        )
        if id is not None:
            fields["id"] = id
        b = self._new_record(**fields)
        tid = b["id"]
        self._records[tid] = b
        self._deps[tid] = set()
        if deps:
            for dep in deps:
                self.dep_add(tid, dep)
        return tid

    def set_report(self, step, text):
        self._get(step)["report"] = text or None

    def set_log(self, step, path):
        record = self._get(step)
        if path:
            self._open_session(step, record.get("log_path"), path)
        record["log_path"] = path or None

    def _open_session(self, step, previous_path, path):
        sessions = self._sessions.setdefault(step, [])
        now = self._now()
        if not sessions:
            if previous_path and previous_path != path:
                sessions.append(StepSession(1, previous_path, now, None))
        elif sessions[-1].log_path == path:
            return
        sessions.append(StepSession(len(sessions) + 1, path, now, None))

    def step_sessions(self, step):
        sessions = self._sessions.get(step)
        if sessions:
            return list(sessions)
        path = self._get(step).get("log_path")
        return [StepSession(1, path, None, None)] if path else []

    def end_session(self, step, reason):
        sessions = self._sessions.get(step)
        if not sessions or sessions[-1].ended_reason is not None:
            return None
        sessions[-1] = replace(sessions[-1], ended_reason=reason)
        return sessions[-1].n

    def save_step_inputs(self, step, frozen_at, body):
        self._get(step)
        self._step_inputs[step] = (frozen_at, body)

    def step_inputs(self, step):
        return self._step_inputs.get(step)

    def artifact_log(self, item_id):
        out = []
        for rid, record in self._records.items():
            if rid != item_id and not (
                record.get("type") == "step" and record.get("parent") == item_id
            ):
                continue
            for index, a in enumerate((record.get("metadata") or {}).get("artifacts") or []):
                out.append(ArtifactRecord(
                    node_id=rid, seq=a.get("seq", index), artifact=Artifact.from_dict(a)))
        out.sort(key=lambda r: r.seq)
        return out

    def edit_node(self, tid, *, title=None, description=None, project=None,
                  workflow=None):
        b = self._get(tid)
        if title is not None:
            b["title"] = title
        if description is not None:
            b["description"] = description
        if project is not None:
            cur = self.get_node(tid).project
            if cur:
                self.label_remove(tid, "project:%s" % cur)
            if project:
                self.label_add(tid, "project:%s" % project)
        if workflow is not None:
            b["workflow"] = workflow
        return tid

    def _mint_id(self, prefix):
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        return "%s-%d" % (prefix, n)

    def create_item(self, title, description, *, project=None, workflow=None, id=None,
                    shortcode=None):
        fields = dict(
            title=title,
            type="item",
            description=description,
            labels=labels_for(project=project),
            workflow=workflow,
            state="backlogged",
        )
        if id is not None:
            fields["id"] = id
        elif shortcode:
            fields["id"] = self._mint_id(shortcode)
        elif self._strict_shortcode:
            raise ValueError("create_item needs an explicit shortcode or id; nothing fills one in")
        b = self._new_record(**fields)
        tid = b["id"]
        self._records[tid] = b
        return tid

    def open_pass(self, item):
        n = max([p.n for p in self._passes if p.item == item], default=0) + 1
        rec = Pass(pass_id(item, n), item, n, "open", self._now(), None)
        self._passes.append(rec)
        return rec.id

    def current_pass(self, item):
        return next(
            (p for p in reversed(self._passes) if p.item == item and p.is_open), None
        )

    def get_pass(self, pid):
        return next((p for p in self._passes if p.id == pid), None)

    def passes_of(self, item):
        return [p for p in self._passes if p.item == item]

    def close_pass(self, pid):
        self._passes = [
            replace(p, state="closed", closed_at=self._now()) if p.id == pid and p.is_open else p
            for p in self._passes
        ]

    def open_run(self, item, pid, phase):
        same = [r for r in self._runs if r.item == item and r.pass_id == pid and r.phase == phase]
        found = next((r for r in reversed(same) if r.is_open), None)
        if found:
            return found.id
        rid = run_id(pid, phase, len(same) + 1)
        self._runs.append(PhaseRun(rid, item, pid, phase, opened_at=self._now()))
        return rid

    def get_run(self, rid):
        return next((r for r in self._runs if r.id == rid), None)

    def current_run(self, item, phase):
        return next(
            (r for r in reversed(self._runs)
             if r.item == item and r.phase == phase and r.is_open),
            None,
        )

    def runs_of(self, item, pid=None):
        return [
            r for r in self._runs
            if r.item == item and (pid is None or r.pass_id == pid)
        ]

    def runs_of_many(self, items):
        return {i: self.runs_of(i) for i in dict.fromkeys(items)}

    def open_runs_of(self, item, pid=None):
        return [r for r in self.runs_of(item, pid) if r.is_open]

    def set_branch(self, rid, branch):
        self._runs = [replace(r, branch=branch) if r.id == rid else r for r in self._runs]

    def set_pr(self, rid, pr):
        self._runs = [replace(r, pr=pr) if r.id == rid else r for r in self._runs]

    def set_content_pin(self, rid, content_pin):
        self._runs = [
            replace(r, content_pin=content_pin) if r.id == rid else r for r in self._runs
        ]

    def record_pr_pin(self, rid, pr, content_pin):
        self._runs = [
            replace(r, pr=pr, content_pin=content_pin) if r.id == rid else r
            for r in self._runs
        ]

    def set_comments_dispatched_through(self, rid, value):
        self._runs = [
            replace(r, comments_dispatched_through=value) if r.id == rid else r
            for r in self._runs
        ]

    def file_hold(self, run_id, key, author, body, path, line, created_at):
        if (run_id, key) in self._holds:
            return False
        self._holds[(run_id, key)] = HeldComment(
            run_id=run_id, key=key, author=author, body=body, path=path, line=line,
            created_at=created_at,
        )
        return True

    def attach_hold(self, run_id, key, item_id, step_id):
        self._holds[(run_id, key)] = replace(
            self._holds[(run_id, key)], item_id=item_id, step_id=step_id)

    def _hold_for_step(self, step_id):
        return next((h for h in self._holds.values() if h.step_id == step_id), None)

    def _holds_in_state(self, run_id, state):
        return sorted(
            (h for h in self._holds.values() if h.run_id == run_id and h.state == state),
            key=lambda h: (h.created_at, h.key),
        )

    def approved_holds(self, run_id):
        return self._holds_in_state(run_id, "approved")

    def open_holds(self, run_id):
        return self._holds_in_state(run_id, HELD)

    def _transition_hold(self, hold, target):
        if hold is None:
            raise StoreError("no such held comment")
        if not can_transition(hold.state, target):
            raise StoreError("held comment is %s; cannot become %s" % (hold.state, target))
        self._holds[(hold.run_id, hold.key)] = replace(
            hold, state=target, decided_at=self._now())

    def hold_of_step(self, step_id):
        return self._hold_for_step(step_id)

    def decide_hold(self, step_id, state):
        self._transition_hold(self._hold_for_step(step_id), state)

    def update_hold_body(self, run_id, key, body):
        hold = self._holds.get((run_id, key))
        if hold is None or hold.state != HELD:
            raise StoreError("no open held comment for %s" % ((run_id, key),))
        self._holds[(run_id, key)] = replace(hold, body=body)

    def mark_hold_dispatched(self, run_id, key):
        self._transition_hold(self._holds.get((run_id, key)), DISPATCHED)

    def feedback_cutoff(self, pr):
        row = self._feedback_cutoffs.get(pr)
        return (row[0], row[1]) if row else None

    def save_feedback_cutoff(self, pr, cutoff, cutoff_head):
        self._feedback_cutoffs[pr] = (cutoff, cutoff_head, self._now())

    def pool_updated_heads(self, pr):
        return sorted(h for (p, h) in self._pool_updates if p == pr)

    def record_pool_update(self, pr, head_sha):
        self._pool_updates.setdefault((pr, head_sha), self._now())

    def prune_pr_feedback_state(self, max_age_days):
        threshold = (
            datetime.datetime.fromisoformat(self._now()) - datetime.timedelta(days=max_age_days)
        ).isoformat()
        self._feedback_cutoffs = {
            k: v for k, v in self._feedback_cutoffs.items() if v[2] >= threshold}
        self._pool_updates = {k: v for k, v in self._pool_updates.items() if v >= threshold}

    def set_comments_handled_through(self, rid, value):
        self._runs = [
            replace(r, comments_handled_through=value) if r.id == rid else r
            for r in self._runs
        ]

    def close_run(self, rid, state="merged"):
        self._runs = [
            replace(r, state=state, closed_at=self._now()) if r.id == rid and r.is_open else r
            for r in self._runs
        ]

    def set_watched_step(self, tid, watched):
        meta = dict(self._get(tid).get("metadata") or {})
        meta["watched_step"] = watched
        self._get(tid)["metadata"] = meta

    def set_step_pass(self, tid, pid):
        self._get(tid)["pass_id"] = pid

    def children(self, item_id):
        return [self._to_node(b) for b in self._records.values() if b.get("parent") == item_id]

    def claimed_steps(self):
        return [
            self._to_node(b) for b in self._records.values()
            if b.get("type") == "step" and b.get("state") == "in_progress"
        ]

    def nodes_closed_since(self, since_date):
        result = []
        for b in self._records.values():
            if b.get("type") != "step" or b.get("state") != "done":
                continue
            closed_at = (b.get("closed_at") or "")[:10]
            if closed_at >= since_date:
                result.append(self._to_node(b))
        return result

    def closed_unretroed_items(self):
        result = []
        for b in self._records.values():
            if b.get("type") != "item" or b.get("state") != "done":
                continue
            labels = b.get("labels") or []
            if RETRO_ORIGIN_LABEL in labels or RETROED_LABEL in labels:
                continue
            result.append(self._to_node(b))
        return result

    def closed_unretroed_passes(self):
        result = []
        for p in self._passes:
            if p.state != "closed":
                continue
            item_rec = self._records.get(p.item)
            if item_rec is None or item_rec.get("state") == "done":
                continue
            if RETRO_ORIGIN_LABEL in self.labels_of(p.id) or RETROED_LABEL in self.labels_of(p.id):
                continue
            result.append(p)
        return result

    def last_n_closed_items(self, n):
        items = [
            b for b in self._records.values()
            if b.get("type") == "item" and b.get("state") == "done"
        ]
        items.sort(key=lambda b: b.get("closed_at") or "", reverse=True)
        return [self._to_node(b) for b in items[:n]]

    def steps_at_step(self, step):
        label = "stage:%s" % step
        return [self._to_node(b) for b in self._records.values()
                if b.get("type") == "step" and label in (b.get("labels") or [])]

    def delete(self, tid):
        for other_id, blockers in self._deps.items():
            if tid in blockers:
                other = self._records.get(other_id)
                if other and other.get("state") != "done":
                    other["dep_count"] = max(0, (other.get("dep_count") or 0) - 1)
        for rec in self._records.values():
            if rec.get("previous_step") == tid:
                rec["previous_step"] = None
            meta = rec.get("metadata") or {}
            if meta.get("watched_step") == tid:
                rec["metadata"] = dict(meta, watched_step=None)
            arts = meta.get("artifacts")
            if arts:
                kept = [
                    a for a in arts
                    if not (a.get("value") == tid
                            and a.get("type") in ("resolves", "resolved-by", "filed-from"))
                ]
                if len(kept) != len(arts):
                    rec["metadata"] = dict(rec.get("metadata") or {}, artifacts=kept)
        doomed_runs = {r.id for r in self._runs if r.item == tid}
        for key, hold in list(self._holds.items()):
            if hold.run_id in doomed_runs:
                del self._holds[key]
                continue
            if tid not in (hold.step_id, hold.item_id):
                continue
            if hold.state in ("held", "approved"):
                hold = replace(hold, state="withdrawn", decided_at=self._now())
            self._holds[key] = replace(
                hold,
                step_id=None if hold.step_id == tid else hold.step_id,
                item_id=None if hold.item_id == tid else hold.item_id,
            )
        self._labels.pop(tid, None)
        self._records.pop(tid, None)
        self._sessions.pop(tid, None)
        self._step_inputs.pop(tid, None)
        self._escapes = {k: e for k, e in self._escapes.items() if e.item != tid}
        self._deps.pop(tid, None)
        self._history.pop(tid, None)
        self._passes = [p for p in self._passes if p.item != tid]
        self._runs = [r for r in self._runs if r.item != tid]

    def discard_attempt(self, item):
        doomed_runs = {r.id for r in self._runs if r.item == item}
        self._holds = {k: h for k, h in self._holds.items() if h.run_id not in doomed_runs}
        for p in self.passes_of(item):
            self._labels.pop(p.id, None)
        self._runs = [r for r in self._runs if r.item != item]
        self._passes = [p for p in self._passes if p.item != item]
        self._escapes = {k: e for k, e in self._escapes.items() if e.item != item}
        self._history.pop(item, None)

    def add_project(
        self, identity, *, shortcode=None, local_path=None, remote=None, facets=None
    ):
        existing = self._projects.get(identity)
        merged = ProjectEntry(
            identity=identity,
            shortcode=shortcode if shortcode is not None else (existing.shortcode if existing else None),
            local_path=local_path if local_path is not None else (existing.local_path if existing else None),
            remote=remote if remote is not None else (existing.remote if existing else None),
            facets=tuple(facets) if facets is not None else (existing.facets if existing else ()),
        )
        self._projects[identity] = merged

    def get_project(self, identity):
        return self._projects.get(identity)

    def list_projects(self):
        return sorted(self._projects.values(), key=lambda p: p.identity)

    def remove_project(self, identity):
        if identity not in self._projects:
            raise KeyError("project not registered: %s" % identity)
        del self._projects[identity]
