import json

from lightcycle.application.flow.engine_steps import (
    AUDIT_STEP,
    DAILY_SUMMARY_STEP,
    FINDINGS_STEP,
    HELD_COMMENT_STEP,
    LIFECYCLE_FAILURE_STEP,
    MATERIAL_AUDIT_STEP,
    OVERTAKEN_COMMENTS_STEP,
    TRIAGE_HELD_COMMENT_STEP,
)
from lightcycle.domain.feedback.review_yield import (
    CAUSED_BY,
    FOUND_BY,
    REVIEW_FINDINGS,
    REWORK_DECISION,
    VIA_CHANGE_REQUEST,
    VIA_PR_COMMENT,
    latest_passing_verdict,
)
from lightcycle.domain.money import Cost
from lightcycle.domain.runs import prs_of
from lightcycle.domain.work import State
from lightcycle.domain.work.review_verdict import REVIEW_VERDICT, ReviewVerdict
from lightcycle.domain.workflows.identity import parse_pin
from lightcycle.ports.store import NodeNotFoundError

_ENGINE_STAGES = frozenset({
    AUDIT_STEP, MATERIAL_AUDIT_STEP, FINDINGS_STEP, DAILY_SUMMARY_STEP, HELD_COMMENT_STEP,
    TRIAGE_HELD_COMMENT_STEP, LIFECYCLE_FAILURE_STEP, OVERTAKEN_COMMENTS_STEP,
})

POST_MERGE = "post-merge"
REWORK = "rework"

BY_RECORD = "record"
BY_PIN = "pin"
BY_CURRENT = "current"

_NOT_REVIEW = "not-review"
_UNDECLARED = "undeclared"
_UNRESOLVED = "unresolved"


class _Stage:
    def __init__(self, workflow, stage):
        self.workflow = workflow
        self.stage = stage
        self.pass_outcomes = {}
        self.passes = 0
        self.prs = 0
        self.items = set()
        self.verdict_rows = []
        self.escape_rows = []

    def as_dict(self):
        reported = [r for r in self.verdict_rows if r["findings"] is not None]
        by_source = {}
        for row in self.escape_rows:
            key = row["source"] if row["kind"] == REWORK else POST_MERGE
            by_source[key] = by_source.get(key, 0) + 1
        cost = Cost()
        for row in self.verdict_rows:
            cost = cost + Cost.from_usd(row["cost_usd"])
        return {
            "workflow": self.workflow,
            "stage": self.stage,
            "pass_outcome": ", ".join(self.pass_outcomes),
            "verdicts": len(self.verdict_rows),
            "passes": self.passes,
            "rejections": len(self.verdict_rows) - self.passes,
            "items": len(self.items),
            "prs": self.prs,
            "cost_usd": cost.to_usd(),
            "findings": {
                "verdicts_with_findings": sum(1 for r in reported if r["findings"]),
                "verdicts_reporting_none": sum(1 for r in reported if not r["findings"]),
                "count": sum(len(r["findings"]) for r in reported),
            },
            "escapes": {"count": len(self.escape_rows), "by_source": by_source},
            "verdict_rows": self.verdict_rows,
            "escape_rows": self.escape_rows,
        }


