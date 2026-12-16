from dataclasses import dataclass
from typing import FrozenSet, Optional

from lightcycle.application.errors import RouteUnavailable, UseCaseError
from lightcycle.application.flow.closing_disposition import closing_disposition
from lightcycle.application.flow.escapes import EscapeRecorder
from lightcycle.application.flow.engine_steps import (
    AUDIT_STEP, DAILY_SUMMARY_STEP, FINDINGS_STEP, HELD_COMMENT_ORIGIN_LABEL, HELD_COMMENT_STEP,
    LIFECYCLE_FAILURE_STEP, LIFECYCLE_ORIGIN_LABEL, MATERIAL_AUDIT_STEP,
    OVERTAKEN_COMMENTS_ORIGIN_LABEL, OVERTAKEN_COMMENTS_STEP, RETRO_ORIGIN_LABEL,
    SUMMARY_ORIGIN_LABEL, TRIAGE_HELD_COMMENT_STEP, engine_outcomes_for_node,
)
from lightcycle.application.feedback.hold_comment import pr_label
from lightcycle.domain.feedback import DEALT, NOTED, REJECTED, SUPERSEDED, WITHDRAWN
from lightcycle.domain.feedback import RETROED_LABEL
from lightcycle.domain.feedback.mention import MentionToken
from lightcycle.domain.flow.hooks import CI_FAILED_CAP
from lightcycle.application.flow.next_step import NextStepResolver
from lightcycle.application.flow.feedback_route import FeedbackRoute
from lightcycle.application.flow.passes import PassBook
from lightcycle.application.flow.refused_route import RefusedRoute
from lightcycle.application.flow.rebase_retries import earlier_rebase_retries, repeated_checks
from lightcycle.application.flow.schedule_completion import ScheduleCompletion
from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.work.close_item import (
    RELEASE_PENDING_LABEL, CloseItemInput, CloseItemUseCase,
)
from lightcycle.application.work.has_feedback import has_feedback
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.application.work.step_inputs import StepInputs
from lightcycle.application.work.pending_reflections import pass_reflection_count
from lightcycle.domain.contracts import StepContract
from lightcycle.domain.work import NodeSpec
from lightcycle.domain.work.review_verdict import REVIEW_VERDICT, ReviewVerdict
from lightcycle.domain.work.state import State

HOLD_OUTCOME_STATES = {
    "dealt": DEALT, "superseded": SUPERSEDED, "withdrawn": WITHDRAWN, "reject": REJECTED,
}
ENGINE_ONLY_HOLD_OUTCOMES = ("superseded", "withdrawn")

_AUTO_CLOSE_REASON = "auto-closed: all children done"


def _cap_note(fired, stage):
    cap = fired.cap
    rounds = fired.count + 1
    if cap.hook == CI_FAILED_CAP:
        return "%s reached: CI failed %d times at %s (cap %d)" % (cap.hook, rounds, stage, fired.limit)
    return "%s reached: %d review-rework rounds at %s (cap %d)" % (
        cap.hook, rounds, stage, fired.limit)


@dataclass(frozen=True)
class CompleteInput:
    step: str
    outcome: str
    note: Optional[str] = None
    merged_prs: FrozenSet[str] = frozenset()
    by_engine: bool = False
    via_stage: Optional[str] = None


@dataclass(frozen=True)
class ClosePlan:
    close: CloseItemInput
    findings: tuple


@dataclass(frozen=True)
class CompleteResponse:
    next_step: Optional[str]
    teardown_refusal: Optional[str] = None


