from dataclasses import dataclass
from typing import Optional

from lightcycle.application.errors import UseCaseError
from lightcycle.application.setup.project_registry import ProjectRegistry
from lightcycle.application.work.resolve_project_ref import resolve_project_ref
from lightcycle.domain.feedback.review_yield import (
    CAUSED_BY,
    FOUND_BY,
    REVIEW_FINDINGS,
    REWORK_DECISION,
    parse_findings,
    parse_rework_decision,
)
from lightcycle.domain.guidance.guidance import parse_citation
from lightcycle.domain.runs import RUN_FIELDS
from lightcycle.domain.work import State
from lightcycle.domain.work.item_attach import ITEM_ATTACH, ItemAttach
from lightcycle.domain.work.review_verdict import REVIEW_VERDICT
from lightcycle.domain.workspace.isolation import has_worktrees_component
from lightcycle.ports.store import NodeNotFoundError, ProjectResolutionError


GUIDANCE_CITED = "guidance-cited"


@dataclass(frozen=True)
class LinkArtifactInput:
    item: str
    atype: str
    value: str
    label: Optional[str] = None
    replace: bool = False
    kind: Optional[str] = None
    internal: bool = False
    step: Optional[str] = None
    producer: Optional[str] = None


class LinkArtifactUseCase:
    def __init__(self, store, flow):
        self._store = store
        self._flow = flow

    def execute(self, input: LinkArtifactInput) -> None:
        if input.atype == "stack":
            raise UseCaseError("stacked PRs are no longer supported")
        if input.value == "":
            raise UseCaseError(
                "empty value for '%s' on '%s' is refused - attach has no way to store or "
                "clear a blank artifact" % (input.atype, input.item)
            )
        if self._store.default_kind_for(input.atype) == "filepath":
            self._refuse_context_artifact_on_step(input)
            self._validate_spec(input.item, input.value)
        if input.atype in RUN_FIELDS:
            self._route_to_run(input)
            return
        if input.atype == GUIDANCE_CITED:
            self._record_citation(input)
            return
        if input.atype in (CAUSED_BY, FOUND_BY):
            raise UseCaseError(
                "'%s' is set when creating or editing an item: use `lc new item --%s` or "
                "`lc set <item> --%s`" % (input.atype, input.atype, input.atype)
            )
        if input.atype == REVIEW_VERDICT:
            raise UseCaseError(
                "'%s' is written by the engine when a review step closes; it cannot be attached"
                % input.atype
            )
        if input.atype == REVIEW_FINDINGS:
            self._record_findings(input)
            return
        if input.atype == REWORK_DECISION:
            self._record_rework_decision(input)
            return
        node_type = self._store.type_of(input.item)
        if node_type is None:
            raise UseCaseError("unknown node '%s'" % input.item)
        if input.atype == "repo" and node_type == "step":
            raise UseCaseError(
                "'%s' is a step - repo belongs to its item '%s'"
                % (input.item, self._store.get_node(input.item).item)
            )
        with self._store.transaction():
            self._write(input)
            if node_type == "item" and input.atype != "repo":
                self._record_producer(input)
        if input.atype == "repo":
            self._derive_project_if_unset(input.item, input.value)

    def _write(self, input):
        if input.replace:
            self._store.replace_artifact(
                input.item, input.atype, input.value, input.label,
                internal=input.internal, kind=input.kind,
            )
        else:
            self._refuse_if_duplicate(input)
            self._store.add_artifact(
                input.item, input.atype, input.value, input.label,
                internal=input.internal, kind=input.kind,
            )

    def _record_producer(self, input):
        producer = self._step_of_item(input.producer, input.item)
        if producer is None:
            return
        attached = ItemAttach.of(input.atype, input.label, input.value)
        self._store.add_artifact(producer.id, ITEM_ATTACH, attached.record(), internal=True)

    def _record_citation(self, input):
        step_id = input.item
        try:
            node = self._store.get_node(step_id)
        except (KeyError, NodeNotFoundError):
            node = None
        if node is None or node.type != "step":
            raise UseCaseError(
                "'%s' is not a step - guidance-cited attaches to the step that was "
                "delivered the guidance" % step_id
            )
        existing = self._store.item_artifacts(step_id)
        delivered = []
        for a in existing:
            if a.type == "guidance-delivered":
                delivered = [i for i in a.value.split("\n") if i]
        if not delivered:
            raise UseCaseError(
                "step '%s' was delivered no guidance entries, so there is nothing to cite - "
                "do not attach guidance-cited" % step_id
            )
        ids = parse_citation(input.value)
        if not ids:
            raise UseCaseError(
                "guidance-cited on '%s' names no entry id - pass the delivered ids as a "
                "comma-separated list" % step_id
            )
        undelivered = [i for i in ids if i not in delivered]
        if undelivered:
            raise UseCaseError(
                "guidance-cited on '%s' names %s which were not delivered to that step - "
                "delivered: %s; cite only entries from the guidance section in your prompt"
                % (step_id, ", ".join(undelivered), ", ".join(delivered))
            )
        for a in existing:
            if a.type == GUIDANCE_CITED:
                raise UseCaseError(
                    "step '%s' already has a guidance-cited record (%s) - cite once; "
                    "the first record stands"
                    % (step_id, ", ".join(i for i in a.value.split("\n") if i))
                )
        self._store.add_artifact(
            step_id, GUIDANCE_CITED, "\n".join(ids), input.label,
            internal=True, kind=input.kind,
        )

    def _record_findings(self, input):
        step_id = input.item
        try:
            node = self._store.get_node(step_id)
        except (KeyError, NodeNotFoundError):
            node = None
        if node is None or node.type != "step":
            raise UseCaseError(
                "'%s' is not a step - review-findings attaches to the review step" % step_id
            )
        if not self._flow.flow_for(node).step_def(node.stage).review:
            raise UseCaseError(
                "step '%s' (%s) is not a review step - its step file declares no review: key"
                % (step_id, node.stage)
            )
        try:
            parse_findings(input.value)
        except ValueError as e:
            raise UseCaseError("%s" % e)
        exists = any(a.type == REVIEW_FINDINGS for a in self._store.item_artifacts(step_id))
        if exists and not input.replace:
            raise UseCaseError(
                "step '%s' already has review-findings - pass --replace to overwrite them"
                % step_id
            )
        write = self._store.replace_artifact if exists else self._store.add_artifact
        write(step_id, REVIEW_FINDINGS, input.value, input.label, internal=True, kind=input.kind)

    def _record_rework_decision(self, input):
        step_id = input.item
        try:
            node = self._store.get_node(step_id)
        except (KeyError, NodeNotFoundError):
            node = None
        if node is None or node.type != "step":
            raise UseCaseError(
                "'%s' is not a step - rework-decision attaches to the feedback step" % step_id
            )
        flow = self._flow.flow_for(node)
        targets = {flow.step_def(s).pr_feedback for s in flow.steps()}
        if node.stage not in targets:
            raise UseCaseError(
                "step '%s' (%s) is not a feedback step - no stage declares it as its "
                "pr_feedback target" % (step_id, node.stage)
            )
        if node.state != State.RUNNING:
            raise UseCaseError(
                "step '%s' is not running - a rework-decision is recorded by the live "
                "feedback pass before it closes" % step_id
            )
        if not input.label:
            raise UseCaseError(
                "rework-decision on '%s' needs a --label naming the comment key" % step_id
            )
        try:
            parse_rework_decision(input.value)
        except ValueError as e:
            raise UseCaseError("%s" % e)
        exists = any(
            a.type == REWORK_DECISION and a.label == input.label
            for a in self._store.item_artifacts(step_id)
        )
        if exists and not input.replace:
            raise UseCaseError(
                "step '%s' already has a rework-decision labeled '%s' - pass --replace to "
                "overwrite it" % (step_id, input.label)
            )
        write = self._store.replace_artifact if exists else self._store.add_artifact
        write(step_id, REWORK_DECISION, input.value, input.label, internal=True, kind=input.kind)

    def _derive_project_if_unset(self, item, repo):
        try:
            node = self._store.get_item(item)
        except NodeNotFoundError:
            return
        if node.project:
            return
        try:
            derived = resolve_project_ref(self._store, repo)
        except UseCaseError:
            return
        self._store.edit_node(item, project=derived)

    def _refuse_if_duplicate(self, input):
        exists = any(
            a.type == input.atype and a.label == input.label
            for a in self._store.item_artifacts(input.item)
        )
        if exists:
            labeled = " labeled '%s'" % input.label if input.label else ""
            raise UseCaseError(
                "'%s' already has a '%s' artifact%s - pass --replace to overwrite it, "
                "or a different --label to attach another"
                % (input.item, input.atype, labeled)
            )

    def _route_to_run(self, input):
        run = self._run_for(input)
        if input.atype == "pr":
            self._set_pr(run, input.value)
        elif input.atype == "branch":
            self._store.set_branch(run.id, input.value)
        else:
            self._store.set_comments_handled_through(run.id, input.value)

    def _run_for(self, input):
        node = self._store.get_node(input.item)
        if node.type == "step":
            raise UseCaseError(
                "'%s' is a step; '%s' attaches to an item's open phase run - pass the item id"
                % (input.item, input.atype)
            )
        if node.type != "item":
            raise UseCaseError("'%s' is not an item (type=%s)" % (input.item, node.type))
        acting = self._acting_step(input)
        run = self._current_run(input.item, acting)
        if run is None:
            scope = ""
            if acting is not None and self._flow.phase_for(acting) is not None:
                scope = " for phase '%s'" % self._flow.phase_for(acting)
            raise UseCaseError(
                "item '%s' has no open phase run%s to attach '%s' to"
                % (input.item, scope, input.atype)
            )
        return run

    def _set_pr(self, run, value):
        if run.pr != value:
            self._store.record_pr_pin(run.id, value, None)
        else:
            self._store.set_pr(run.id, value)

    def _acting_step(self, input):
        return self._step_of_item(input.step, input.item)

    def _step_of_item(self, step_id, item):
        if not step_id:
            return None
        try:
            step = self._store.get_node(step_id)
        except KeyError:
            return None
        if step.type != "step" or step.item != item:
            return None
        return step

    def _current_run(self, item, acting=None):
        if acting is not None and self._flow.phase_for(acting) is not None:
            return self._store.current_run(item, self._flow.phase_for(acting))
        open_runs = self._store.open_runs_of(item)
        if not open_runs:
            return None
        if len(open_runs) == 1:
            return open_runs[-1]
        phase = self._active_phase(item)
        return next((r for r in reversed(open_runs) if r.phase == phase), open_runs[-1])

    def _active_phase(self, item):
        for child in self._store.children(item):
            if getattr(child, "type", None) == "step" and child.state != State.DONE:
                return self._flow.phase_for(child)
        return None

    def _refuse_context_artifact_on_step(self, input):
        node_type = self._store.type_of(input.item)
        if node_type is None:
            raise UseCaseError("unknown node '%s'" % input.item)
        if node_type != "step":
            return
        item = self._store.get_node(input.item).item
        raise UseCaseError(
            "'%s' is a step; '%s' is a context artifact and attaches to its item - pass '%s'"
            % (input.item, input.atype, item)
        )

    def _validate_spec(self, item, value):
        if has_worktrees_component(value):
            raise UseCaseError(
                "spec artifact '%s' points into a worktree checkout ('.worktrees' in the path) - "
                "worktrees are disposable; attach the repo-relative path in the specs repo instead"
                % value
            )
        mismatch = self._spec_project_mismatch(item, value)
        if mismatch is not None:
            raise UseCaseError("spec artifact '%s' %s" % (value, mismatch))

    def _spec_project_mismatch(self, item, value):
        leading = value.split("/", 1)[0]
        repo_value = self._store.get_item(item).repo
        if repo_value is None:
            return None
        registry = ProjectRegistry(self._store)
        try:
            repo_project = registry.find(repo_value)
        except ProjectResolutionError:
            return None
        try:
            leading_project = registry.find(leading)
        except ProjectResolutionError:
            return "leading directory '%s' is not a registered project (item's repo project is '%s')" % (
                leading, repo_project.identity,
            )
        if leading_project.identity != repo_project.identity:
            return "leading directory '%s' resolves to project '%s', not the item's repo project '%s'" % (
                leading, leading_project.identity, repo_project.identity,
            )
        return None