class ReviewYieldUseCase:
    def __init__(self, store, flow):
        self._store = store
        self._flow = flow

    def execute(self, since):
        floor = since or ""
        self._loaded = {}
        stages = {}
        counts = {_NOT_REVIEW: 0, _UNDECLARED: 0, _UNRESOLVED: 0}
        unattributed_verdicts = []
        for step in self._store.nodes_closed_since(floor):
            if step.type != "step" or step.state != State.DONE or step.stage in _ENGINE_STAGES:
                continue
            verdict, resolution = self._classify(step)
            if verdict is not None:
                self._verdict_row(stages, step, verdict, resolution)
                continue
            findings = self._findings_of(step)
            if findings is None:
                counts[resolution] += 1
            else:
                unattributed_verdicts.append(self._unattributed_verdict_row(step, findings))
        unattributed = []
        for escape in self._rework_escapes(floor):
            group = self._group_of(stages, escape.verdict_step)
            row = {
                "kind": REWORK, "item": escape.item, "at": escape.at,
                "verdict_step": escape.verdict_step, "source": escape.source,
                "authors": escape.authors, "note": escape.note, "via": escape.via,
            }
            (unattributed if group is None else group.escape_rows).append(row)
        for item_id, artifact in self._store.artifacts_of_type(CAUSED_BY):
            self._post_merge(stages, unattributed, floor, item_id, artifact.value)
        ordered = sorted(stages.values(), key=lambda g: (g.workflow or "", g.stage))
        return {
            "since": since,
            "stages": [g.as_dict() for g in ordered],
            "unattributed_escapes": unattributed,
            "unattributed_verdicts": unattributed_verdicts,
            "undeclared_steps": counts[_UNDECLARED],
            "unresolved_steps": counts[_UNRESOLVED],
        }

    def _rework_escapes(self, floor):
        rows = self._store.escapes_since("")
        requests = [r for r in rows if r.via == VIA_CHANGE_REQUEST]
        folded = set()
        counted = []
        for row in rows:
            if row.via == VIA_PR_COMMENT:
                feedback = self._store.find_node(row.trigger_step)
                sent_back = [r for r in requests if r.closed_by_feedback(feedback)]
                if not sent_back:
                    continue
                row = row.narrowed_to(self._reworked_keys(row.trigger_step), rows)
                for request in sent_back:
                    folded.add(request.trigger_step)
                    row = row.with_rework_note(request)
            counted.append(row)
        return [r for r in counted if r.trigger_step not in folded and r.at[:10] >= floor]

    def _reworked_keys(self, feedback_step):
        return list(dict.fromkeys(
            a.label for a in self._store.item_artifacts(feedback_step)
            if a.type == REWORK_DECISION))

    def _classify(self, step):
        recorded = self._record_of(step)
        if recorded is not None:
            return recorded, BY_RECORD
        selection = self._flow.workflow_for(step)
        pinned = self._load(selection)
        if pinned is not None:
            return self._from_definition(pinned, step.stage, BY_PIN, _UNDECLARED)
        parsed = parse_pin(selection) if selection else None
        installed = self._load("%s/%s" % parsed[:2]) if parsed else None
        if installed is None:
            return None, _UNRESOLVED
        return self._from_definition(installed, step.stage, BY_CURRENT, _UNRESOLVED)

    def _from_definition(self, flow, stage, resolved_by, when_undeclared):
        if not flow.declared(stage):
            return None, when_undeclared
        definition = flow.step_def(stage)
        if not definition.review:
            return None, _NOT_REVIEW
        return ReviewVerdict(definition.review, definition.phase), resolved_by

    def _load(self, selection):
        if selection not in self._loaded:
            try:
                pin = self._flow.resolve_selection(selection) if selection is not None else None
                self._loaded[selection] = self._flow.load_flow(pin)
            except ValueError:
                self._loaded[selection] = None
        return self._loaded[selection]

    def _workflow_name(self, item):
        pin = self._store.item_workflow(item)
        parsed = parse_pin(pin) if pin else None
        return "%s/%s" % (parsed[0], parsed[1]) if parsed else pin

    def _group(self, stages, step, verdict):
        key = (self._workflow_name(step.item), step.stage)
        if key not in stages:
            stages[key] = _Stage(*key)
        stages[key].pass_outcomes.update(dict.fromkeys(verdict.pass_outcomes))
        return stages[key]

    def _record_of(self, step):
        for artifact in self._store.item_artifacts(step.id):
            if artifact.type == REVIEW_VERDICT:
                return ReviewVerdict.from_json(artifact.value)
        return None

    def _findings_of(self, step):
        for artifact in self._store.item_artifacts(step.id):
            if artifact.type == REVIEW_FINDINGS:
                return json.loads(artifact.value)
        return None

    def _unattributed_verdict_row(self, step, findings):
        return {
            "step": step.id, "item": step.item, "workflow": self._workflow_name(step.item),
            "stage": step.stage, "outcome": step.outcome, "closed_at": step.closed_at,
            "cost_usd": step.usage_cost_usd.to_usd(), "findings": findings,
        }

    def _verdict_row(self, stages, step, verdict, resolved_by):
        group = self._group(stages, step, verdict)
        if step.outcome in verdict.pass_outcomes:
            group.passes += 1
        group.verdict_rows.append({
            "step": step.id, "item": step.item, "pass": step.pass_id,
            "phase": verdict.phase, "outcome": step.outcome, "closed_at": step.closed_at,
            "cost_usd": step.usage_cost_usd.to_usd(), "findings": self._findings_of(step),
            "effort": step.effort, "resolved_by": resolved_by,
        })
        if step.item not in group.items:
            group.items.add(step.item)
            group.prs += prs_of(
                r for r in self._store.runs_of(step.item) if r.phase == verdict.phase
            )

    def _group_of(self, stages, verdict_step):
        try:
            step = self._store.get_node(verdict_step)
        except (KeyError, NodeNotFoundError):
            return None
        verdict, _resolution = self._classify(step)
        if verdict is None:
            return None
        return self._group(stages, step, verdict)

    def _passing_verdict(self, item):
        passed = {}
        for child in self._store.children(item):
            if getattr(child, "type", None) != "step" or child.state != State.DONE:
                continue
            verdict, _resolution = self._classify(child)
            if verdict is not None and child.outcome in verdict.pass_outcomes:
                passed[child.id] = (child, verdict)
        latest = latest_passing_verdict([child for child, _verdict in passed.values()])
        return passed[latest.id] if latest else (None, None)

    def _post_merge(self, stages, unattributed, floor, fix_item, source_item):
        try:
            fix = self._store.get_item(fix_item)
        except (KeyError, NodeNotFoundError):
            return
        if (fix.created_at or "")[:10] < floor:
            return
        found_by = next(
            (a.value for a in self._store.item_artifacts(fix_item) if a.type == FOUND_BY), None)
        step, verdict = self._passing_verdict(source_item)
        row = {
            "kind": POST_MERGE, "item": fix_item, "at": fix.created_at,
            "verdict_step": step.id if step else None, "linked_item": source_item,
            "found_by": found_by, "authors": None, "note": None, "via": None,
        }
        if step is None:
            unattributed.append(row)
            return
        self._group(stages, step, verdict).escape_rows.append(row)