class CompleteStepUseCase:
    def __init__(self, store, flow, worktrees, config):
        self._store = store
        self._flow = flow
        self._worktrees = worktrees
        self._config = config
        self._resolver = NextStepResolver(store, flow)
        self._passes = PassBook(store, flow)
        self._outputs = ItemOutputs(store, flow)
        self._inputs = StepInputs(store, flow, self._outputs)
        self._closer = CloseItemUseCase(store, worktrees)
        self._escapes = EscapeRecorder(store)
        self._refused_route = RefusedRoute(store)

    def _expected_assignee(self):
        return self._config.spawn_id() if self._config else None

    def execute(self, input: CompleteInput) -> CompleteResponse:
        t = self._store.get_node(input.step)
        repair = t.state == State.DONE
        if repair and t.outcome != input.outcome:
            return CompleteResponse(next_step=None)
        if not repair:
            self._refuse_other_than_refused_route(t, input)
        self._refuse_retired_approve(t, input)
        valid = engine_outcomes_for_node(self._store, t)
        if valid is not None and input.outcome not in valid:
            raise UseCaseError(
                "no transition for step=%s outcome=%s; not closing. Valid outcomes: %s."
                % (t.stage, input.outcome, ", ".join(valid))
            )
        if self._is_retro_origin(t):
            if t.stage == AUDIT_STEP:
                return self._complete_engine_audit(t, input, True, repair)
            if t.stage == MATERIAL_AUDIT_STEP:
                return self._complete_engine_audit(t, input, False, repair)
            if t.stage == FINDINGS_STEP:
                return self._complete(t, input, repair=repair)
        if self._is_summary_origin(t) and t.stage == DAILY_SUMMARY_STEP:
            return self._complete(t, input, repair=repair)
        if self._is_held_comment_origin(t) and t.stage == HELD_COMMENT_STEP:
            return self._complete_held_comment(t, input, repair)
        if self._is_held_comment_origin(t) and t.stage == TRIAGE_HELD_COMMENT_STEP:
            return self._complete_triage(t, input, repair)
        if self._is_lifecycle_origin(t) and t.stage == LIFECYCLE_FAILURE_STEP:
            return self._complete(t, input, repair=repair)
        if self._is_overtaken_origin(t) and t.stage == OVERTAKEN_COMMENTS_STEP:
            return self._complete(t, input, repair=repair)
        return self._complete_workflow(t, input, repair)

    def _refuse_other_than_refused_route(self, t, input: CompleteInput):
        refused = self._refused_route.outcome_of(t.id)
        if refused is None or refused == input.outcome:
            return
        watched = self._store.find_node(t.watched_step) if t.watched_step else None
        if watched is None:
            return
        raise UseCaseError(
            "%s has a refused %s close standing: retry lc done %s %s once what refused it is fixed, "
            "or park the step with lc set %s --state waiting; closing it %s would drop the "
            "request made to %s."
            % (t.id, refused, t.id, refused, t.id, input.outcome, t.watched_step)
        )

    def _is_lifecycle_origin(self, t):
        return LIFECYCLE_ORIGIN_LABEL in self._store.labels_of(t.item)

    def _is_overtaken_origin(self, t):
        return OVERTAKEN_COMMENTS_ORIGIN_LABEL in self._store.labels_of(t.item)

    def _is_held_comment_origin(self, t):
        return HELD_COMMENT_ORIGIN_LABEL in self._store.labels_of(t.item)

    def _is_retro_origin(self, t):
        return RETRO_ORIGIN_LABEL in self._store.labels_of(t.item)

    def _is_summary_origin(self, t):
        return SUMMARY_ORIGIN_LABEL in self._store.labels_of(t.item)

    def _refuse_retired_approve(self, t, input: CompleteInput):
        if (
            input.outcome == "approve" and t.stage == HELD_COMMENT_STEP
            and self._is_held_comment_origin(t)
        ):
            raise UseCaseError(
                "approve is retired: a reviewer's comment never drives the pipeline by approval. "
                "To act on it, agree what it should say, then post a PR comment%s; close this gate "
                "with lc done %s dealt, or reject to drop it."
                % (MentionToken(self._held_mention_token(t)).placement(), t.id)
            )

    def _held_mention_token(self, t):
        hold = self._store.hold_of_step(t.id)
        if hold is None:
            return None
        run = self._store.get_run(hold.run_id)
        origin = self._store.get_item(run.item)
        return self._flow.flow_for(origin).phase_mention_token(run.phase)

    def _complete_held_comment(self, t, input: CompleteInput, repair) -> CompleteResponse:
        if input.outcome in ENGINE_ONLY_HOLD_OUTCOMES and not input.by_engine:
            raise UseCaseError(
                "%s is closed by the engine only, when the thread is answered or the comment "
                "is deleted; close this gate with dealt or reject." % input.outcome
            )
        decided = HOLD_OUTCOME_STATES[input.outcome]

        def writes(_new):
            if not repair:
                self._store.decide_hold(t.id, decided)

        return self._complete(t, input, writes=writes, repair=repair)

    def _complete_triage(self, t, input: CompleteInput, repair) -> CompleteResponse:
        if input.outcome in HOLD_OUTCOME_STATES:
            return self._complete_held_comment(t, input, repair)
        if input.outcome == "asks":
            return self._complete_triage_asks(t, input, repair)
        return self._complete_triage_quiet(t, input, repair)

    def _complete_triage_asks(self, t, input: CompleteInput, repair) -> CompleteResponse:
        spec = None
        if not repair:
            spec = NodeSpec(stage=HELD_COMMENT_STEP, role="human", item=t.item, previous=t.id)

        def writes(gate):
            if gate is None:
                return
            hold = self._store.hold_of_step(t.id)
            self._store.attach_hold(hold.run_id, hold.key, t.item, gate)

        resp = self._complete(t, input, spec=spec, writes=writes, repair=repair)
        return CompleteResponse(next_step=None, teardown_refusal=resp.teardown_refusal)

    def _complete_triage_quiet(self, t, input: CompleteInput, repair) -> CompleteResponse:
        def writes(_new):
            if repair:
                return
            hold = self._store.hold_of_step(t.id)
            self._store.decide_hold(t.id, NOTED)
            run = self._store.get_run(hold.run_id)
            self._store.add_artifact(
                run.item, "quiet-comment",
                "%s %s on %s: %s" % (hold.author, hold.key, pr_label(run.pr), input.note or ""),
            )

        return self._complete(t, input, writes=writes, repair=repair)

    def _complete(
        self, t, input: CompleteInput, spec=None, writes=None, ends_pass=False, enrol=None,
        repair=False,
    ) -> CompleteResponse:
        plan = self._close_plan(t, input.outcome, spec is not None)
        runs = []
        refusal = None
        closed = False
        new = None
        with self._store.transaction():
            if not repair:
                won, new = self._store.complete_step_atomic(
                    input.step, input.outcome, self._expected_assignee(), spec)
                if not won:
                    self._refuse_if_claimed_elsewhere(input.step)
                    return CompleteResponse(next_step=None)
                if ends_pass:
                    runs = self._passes.close_in_transaction(t.item)
                    if runs:
                        self._store.label_add(t.item, RELEASE_PENDING_LABEL)
                if new and enrol:
                    enrol(new)
            self._write_outcome(t, input, repair)
            if writes:
                writes(new)
            if plan is not None and plan.findings:
                refusal = str(self._closer.record_refusal(plan.close.item, plan.findings))
            elif plan is not None:
                self._closer.close_in_transaction(plan.close)
                closed = True
        self._release(t.item, runs, closed)
        return CompleteResponse(next_step=new, teardown_refusal=refusal)

    def _refuse_if_claimed_elsewhere(self, step):
        current = self._store.get_node(step)
        if current.state == State.DONE:
            return
        raise UseCaseError(
            "%s is claimed by another worker; not closing it, nothing was stored." % step
        )

    def _write_outcome(self, t, input: CompleteInput, repair):
        marker = "outcome: %s" % input.outcome
        current = self._store.get_node(t.id)
        if not repair or marker not in (current.notes or "").splitlines():
            self._store.note(t.id, marker)
        if input.note and (not repair or not current.report):
            self._store.set_report(t.id, input.note)

    def _release(self, item, runs, closed):
        released = self._passes.release_runs(runs, self._worktrees)
        if closed:
            self._closer.release(item)
        elif runs and released:
            self._store.label_remove(item, RELEASE_PENDING_LABEL)

    def _close_plan(self, t, outcome, creates_next):
        if creates_next or not t.item:
            return None
        node = self._store.get_node(t.item)
        if node.type != "item":
            return None
        if any(c.state != State.DONE for c in self._store.children(t.item) if c.id != t.id):
            return None
        close = CloseItemInput(
            item=t.item, reason=_AUTO_CLOSE_REASON,
            disposition=closing_disposition(self._store, self._flow, node, t, outcome))
        return ClosePlan(close=close, findings=tuple(self._closer.teardown_findings(close)))

    def _complete_workflow(self, t, input: CompleteInput, repair) -> CompleteResponse:
        name = self._flow.workflow_for(t)
        if repair:
            return self._complete(
                t, input, writes=self._workflow_writes(t, input, None, True), repair=True)
        route = FeedbackRoute.watched_close(self._store, self._flow, t.id, input.outcome)
        if route is not None:
            return self._complete_routed(t, input, name, route)
        return self._complete_unrouted(t, input, name)

    def _complete_routed(self, t, input: CompleteInput, name, route) -> CompleteResponse:
        watched_id, watched_outcome = route
        if watched_id is None:
            self._refuse_unroutable(t, input, "%s watches no gate" % t.id)
        watched = self._store.find_node(watched_id)
        if watched is None:
            self._refuse_unroutable(t, input, "gate %s no longer exists" % watched_id)
        if watched.state == State.DONE:
            self._refuse_unroutable(
                t, input,
                "gate %s is already done (outcome %s)" % (watched_id, watched.outcome))
        with self._store.transaction():
            routed = self.execute(
                CompleteInput(step=watched_id, outcome=watched_outcome, note=input.note))
            if routed.next_step is None:
                raise UseCaseError(
                    "could not close %s with %s for %s; nothing was stored."
                    % (watched_id, watched_outcome, input.outcome)
                )
            response = self._complete_unrouted(t, input, name)
            self._refused_route.clear(t.id)
        return response

    def _refuse_unroutable(self, t, input: CompleteInput, why):
        with self._store.transaction():
            if t.state != State.WAITING:
                ParkStepUseCase(self._store).execute(ParkInput(
                    step=t.id,
                    observation="%s, so the %s close was not routed. Close note: %s"
                    % (why, input.outcome, input.note or "none"),
                    decision=(
                        "check whether a later step already made the change, then run "
                        "lc done %s done. If the change is still wanted, post it again as a "
                        "new comment on the item's open PR; if no PR is open or coming, file "
                        "a fix item with --caused-by %s" % (t.id, t.item)
                    ),
                ))
            self._refused_route.clear(t.id)
        raise RouteUnavailable(
            "%s, so nothing was routed for %s. %s is parked for a person; do nothing more "
            "with it." % (why, input.outcome, t.id)
        )

    def _complete_unrouted(self, t, input: CompleteInput, name) -> CompleteResponse:
        via = input.via_stage
        if via is None:
            self._refuse_repeated_rebase(t, input, name)
            transition = self._resolver.resolve(t, input.outcome, name)
            declared = self._flow.outcomes_for(t.stage, name)
        else:
            transition = self._flow.flow_next(via, input.outcome, name)
            declared = None
        if transition is None and declared and input.outcome not in declared:
            raise UseCaseError(
                "no transition for step=%s outcome=%s; not closing. "
                "Fix the flow or use a defined outcome." % (t.stage, input.outcome)
            )
        if transition is None and not self._flow.step_declared(t.stage, name):
            decision = (
                "no transition for step=%s outcome=%s; the workflow does not define %s"
                % (t.stage, input.outcome, t.stage)
            )
            observation = (
                "step '%s' completed with outcome '%s', but workflow '%s' has no route "
                "defined for it" % (t.stage, input.outcome, name)
            )
            ParkStepUseCase(self._store).execute(
                ParkInput(step=input.step, observation=observation, decision=decision)
            )
            return CompleteResponse(next_step=None)
        target = (
            StepContract.from_meta(self._flow.meta_for_step(transition.to_stage, name))
            if transition
            else None
        )
        with self._outputs.reading():
            present = self._outputs.present_types(t)
        missing = None if via is not None else StepContract.from_meta(
            self._flow.meta_for_step(t.stage, name)
        ).missing_outputs(present, target)
        if missing:
            raise UseCaseError(
                "cannot close %s: step '%s' must produce %s; none on the item. "
                "lc link the artifact first." % (input.step, t.stage, ", ".join(sorted(missing)))
            )
        ends_pass = self._passes.ends_pass(via or t.stage, input.outcome, name)
        if ends_pass:
            findings = self._passes.release_refusals(t.item, self._worktrees, input.merged_prs)
            if findings:
                return self._refuse_pass_end(t, input, findings)
        spec = self._resolver.spec_for(t, transition)

        def enrol(new):
            if transition:
                self._passes.enrol(t.item, new, transition.to_stage, name)

        fired = transition.escalation if transition and via is None else None
        response = self._complete(
            t, input, spec=spec, ends_pass=ends_pass, enrol=enrol,
            writes=self._workflow_writes(t, input, transition, name=name),
        )
        if fired is not None and response.next_step:
            self._store.note_condition(response.next_step, _cap_note(fired, t.stage))
        return response

    def _refuse_repeated_rebase(self, t, input: CompleteInput, name):
        retry = self._flow.load_flow(name).rebase_retry(t.stage)
        if retry is None or retry.failure_outcome is None:
            return
        if input.outcome not in retry.retry_outcomes:
            return
        repeated = repeated_checks(earlier_rebase_retries(self._store, self._flow, t), input.note)
        if not repeated:
            return
        named = ", ".join("check '%s' (step %s)" % (c, sid) for c, sid in repeated.items())
        raise UseCaseError(
            "cannot close %s %s: %s already closed %s in this run, and a second rebase only "
            "re-runs CI for the same answer. Close it %s instead."
            % (input.step, input.outcome, named, input.outcome, retry.failure_outcome)
        )

    def _workflow_writes(self, t, input: CompleteInput, transition, repair=False, name=None):
        def writes(new):
            ScheduleCompletion(self._store, self._flow).execute(t, input.outcome)
            if not repair:
                flow = self._flow.load_flow(name)
                definition = flow.step_def(t.stage)
                if definition.review:
                    self._store.replace_artifact(
                        t.id, REVIEW_VERDICT,
                        ReviewVerdict(definition.review, definition.phase).to_json(),
                        internal=True,
                    )
                if input.outcome in definition.sends_back:
                    self._escapes.record_change_request(flow, t, input.note)
            if repair:
                target = self._human_successor(t)
            elif new and transition and transition.to_role == "human":
                target = new
            else:
                target = None
            if target is not None and self._store.step_inputs(target) is None:
                self._inputs.freeze(self._store.get_node(target))

        return writes

    def _human_successor(self, t):
        return next(
            (c.id for c in self._store.children(t.item)
             if c.previous_step == t.id and c.role == "human" and c.state != State.DONE),
            None,
        )

    def _refuse_pass_end(self, t, input: CompleteInput, findings) -> CompleteResponse:
        text = "; ".join(findings)
        ParkStepUseCase(self._store).execute_once(
            ParkInput(
                step=input.step,
                observation="pass end refused: %s" % text,
                decision=(
                    "commit, push or discard the work named, then run lc done %s %s again"
                    % (input.step, input.outcome)
                ),
            )
        )
        message = (
            "cannot end the pass for %s: %s. Commit, push or discard that work, "
            "then complete %s again." % (t.item, text, input.step)
        )
        return CompleteResponse(next_step=None, teardown_refusal=message)

    def _complete_engine_audit(
        self, t, input: CompleteInput, mark_retroed: bool, repair,
    ) -> CompleteResponse:
        spec = None
        if input.outcome == "findings" and input.note and not repair:
            spec = NodeSpec(stage=FINDINGS_STEP, role="human", item=t.item, previous=t.id)

        def writes(fid):
            if mark_retroed:
                self._mark_retroed()
            if fid is not None:
                self._store.note(fid, "findings: lc show %s" % input.step)
                self._store.note(fid, input.note)

        resp = self._complete(t, input, spec=spec, writes=writes, repair=repair)
        return CompleteResponse(next_step=None, teardown_refusal=resp.teardown_refusal)

    def _mark_retroed(self):
        for item in self._store.closed_unretroed_items():
            if has_feedback(self._store, item):
                self._store.label_add(item.id, RETROED_LABEL)
        for pass_record in self._store.closed_unretroed_passes():
            if pass_reflection_count(self._store, pass_record) > 0:
                self._store.label_add(pass_record.id, RETROED_LABEL)
