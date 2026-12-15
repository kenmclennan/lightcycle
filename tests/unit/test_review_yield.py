from tests.support.store_seed import held_comment, seed_hold_state
import dataclasses
import datetime
import json
import os
import tempfile
import unittest
from unittest import mock
from tests.support.null_collaborators import NoopWorktrees

from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter
from lightcycle.adapters.workflow_source import WorkflowSourceAdapter
from lightcycle.application.errors import UseCaseError
from lightcycle.application.feedback.review_yield import ReviewYieldUseCase
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.flow.escapes import EscapeRecorder
from lightcycle.application.flow.refuse_unexplained_send_back import RefuseUnexplainedSendBackUseCase
from lightcycle.application.pool.dispatch_pr_feedback import DispatchPrFeedbackUseCase
from lightcycle.application.services.flow import FlowService
from lightcycle.application.work.link_artifact import LinkArtifactInput, LinkArtifactUseCase
from lightcycle.application.work.link_source import LinkSourceUseCase
from lightcycle.domain.feedback import ReviewEscape
from lightcycle.domain.feedback.review_yield import (
    classify_source,
    parse_findings,
)
from lightcycle.domain.money import Cost
from lightcycle.domain.work.artifact import Artifact
from lightcycle.domain.work.outputs import classify_step_rows
from lightcycle.domain.work import State
from lightcycle.ports.github import Comment
from tests.support.fake_fs import flow_from_metas
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.unit.test_dispatch_pr_feedback import _FlowAdapter as _BaseFlowAdapter, plant_pr


class _FlowAdapter(_BaseFlowAdapter):
    def step_declared(self, stage, name=None):
        return self._flow.declared(stage)

_METAS = {
    "writer": {"model": "sonnet", "step": "write-code", "routes": {"done": "review-code"},
               "phase": "code"},
    "reviewer": {"model": "sonnet", "step": "review-code",
                 "routes": {"done": "await-merge", "rejected": "write-code"},
                 "phase": "code", "review": "done"},
    "gate": {"step": "await-merge", "phase": "code", "sends-back": "changes, conflicted",
             "routes": {"changes": "write-code", "merged": "cleanup", "conflicted": "write-code"},
             "on_pr_feedback": "handle-feedback", "on_mention_token": "@lc"},
    "handle-feedback": {"model": "sonnet", "step": "handle-feedback",
                        "routes": {"done": "await-merge"}, "phase": "code"},
}
_FLOW = flow_from_metas(_METAS)
_TRUST = dict(trusted_authors=lambda: frozenset({"ken"}), review_bots=lambda: frozenset({"ken"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "CMT", held_triage_timeout=lambda: 0, wall_clock=lambda: 0.0,
              poll_epoch=lambda: 0, unread_note_polls=lambda: 3)


_SEVERAL_FLOW = flow_from_metas(dict(
    _METAS,
    reviewer={"model": "sonnet", "step": "review-code", "phase": "code",
              "review": "next, complete",
              "routes": {"next": "write-code", "complete": "await-merge",
                         "rejected": "write-code"}},
))


class _Rig:
    def __init__(self, flow=_FLOW, workflow=None):
        self.flow = flow
        self.store = FakeStore()
        self.item = self.store.create_item("feature", "d", workflow=workflow)
        self.rid = plant_pr(self.store, self.item, "https://github.com/x/y/pull/1", phase="code")
        self.complete = CompleteStepUseCase(self.store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)
        self.current = self.store.create_step(stage="write-code", role="agent", item=self.item)

    def done(self, outcome, note=None):
        finished = self.current
        self.current = self.complete.execute(
            CompleteInput(step=finished, outcome=outcome, note=note)).next_step
        return finished

    def to_gate(self):
        self.done("done")
        return self.done("done")


def _unrecord(store, *items):
    for item in items:
        for step in store.children(item):
            store.remove_artifact(step.id, "review-verdict")


def _records_of(store, step):
    return [a for a in store.item_artifacts(step) if a.type == "review-verdict"]


class _PinnedFlows(_FlowAdapter):
    def __init__(self, flows):
        super().__init__(_FLOW)
        self.flows = flows

    def resolve_selection(self, selector):
        return selector if "@" in selector else "%s@new" % selector

    def load_flow(self, name=None, project=None):
        if name not in self.flows:
            raise ValueError("workflow %r not found" % name)
        return self.flows[name]


class TestFlowParsing(unittest.TestCase):
    def test_review_and_sends_back_are_read_onto_the_step_def(self):
        self.assertEqual(_FLOW.step_def("review-code").review, ("done",))
        self.assertEqual(_FLOW.step_def("await-merge").sends_back, ("changes", "conflicted"))

    def test_absent_keys_give_empty(self):
        sd = _FLOW.step_def("write-code")
        self.assertEqual(sd.review, ())
        self.assertEqual(sd.sends_back, ())

    def test_two_stages_bound_to_one_step_file_both_inherit(self):
        flow = flow_from_metas({
            "a": {"model": "sonnet", "step": "first", "routes": {"done": "second"},
                  "review": "done"},
        })
        self.assertEqual(flow.step_def("first").review, ("done",))


class TestClassifySource(unittest.TestCase):
    trusted = frozenset({"ken"})

    def test_no_authors_is_unknown(self):
        self.assertEqual(classify_source([], self.trusted), "unknown")

    def test_one_trusted_one_bot_one_other(self):
        self.assertEqual(classify_source(["ken"], self.trusted), "trusted")
        self.assertEqual(classify_source(["copilot[bot]"], self.trusted), "bot")
        self.assertEqual(classify_source(["stranger"], self.trusted), "other")

    def test_mixed_classes(self):
        self.assertEqual(classify_source(["ken", "copilot[bot]"], self.trusted), "mixed")

    def test_casing_is_folded(self):
        self.assertEqual(classify_source(["KEN"], self.trusted), "trusted")
        self.assertEqual(classify_source(["Copilot[BOT]"], self.trusted), "bot")


class TestParseFindings(unittest.TestCase):
    good = {"severity": "critical", "kind": "correctness", "file": "a.py", "line": 3,
            "summary": "one line"}

    def _refused(self, **change):
        element = dict(self.good, **change)
        with self.assertRaises(ValueError):
            parse_findings(json.dumps([element]))

    def test_a_valid_array_and_an_empty_array(self):
        self.assertEqual(parse_findings(json.dumps([self.good])), [self.good])
        self.assertEqual(parse_findings("[]"), [])

    def test_null_file_and_line_are_valid(self):
        parse_findings(json.dumps([dict(self.good, file=None, line=None)]))

    def test_each_rule_broken_once(self):
        self._refused(extra="x")
        self._refused(severity="")
        self._refused(kind=3)
        self._refused(summary="two\nlines")
        self._refused(file=None, line=3)
        self._refused(line="3")
        self._refused(line=0)
        self._refused(file=7)
        broken = dict(self.good)
        del broken["kind"]
        with self.assertRaises(ValueError):
            parse_findings(json.dumps([broken]))

    def test_a_layer_key_is_refused_as_an_unknown_key(self):
        for layer in (2, None):
            with self.assertRaises(ValueError) as ctx:
                parse_findings(json.dumps([dict(self.good, layer=layer)]))
            self.assertEqual(str(ctx.exception), "review-findings[0] has unknown key(s) layer")

    def test_not_an_array_or_not_json_is_refused(self):
        with self.assertRaises(ValueError):
            parse_findings("{}")
        with self.assertRaises(ValueError):
            parse_findings("nope")


class TestAttachFindings(unittest.TestCase):
    def setUp(self):
        self.rig = _Rig()
        self.uc = LinkArtifactUseCase(self.rig.store, _FlowAdapter(_FLOW))
        self.rig.done("done")
        self.review = self.rig.current
        self.good = json.dumps([{"severity": "low", "kind": "style", "file": None,
                                 "line": None, "summary": "nit"}])

    def _attach(self, step, value, replace=False):
        self.uc.execute(LinkArtifactInput(
            item=step, atype="review-findings", value=value, replace=replace))

    def test_stored_as_an_internal_artifact_of_the_step(self):
        self._attach(self.review, self.good)
        found = [a for a in self.rig.store.item_artifacts(self.review)
                 if a.type == "review-findings"]
        self.assertEqual([(a.value, a.internal) for a in found], [(self.good, True)])

    def test_a_non_review_step_is_refused(self):
        with self.assertRaises(UseCaseError):
            self._attach(self.rig.store.children(self.rig.item)[0].id, self.good)

    def test_an_invalid_shape_stores_nothing(self):
        with self.assertRaises(UseCaseError):
            self._attach(self.review, "[{}]")
        self.assertEqual(
            [a for a in self.rig.store.item_artifacts(self.review)
             if a.type == "review-findings"], [])

    def test_a_second_attach_needs_replace(self):
        self._attach(self.review, self.good)
        with self.assertRaises(UseCaseError):
            self._attach(self.review, "[]")
        self._attach(self.review, "[]", replace=True)
        values = [a.value for a in self.rig.store.item_artifacts(self.review)
                  if a.type == "review-findings"]
        self.assertEqual(values, ["[]"])

    def test_the_source_link_types_cannot_be_attached(self):
        for atype in ("caused-by", "found-by"):
            with self.assertRaises(UseCaseError):
                self.uc.execute(LinkArtifactInput(item=self.rig.item, atype=atype, value="x"))


class TestChangeRequestEscapes(unittest.TestCase):
    def setUp(self):
        self.rig = _Rig()

    def _rows(self):
        return self.rig.store.escapes_since("")

    def test_worked_example_records_one_escape_against_the_passing_verdict(self):
        self.rig.done("done")
        self.rig.done("rejected")
        self.rig.done("done")
        verdict = self.rig.done("done")
        gate = self.rig.current
        self.assertEqual(self._rows(), [])
        self.rig.done("changes", note="rename the thing")
        (row,) = self._rows()
        self.assertEqual(
            (row.trigger_step, row.verdict_step, row.via, row.note, row.source, row.item),
            (gate, verdict, "change-request", "rename the thing", "unknown", self.rig.item))

    def test_changes_before_any_pass_records_nothing(self):
        gate = self.rig.store.create_step(stage="await-merge", role="human", item=self.rig.item)
        CompleteStepUseCase(self.rig.store, _FlowAdapter(_FLOW), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=gate, outcome="changes", note="early"))
        self.assertEqual(self._rows(), [])

    def test_a_rejection_alone_is_not_a_pass(self):
        self.rig.done("done")
        self.rig.done("rejected")
        self.assertEqual(self._rows(), [])

    def test_a_second_pass_then_second_changes_names_the_later_verdict(self):
        self.rig.to_gate()
        self.rig.done("changes", note="one")
        self.rig.done("done")
        later = self.rig.done("done")
        self.rig.done("changes", note="two")
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].verdict_step, later)
        self.assertNotEqual(rows[0].verdict_step, later)

    def test_replaying_the_completion_adds_no_row(self):
        self.rig.to_gate()
        gate = self.rig.current
        self.rig.done("changes", note="one")
        CompleteStepUseCase(self.rig.store, _FlowAdapter(_FLOW), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=gate, outcome="changes", note="one"))
        self.assertEqual(len(self._rows()), 1)

    def test_an_outcome_that_does_not_send_back_records_nothing_and_does_no_recorder_work(self):
        self.rig.to_gate()
        gate = self.rig.current
        with mock.patch.object(EscapeRecorder, "_record") as recorder:
            self.rig.complete.execute(CompleteInput(step=gate, outcome="merged"))
        recorder.assert_not_called()
        self.assertEqual(self._rows(), [])

    def test_a_stage_with_no_review_in_its_run_records_nothing(self):
        flow = flow_from_metas({
            "w": {"model": "sonnet", "step": "write-code", "routes": {"done": "await-merge"},
                  "phase": "code"},
            "g": {"step": "await-merge", "phase": "code", "sends-back": "changes",
                  "routes": {"changes": "write-code"}},
        })
        store = FakeStore()
        item = store.create_item("f", "d")
        plant_pr(store, item, "https://github.com/x/y/pull/9", phase="code")
        complete = CompleteStepUseCase(store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)
        first = store.create_step(stage="write-code", role="agent", item=item)
        gate = complete.execute(CompleteInput(step=first, outcome="done")).next_step
        complete.execute(CompleteInput(step=gate, outcome="changes"))
        self.assertEqual(store.escapes_since(""), [])


class TestPrCommentEscapes(unittest.TestCase):
    def _dispatch(self, comments, author="ken"):
        rig = _Rig()
        gate = rig.to_gate()
        gate_step = rig.current
        gh = FakeGitHub(push_time=1000.0, timed_comments=comments)
        uc = DispatchPrFeedbackUseCase(
            rig.store, gh, _FlowAdapter(_FLOW), rig.complete, **_TRUST)
        uc.execute()
        return rig, gate, gate_step

    def _mention(self, ts, author="ken"):
        return (ts, Comment(author=author, body="@lc fix it", is_top_level=True,
                            id=str(ts), created_at=ts))

    def _inline(self, ts, author="ken"):
        return (ts, Comment(author=author, body="rename", is_top_level=False, path="a.py",
                            line=3, id=str(ts), created_at=ts))

    def test_a_mention_dispatched_to_rework_records_an_escape_from_a_trusted_author(self):
        rig, verdict_gate, gate_step = self._dispatch([self._mention(1500.0)])
        (row,) = rig.store.escapes_since("")
        feedback = [s for s in rig.store.children(rig.item) if s.stage == "handle-feedback"]
        self.assertEqual(len(feedback), 1)
        self.assertEqual((row.trigger_step, row.via, row.source, row.authors),
                         (feedback[0].id, "pr-comment", "trusted", "ken"))
        self.assertIn("1500.0", row.note)

    def test_an_inline_thread_dispatched_to_rework_records_an_escape(self):
        rig, _verdict, _gate = self._dispatch([self._inline(1500.0)])
        (row,) = rig.store.escapes_since("")
        self.assertEqual(row.source, "trusted")

    def test_an_approved_held_comment_records_an_escape_from_an_other_author(self):
        rig = _Rig()
        rig.to_gate()
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention(1500.0, "mallory")])
        uc = DispatchPrFeedbackUseCase(rig.store, gh, _FlowAdapter(_FLOW), rig.complete, **_TRUST)
        uc.execute()
        self.assertEqual(rig.store.escapes_since(""), [])
        held = held_comment(rig.store, rig.rid, "mention:1500.0")
        seed_hold_state(rig.store, held.step_id, "approved")
        uc.execute()
        (row,) = rig.store.escapes_since("")
        self.assertEqual((row.via, row.source, row.authors), ("pr-comment", "other", "mallory"))

    def test_no_row_when_the_review_has_not_passed(self):
        store = FakeStore()
        item = store.create_item("f", "d")
        plant_pr(store, item, "https://github.com/x/y/pull/2", phase="code")
        store.create_step(stage="await-merge", role="human", item=item)
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention(1500.0)])
        complete = CompleteStepUseCase(store, _FlowAdapter(_FLOW), worktrees=NoopWorktrees(), config=None)
        DispatchPrFeedbackUseCase(store, gh, _FlowAdapter(_FLOW), complete, **_TRUST).execute()
        self.assertEqual(store.escapes_since(""), [])
        self.assertEqual(
            len([s for s in store.children(item) if s.stage == "handle-feedback"]), 1)

    def test_a_store_failure_after_create_step_leaves_no_step_artifact_or_row(self):
        rig = _Rig()
        rig.to_gate()
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention(1500.0)])
        uc = DispatchPrFeedbackUseCase(rig.store, gh, _FlowAdapter(_FLOW), rig.complete, **_TRUST)
        with mock.patch.object(rig.store, "record_escape", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                uc.execute()
        self.assertEqual(
            [s for s in rig.store.children(rig.item) if s.stage == "handle-feedback"], [])
        self.assertEqual(rig.store.escapes_since(""), [])


_ROUTED_FLOW = flow_from_metas(dict(
    _METAS,
    **{"handle-feedback": dict(
        _METAS["handle-feedback"],
        routes={"done": "await-merge", "rework": ""},
        on_pr_feedback_route="rework  changes",
    )},
))


class TestCommentReworkCountsOnce(unittest.TestCase):
    def _dispatched(self):
        rig = _Rig(_ROUTED_FLOW)
        rig.to_gate()
        gate = rig.current
        comment = Comment(
            author="ken", body="@lc fix it", is_top_level=True, id="7", created_at=1500.0)
        gh = FakeGitHub(push_time=1000.0, timed_comments=[(1500.0, comment)])
        DispatchPrFeedbackUseCase(
            rig.store, gh, _FlowAdapter(_ROUTED_FLOW), rig.complete, **_TRUST).execute()
        (feedback,) = [s for s in rig.store.children(rig.item) if s.stage == "handle-feedback"]
        return rig, gate, feedback.id

    def _close(self, rig, step, outcome, note=None):
        rig.complete.execute(CompleteInput(step=step, outcome=outcome, note=note))

    def _report(self, rig, since=None, flows=None):
        flows = flows or _FlowAdapter(_ROUTED_FLOW)
        return ReviewYieldUseCase(rig.store, flows).execute(since)

    def _escape_rows(self, rig, since=None):
        return [r for s in self._report(rig, since)["stages"] for r in s["escape_rows"]]

    def test_a_routed_comment_rework_is_one_escape(self):
        rig, _gate, feedback = self._dispatched()

        self._close(rig, feedback, "rework", "why")

        self.assertEqual(
            sorted(e.via for e in rig.store.escapes_since("")), ["change-request", "pr-comment"])
        (stage,) = self._report(rig)["stages"]
        (row,) = stage["escape_rows"]
        self.assertEqual(
            (row["via"], row["source"], row["authors"], row["note"]),
            ("pr-comment", "trusted", "ken", "mention:7\nwhy"))
        self.assertEqual(stage["escapes"], {"count": 1, "by_source": {"trusted": 1}})

    def test_a_gate_closed_while_the_feedback_step_is_open_is_one_escape(self):
        rig, gate, feedback = self._dispatched()

        self._close(rig, gate, "changes", "why")

        self.assertEqual([r["via"] for r in self._escape_rows(rig)], ["pr-comment"])

        self._close(rig, feedback, "done")

        self.assertEqual([r["via"] for r in self._escape_rows(rig)], ["pr-comment"])

    def test_a_change_request_at_a_gate_the_feedback_step_does_not_watch_is_its_own_escape(self):
        rig, _gate, _feedback = self._dispatched()

        rig.done("changes", note="watched")
        rig.to_gate()
        rig.done("changes", note="unwatched")

        self.assertEqual(
            [(r["via"], r["note"]) for r in self._escape_rows(rig)],
            [("pr-comment", "mention:7\nwatched"), ("change-request", "unwatched")])

    def test_a_change_request_after_the_feedback_step_closed_is_its_own_escape(self):
        rig, gate, feedback = self._dispatched()

        self._close(rig, feedback, "done")
        self._close(rig, gate, "changes", "later")

        self.assertEqual(
            [(r["via"], r["note"]) for r in self._escape_rows(rig)],
            [("change-request", "later")])

    def test_a_comment_that_sends_nothing_back_is_no_escape(self):
        rig, _gate, feedback = self._dispatched()

        self._close(rig, feedback, "done")

        self.assertEqual([e.via for e in rig.store.escapes_since("")], ["pr-comment"])
        report = self._report(rig)
        (stage,) = report["stages"]
        self.assertEqual(stage["escapes"], {"count": 0, "by_source": {}})
        self.assertEqual(report["unattributed_escapes"], [])

    def test_a_comment_awaiting_its_decision_is_not_counted(self):
        rig, _gate, _feedback = self._dispatched()

        self.assertEqual([e.via for e in rig.store.escapes_since("")], ["pr-comment"])
        self.assertEqual(self._escape_rows(rig), [])

    def test_an_answered_comment_then_a_reworked_one_is_one_escape(self):
        rig, _gate, answered = self._dispatched()
        self._close(rig, answered, "done")
        comment = Comment(
            author="ken", body="@lc and this", is_top_level=True, id="8", created_at=1600.0)
        gh = FakeGitHub(push_time=1000.0, timed_comments=[(1600.0, comment)])
        DispatchPrFeedbackUseCase(
            rig.store, gh, _FlowAdapter(_ROUTED_FLOW), rig.complete, **_TRUST).execute()
        (reworked,) = [
            s.id for s in rig.store.children(rig.item)
            if s.stage == "handle-feedback" and s.id != answered]

        self._close(rig, reworked, "rework", "why")

        self.assertEqual(
            [(r["via"], r["note"]) for r in self._escape_rows(rig)],
            [("pr-comment", "mention:8\nwhy")])

    def test_a_change_request_at_the_feedback_close_instant_is_folded(self):
        rig, _gate, feedback = self._dispatched()
        self._close(rig, feedback, "rework", "why")
        (request,) = [e for e in rig.store.escapes_since("") if e.via == "change-request"]
        instant = datetime.datetime.fromisoformat(request.at).astimezone(datetime.timezone.utc)

        rig.store._records[feedback]["closed_at"] = instant.isoformat()

        self.assertEqual([r["via"] for r in self._escape_rows(rig)], ["pr-comment"])

    def test_a_routed_and_a_direct_rework_count_two(self):
        rig, _gate, feedback = self._dispatched()
        self._close(rig, feedback, "rework", "why")
        (rig.current,) = [
            s.id for s in rig.store.children(rig.item)
            if s.stage == "write-code" and s.state != State.DONE]

        rig.to_gate()
        rig.done("changes", note="direct")

        (stage,) = self._report(rig)["stages"]
        self.assertEqual(
            [(r["via"], r["note"]) for r in stage["escape_rows"]],
            [("pr-comment", "mention:7\nwhy"), ("change-request", "direct")])
        self.assertEqual(
            stage["escapes"], {"count": 2, "by_source": {"trusted": 1, "unknown": 1}})

    def test_a_folded_rework_across_the_since_boundary_stays_in_the_comments_window(self):
        rig = _Rig(_ROUTED_FLOW)
        verdict = rig.to_gate()
        gate = rig.current
        feedback = rig.store.create_step(stage="handle-feedback", role="agent", item=rig.item)
        rig.store.set_watched_step(feedback, gate)
        rig.store._records[feedback]["closed_at"] = "2026-10-01T09:00:01+00:00"
        for trigger, via, at in (
            (feedback, "pr-comment", "2026-09-30T12:00:00+00:00"),
            (gate, "change-request", "2026-10-01T09:00:00+00:00"),
        ):
            rig.store.record_escape(ReviewEscape(
                trigger_step=trigger, item=rig.item, run_id=rig.rid, verdict_step=verdict,
                via=via, at=at, note="n", source="unknown", authors=None))

        self.assertEqual(self._escape_rows(rig, "2026-10-01"), [])
        self.assertEqual(
            [r["via"] for r in self._escape_rows(rig, "2026-09-30")], ["pr-comment"])

    def test_a_folded_rework_with_no_resolvable_verdict_is_listed_once(self):
        rig, _gate, feedback = self._dispatched()
        self._close(rig, feedback, "rework", "why")
        _unrecord(rig.store, rig.item)

        report = self._report(rig, flows=_PinnedFlows({}))

        self.assertEqual([r["via"] for r in report["unattributed_escapes"]], ["pr-comment"])


_BOTH_TRUSTED = dict(_TRUST, trusted_authors=lambda: frozenset({"ken", "helper[bot]"}))


class TestEscapeNamesOnlyReworkedComments(unittest.TestCase):
    def _rig(self):
        rig = _Rig(_ROUTED_FLOW)
        rig.to_gate()
        return rig

    def _dispatch(self, rig, *comments):
        before = {s.id for s in rig.store.children(rig.item)}
        timed = [
            (float(ts), Comment(
                author=author, body="@lc fix it", is_top_level=True, id=cid,
                created_at=float(ts)))
            for cid, author, ts in comments]
        gh = FakeGitHub(push_time=1000.0, timed_comments=timed)
        DispatchPrFeedbackUseCase(
            rig.store, gh, _FlowAdapter(_ROUTED_FLOW), rig.complete, **_BOTH_TRUSTED).execute()
        (feedback,) = [
            s.id for s in rig.store.children(rig.item)
            if s.stage == "handle-feedback" and s.id not in before]
        return feedback

    def _batch(self):
        rig = self._rig()
        step = self._dispatch(rig, ("7", "ken", 1500), ("8", "helper[bot]", 1501))
        return rig, step

    def _decide(self, rig, step, *keys):
        for key in keys:
            rig.store.add_artifact(step, "rework-decision", '{"sha": "a"}', key, internal=True)

    def _close(self, rig, step, outcome, note=None):
        rig.complete.execute(CompleteInput(step=step, outcome=outcome, note=note))

    def _report(self, rig):
        return ReviewYieldUseCase(rig.store, _FlowAdapter(_ROUTED_FLOW)).execute(None)

    def _rows(self, rig):
        return [r for s in self._report(rig)["stages"] for r in s["escape_rows"]]

    def _reported(self, rig):
        (row,) = self._rows(rig)
        return row["source"], row["authors"], row["note"]

    def test_only_the_reworked_comments_author_and_source_are_reported(self):
        rig, step = self._batch()
        self._decide(rig, step, "mention:8")

        self._close(rig, step, "rework", "why")

        self.assertEqual(self._reported(rig), ("bot", "helper[bot]", "mention:8\nwhy"))
        (stage,) = self._report(rig)["stages"]
        self.assertEqual(stage["escapes"]["by_source"], {"bot": 1})

    def test_reworked_comments_of_different_classes_stay_mixed(self):
        rig, step = self._batch()
        self._decide(rig, step, "mention:8", "mention:7")

        self._close(rig, step, "rework", "why")

        self.assertEqual(
            self._reported(rig), ("mixed", "helper[bot],ken", "mention:7\nmention:8\nwhy"))

    def test_a_batch_with_no_recorded_decision_is_reported_whole(self):
        rig, step = self._batch()

        self._close(rig, step, "rework", "why")

        self.assertEqual(
            self._reported(rig), ("mixed", "helper[bot],ken", "mention:7\nmention:8\nwhy"))

    def test_a_decision_naming_an_unstored_comment_adds_no_author(self):
        rig, step = self._batch()
        self._decide(rig, step, "mention:99")
        self._close(rig, step, "rework", "why")

        self.assertEqual(self._reported(rig), ("unknown", None, "mention:99\nwhy"))

        rig, step = self._batch()
        self._decide(rig, step, "mention:99", "mention:7")
        self._close(rig, step, "rework", "why")

        self.assertEqual(
            self._reported(rig), ("trusted", "ken", "mention:7\nmention:99\nwhy"))

    def test_a_carried_over_rework_names_its_own_author(self):
        rig = self._rig()
        first = self._dispatch(rig, ("7", "helper[bot]", 1500))
        self._close(rig, first, "done")
        second = self._dispatch(rig, ("8", "ken", 1600))
        self._decide(rig, second, "mention:7")

        self._close(rig, second, "rework", "why")

        self.assertEqual(self._reported(rig), ("bot", "helper[bot]", "mention:7\nwhy"))

    def test_a_gate_closed_by_a_person_narrows_to_the_recorded_decisions(self):
        rig, step = self._batch()
        self._decide(rig, step, "mention:8")

        rig.done("changes", note="human")

        self.assertEqual(self._reported(rig), ("bot", "helper[bot]", "mention:8\nhuman"))

    def test_a_row_stored_without_comments_is_reported_as_stored(self):
        rig = _Rig(_ROUTED_FLOW)
        verdict = rig.to_gate()
        gate = rig.current
        feedback = rig.store.create_step(stage="handle-feedback", role="agent", item=rig.item)
        rig.store.set_watched_step(feedback, gate)
        self._decide(rig, feedback, "mention:8")
        for trigger, via, note, source, authors in (
            (feedback, "pr-comment", "mention:7\nmention:8", "mixed", "helper[bot],ken"),
            (gate, "change-request", "why", "unknown", None),
        ):
            rig.store.record_escape(ReviewEscape(
                trigger_step=trigger, item=rig.item, run_id=rig.rid, verdict_step=verdict,
                via=via, at="2026-10-01T09:00:00+00:00", note=note, source=source,
                authors=authors))

        self.assertEqual(
            self._reported(rig), ("mixed", "helper[bot],ken", "mention:7\nmention:8\nwhy"))

    def test_the_stored_row_keeps_the_whole_batch(self):
        rig, step = self._batch()
        self._decide(rig, step, "mention:8")
        self._close(rig, step, "rework", "why")

        self._report(rig)

        (row,) = [e for e in rig.store.escapes_since("") if e.via == "pr-comment"]
        self.assertEqual(
            (row.note, row.authors, row.source),
            ("mention:7\nmention:8", "helper[bot],ken", "mixed"))
        self.assertEqual(json.loads(row.comments), [
            {"key": "mention:7", "author": "ken", "source": "trusted"},
            {"key": "mention:8", "author": "helper[bot]", "source": "bot"},
        ])


class TestLinkSources(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.source = self.store.create_item("source", "d")
        self.fix = self.store.create_item("fix", "d")
        self.step = self.store.create_step(stage="write-code", role="agent", item=self.source)
        self.uc = LinkSourceUseCase(self.store)

    def _caused(self, item):
        return [a.value for a in self.store.item_artifacts(item) if a.type == "caused-by"]

    def test_repeated_links_are_stored_internally(self):
        other = self.store.create_item("other", "d")
        self.uc.execute(self.fix, [self.source, other], "audit")
        self.assertEqual(self._caused(self.fix), [self.source, other])
        found = [a for a in self.store.item_artifacts(self.fix) if a.type == "found-by"]
        self.assertEqual([(a.value, a.internal) for a in found], [("audit", True)])

    def test_unknown_step_and_self_links_are_refused(self):
        with self.assertRaises(UseCaseError):
            self.uc.execute(self.fix, ["nope"], None)
        with self.assertRaises(UseCaseError) as step_err:
            self.uc.execute(self.fix, [self.step], None)
        self.assertIn(self.source, str(step_err.exception))
        with self.assertRaises(UseCaseError):
            self.uc.execute(self.fix, [self.fix], None)
        self.assertEqual(self._caused(self.fix), [])

    def test_found_by_with_whitespace_or_too_long_is_refused(self):
        with self.assertRaises(UseCaseError):
            self.uc.execute(self.fix, None, "user report")
        with self.assertRaises(UseCaseError):
            self.uc.execute(self.fix, None, "x" * 41)

    def test_set_replaces_the_whole_set_and_unset_clears(self):
        other = self.store.create_item("other", "d")
        self.uc.execute(self.fix, [self.source], None)
        self.uc.execute(self.fix, [other], None)
        self.assertEqual(self._caused(self.fix), [other])
        self.uc.execute(self.fix, None, "driver")
        self.assertEqual(self._caused(self.fix), [other])
        self.uc.execute(self.fix, None, None, ("caused-by", "found-by"))
        self.assertEqual(self._caused(self.fix), [])
        self.assertEqual(
            [a for a in self.store.item_artifacts(self.fix) if a.type == "found-by"], [])


class TestReviewYield(unittest.TestCase):
    def _setup(self):
        rig = _Rig()
        rig.done("done")
        rejected = rig.done("rejected")
        rig.done("done")
        passed = rig.done("done")
        return rig, rejected, passed

    def _report(self, rig, since=None):
        return ReviewYieldUseCase(rig.store, _FlowAdapter(_FLOW)).execute(since)

    def test_counts_verdicts_passes_rejections_and_cost(self):
        rig, rejected, passed = self._setup()
        report = self._report(rig)
        (stage,) = report["stages"]
        self.assertEqual((stage["stage"], stage["pass_outcome"]), ("review-code", "done"))
        self.assertEqual((stage["verdicts"], stage["passes"], stage["rejections"]), (2, 1, 1))
        self.assertEqual(stage["cost_usd"], sum(r["cost_usd"] for r in stage["verdict_rows"]))
        self.assertEqual(
            {k for k in stage["verdict_rows"][0]},
            {"step", "item", "pass", "phase", "outcome", "closed_at", "cost_usd", "findings", "effort",
             "resolved_by"})

    def test_a_stored_finding_with_a_layer_key_is_counted_and_returned_unchanged(self):
        rig = _Rig()
        rig.done("done")
        stored = {"severity": "low", "kind": "style", "file": None, "line": None,
                  "summary": "nit", "layer": 2}
        rig.store.add_artifact(rig.current, "review-findings", json.dumps([stored]))
        rig.done("rejected")
        (stage,) = self._report(rig)["stages"]
        self.assertEqual((stage["rejections"], stage["findings"]["count"]), (1, 1))
        self.assertEqual([r["findings"] for r in stage["verdict_rows"]], [[stored]])

    def test_verdict_rows_carry_effort(self):
        rig, rejected, passed = self._setup()
        rig.store.set_effort(rejected, "low")
        (stage,) = self._report(rig)["stages"]
        efforts = {r["step"]: r["effort"] for r in stage["verdict_rows"]}
        self.assertEqual(efforts, {rejected: "low", passed: None})
        self.assertEqual((stage["verdicts"], stage["passes"], stage["rejections"]), (2, 1, 1))

    def test_cost_is_summed_across_verdict_rows(self):
        rig, rejected, passed = self._setup()
        real = rig.store.nodes_closed_since

        def priced(since):
            return [
                dataclasses.replace(s, usage_cost_usd=Cost.from_usd(0.25))
                if s.stage == "review-code" else s
                for s in real(since)
            ]

        with mock.patch.object(rig.store, "nodes_closed_since", side_effect=priced):
            stage = self._report(rig)["stages"][0]
        self.assertEqual(stage["cost_usd"], 0.5)
        self.assertEqual(stage["cost_usd"], sum(r["cost_usd"] for r in stage["verdict_rows"]))

    def test_findings_are_counted_and_absent_ones_are_not(self):
        rig, rejected, passed = self._setup()
        findings = [{"severity": "high", "kind": "bug", "file": "a.py", "line": 1,
                     "summary": "s"}]
        rig.store.add_artifact(rejected, "review-findings", json.dumps(findings), internal=True)
        rig.store.add_artifact(passed, "review-findings", "[]", internal=True)
        stage = self._report(rig)["stages"][0]["findings"]
        self.assertEqual(stage, {"verdicts_with_findings": 1, "verdicts_reporting_none": 1,
                                 "count": 1})

    def test_a_change_request_escape_is_attributed_with_its_source(self):
        rig, rejected, passed = self._setup()
        rig.done("changes", note="please")
        stage = self._report(rig)["stages"][0]
        self.assertEqual(stage["escapes"], {"count": 1, "by_source": {"unknown": 1}})
        (row,) = stage["escape_rows"]
        self.assertEqual(
            (row["kind"], row["verdict_step"], row["via"], row["note"]),
            ("rework", passed, "change-request", "please"))

    def test_a_post_merge_link_is_attributed_to_the_latest_passing_verdict(self):
        rig, rejected, passed = self._setup()
        fix = rig.store.create_item("fix", "d")
        LinkSourceUseCase(rig.store).execute(fix, [rig.item], "runtime")
        report = self._report(rig)
        stage = report["stages"][0]
        (row,) = stage["escape_rows"]
        self.assertEqual(
            (row["kind"], row["item"], row["linked_item"], row["found_by"],
             row["verdict_step"]),
            ("post-merge", fix, rig.item, "runtime", passed))
        self.assertEqual(stage["escapes"]["by_source"], {"post-merge": 1})
        self.assertEqual(report["unattributed_escapes"], [])

    def test_a_link_to_an_unreviewed_item_is_unattributed_not_dropped(self):
        rig, _r, _p = self._setup()
        unreviewed = rig.store.create_item("never reviewed", "d")
        fix = rig.store.create_item("fix", "d")
        LinkSourceUseCase(rig.store).execute(fix, [unreviewed], None)
        report = self._report(rig)
        self.assertEqual(report["stages"][0]["escapes"]["count"], 0)
        (row,) = report["unattributed_escapes"]
        self.assertEqual((row["item"], row["linked_item"], row["found_by"]),
                         (fix, unreviewed, None))

    def test_steps_whose_stage_the_flow_does_not_declare_are_counted_not_dropped(self):
        rig, _r, _p = self._setup()
        _unrecord(rig.store, rig.item)
        report = ReviewYieldUseCase(rig.store, _FlowAdapter(flow_from_metas({
            "x": {"model": "sonnet", "step": "other", "routes": {"done": "more"}},
        }))).execute(None)
        self.assertEqual(report["stages"], [])
        self.assertEqual(report["undeclared_steps"], 4)

    def test_mixed_window_counts_declared_and_undeclared(self):
        rig, _r, _p = self._setup()
        odd = rig.store.create_step(stage="mystery", role="agent", item=rig.item)
        rig.store.complete_step_atomic(odd, "done", None, None)
        report = self._report(rig)
        self.assertEqual(report["stages"][0]["verdicts"], 2)
        self.assertEqual(report["undeclared_steps"], 1)

    def test_the_since_boundary_day_is_included_and_the_day_before_is_not(self):
        rig, rejected, passed = self._setup()
        for step_id, stamp in ((rejected, "2026-10-01T00:00:01+01:00"),
                               (passed, "2026-09-30T23:59:59+01:00")):
            rig.store._records[step_id]["closed_at"] = stamp
        others = [s.id for s in rig.store.children(rig.item)
                  if s.stage == "review-code" and s.id not in (rejected, passed)]
        for step_id in others:
            rig.store._records[step_id]["closed_at"] = "2026-09-01T00:00:00+01:00"
        report = self._report(rig, "2026-10-01")
        self.assertEqual([r["step"] for r in report["stages"][0]["verdict_rows"]], [rejected])

    def test_the_json_shape_has_every_binding_key(self):
        rig, _r, _p = self._setup()
        report = self._report(rig, "2026-01-01")
        self.assertEqual(
            set(report), {"since", "stages", "unattributed_escapes", "unattributed_verdicts",
                          "undeclared_steps", "unresolved_steps"})
        self.assertEqual(
            set(report["stages"][0]),
            {"workflow", "stage", "pass_outcome", "verdicts", "passes", "rejections", "cost_usd",
             "findings", "escapes", "verdict_rows", "escape_rows", "items", "prs"})
        self.assertEqual(
            set(report["stages"][0]["findings"]),
            {"verdicts_with_findings", "verdicts_reporting_none", "count"})
        self.assertEqual(set(report["stages"][0]["escapes"]), {"count", "by_source"})
        json.dumps(report)


class TestSeveralPassOutcomes(unittest.TestCase):
    def _rig(self):
        rig = _Rig(_SEVERAL_FLOW)
        rig.done("done")
        planned = rig.done("next")
        rig.done("done")
        rejected = rig.done("rejected")
        rig.done("done")
        completed = rig.done("complete")
        return rig, planned, rejected, completed

    def test_every_listed_outcome_counts_as_a_pass(self):
        rig, _planned, _rejected, _completed = self._rig()
        (stage,) = ReviewYieldUseCase(
            rig.store, _FlowAdapter(_SEVERAL_FLOW)).execute(None)["stages"]
        self.assertEqual(stage["pass_outcome"], "next, complete")
        self.assertEqual((stage["verdicts"], stage["passes"], stage["rejections"]), (3, 2, 1))

    def test_findings_on_a_listed_outcome_are_not_rejections(self):
        rig, planned, rejected, completed = self._rig()
        for step in (planned, rejected, completed):
            rig.store.add_artifact(
                step, "review-findings", json.dumps([_finding()]), internal=True)
        (stage,) = ReviewYieldUseCase(
            rig.store, _FlowAdapter(_SEVERAL_FLOW)).execute(None)["stages"]
        self.assertEqual((stage["rejections"], stage["findings"]["count"]), (1, 3))

    def test_an_escape_names_the_latest_listed_pass(self):
        rig, _planned, _rejected, completed = self._rig()
        rig.done("changes", note="rename the thing")
        (row,) = rig.store.escapes_since("")
        self.assertEqual(row.verdict_step, completed)

    def test_a_post_merge_escape_finds_an_earlier_listed_outcome(self):
        rig = _Rig(_SEVERAL_FLOW)
        rig.done("done")
        planned = rig.done("next")
        fix = rig.store.create_item("fix", "d")
        LinkSourceUseCase(rig.store).execute(fix, [rig.item], None)
        report = ReviewYieldUseCase(rig.store, _FlowAdapter(_SEVERAL_FLOW)).execute(None)
        (row,) = report["stages"][0]["escape_rows"]
        self.assertEqual(row["verdict_step"], planned)


def _finding(**extra):
    element = {"severity": "low", "kind": "style", "file": None, "line": None, "summary": "nit"}
    return dict(element, **extra)


class TestPrFigures(unittest.TestCase):
    def _rig(self):
        rig = _Rig()
        rig.store.close_run(rig.rid, "merged")
        return rig

    def _verdict(self, rig, outcome, findings):
        rig.done("done")
        LinkArtifactUseCase(rig.store, _FlowAdapter(_FLOW)).execute(LinkArtifactInput(
            item=rig.current, atype="review-findings", value=json.dumps(findings)))
        rig.done(outcome)

    def _stage(self, rig):
        report = ReviewYieldUseCase(rig.store, _FlowAdapter(_FLOW)).execute(None)
        (stage,) = report["stages"]
        return stage

    def test_three_rejections_on_one_run_are_one_pr_for_one_item(self):
        rig = self._rig()
        for _ in range(3):
            self._verdict(rig, "rejected", [_finding()])
        stage = self._stage(rig)
        self.assertEqual((stage["rejections"], stage["prs"], stage["items"]), (3, 1, 1))

    def test_a_passing_verdict_adds_findings_but_no_rejection(self):
        rig = self._rig()
        self._verdict(rig, "done", [_finding()])
        stage = self._stage(rig)
        self.assertEqual((stage["rejections"], stage["findings"]["count"]), (0, 1))


class TestVerdictRecord(unittest.TestCase):
    def test_closing_a_review_step_records_its_pass_outcomes_and_phase(self):
        rig = _Rig()
        rig.done("done")
        review = rig.done("done")
        self.assertEqual(
            [(json.loads(a.value), a.internal) for a in _records_of(rig.store, review)],
            [({"pass": ["done"], "phase": "code"}, True)])

    def test_a_non_review_step_or_a_repair_close_records_nothing_more(self):
        rig = _Rig()
        write = rig.done("done")
        review = rig.done("done")
        self.assertEqual(len(_records_of(rig.store, review)), 1)
        for step in (write, review):
            rig.complete.execute(CompleteInput(step=step, outcome="done"))
        self.assertEqual(_records_of(rig.store, write), [])
        self.assertEqual(len(_records_of(rig.store, review)), 1)
        rig.store.remove_artifact(review, "review-verdict")
        rig.complete.execute(CompleteInput(step=review, outcome="done"))
        self.assertEqual(_records_of(rig.store, review), [])

    def test_attach_refuses_review_verdict(self):
        rig = _Rig()
        rig.done("done")
        review = rig.done("done")
        before = _records_of(rig.store, review)
        with self.assertRaises(UseCaseError) as ctx:
            LinkArtifactUseCase(rig.store, _FlowAdapter(_FLOW)).execute(LinkArtifactInput(
                item=review, atype="review-verdict", value="{}", replace=True))
        self.assertEqual(
            str(ctx.exception),
            "'review-verdict' is written by the engine when a review step closes; "
            "it cannot be attached")
        self.assertEqual(_records_of(rig.store, review), before)

    def test_a_verdict_record_is_bookkeeping_not_a_record(self):
        verdict = Artifact(type="review-verdict", value="{}", internal=True)
        reflection = Artifact(type="reflection", value="r", internal=True)
        outputs, records = classify_step_rows([verdict, reflection], frozenset({"review-verdict"}))
        self.assertEqual((outputs, records), ([], [reflection]))


class TestPrunedPins(unittest.TestCase):
    def _reviewed(self):
        rig = _Rig(workflow="o/w@old")
        rig.done("done")
        review = rig.done("done")
        return rig, review

    def _report(self, rig, flows):
        return ReviewYieldUseCase(rig.store, _PinnedFlows(flows)).execute(None)

    def test_a_recorded_verdict_is_counted_when_no_workflow_loads(self):
        rig, _review = self._reviewed()
        report = self._report(rig, {})
        (stage,) = report["stages"]
        self.assertEqual(
            (stage["verdicts"], stage["passes"], stage["verdict_rows"][0]["resolved_by"]),
            (1, 1, "record"))
        self.assertEqual(report["unresolved_steps"], 1)

    def test_an_unrecorded_verdict_is_counted_from_the_installed_version(self):
        rig, review = self._reviewed()
        _unrecord(rig.store, rig.item)
        report = self._report(rig, {"o/w@new": _FLOW})
        (row,) = report["stages"][0]["verdict_rows"]
        self.assertEqual((row["step"], row["resolved_by"]), (review, "current"))
        self.assertEqual(report["unresolved_steps"], 0)

    def test_a_pinned_version_that_loads_wins_over_the_installed_one(self):
        rig, _review = self._reviewed()
        _unrecord(rig.store, rig.item)
        (stage,) = self._report(rig, {"o/w@old": _FLOW, "o/w@new": _SEVERAL_FLOW})["stages"]
        self.assertEqual(
            (stage["pass_outcome"], stage["verdict_rows"][0]["resolved_by"]), ("done", "pin"))

    def test_a_step_with_findings_that_nothing_resolves_is_listed_as_unattributed(self):
        rig = _Rig()
        rig.done("done")
        rejected = rig.done("rejected")
        rig.done("done")
        rig.done("done")
        rig.store.add_artifact(rejected, "review-findings", json.dumps([_finding()]), internal=True)
        _unrecord(rig.store, rig.item)
        report = self._report(rig, {})
        (row,) = report["unattributed_verdicts"]
        self.assertEqual(
            (row["step"], row["item"], row["stage"], row["outcome"], row["findings"]),
            (rejected, rig.item, "review-code", "rejected", [_finding()]))
        self.assertEqual(
            set(row),
            {"step", "item", "workflow", "stage", "outcome", "closed_at", "cost_usd", "findings"})
        self.assertEqual(report["unresolved_steps"], 3)
        self.assertEqual(report["stages"], [])

    def test_a_window_mixing_resolvable_and_unresolvable_steps_counts_each_once(self):
        rig, review = self._reviewed()
        odd = rig.store.create_step(stage="mystery", role="agent", item=rig.item)
        rig.store.complete_step_atomic(odd, "done", None, None)
        gone = rig.store.create_item("gone", "d", workflow="p/x@gone")
        plant_pr(rig.store, gone, "https://github.com/x/y/pull/2", phase="code")
        rig.current = rig.store.create_step(stage="write-code", role="agent", item=gone)
        rig.done("done")
        rig.done("done")
        _unrecord(rig.store, rig.item, gone)
        report = self._report(rig, {"o/w@old": _FLOW})
        (stage,) = report["stages"]
        self.assertEqual([r["step"] for r in stage["verdict_rows"]], [review])
        self.assertEqual((report["unresolved_steps"], report["undeclared_steps"]), (2, 1))
        self.assertEqual(report["unattributed_verdicts"], [])

    def test_escapes_against_a_pruned_pin_verdict_are_attributed(self):
        rig = _Rig()
        review = rig.to_gate()
        rig.done("changes", note="rename")
        fix = rig.store.create_item("fix", "d")
        LinkSourceUseCase(rig.store).execute(fix, [rig.item], None)
        report = self._report(rig, {})
        (stage,) = report["stages"]
        self.assertEqual(
            sorted((r["kind"], r["verdict_step"]) for r in stage["escape_rows"]),
            [("post-merge", review), ("rework", review)])
        self.assertEqual(report["unattributed_escapes"], [])

    def test_passes_follow_each_rows_own_pass_outcomes(self):
        store = FakeStore()
        item = store.create_item("f", "d")
        for outcomes in (["next"], ["next", "complete"]):
            step = store.create_step(stage="review-code", role="agent", item=item)
            store.complete_step_atomic(step, "complete", None, None)
            store.replace_artifact(
                step, "review-verdict", json.dumps({"pass": outcomes, "phase": "code"}),
                internal=True)
        (stage,) = ReviewYieldUseCase(store, _PinnedFlows({})).execute(None)["stages"]
        self.assertEqual(
            (stage["passes"], stage["rejections"], stage["pass_outcome"]),
            (1, 1, "next, complete"))


class TestReviewYieldBulkInputs(unittest.TestCase):
    def test_an_escape_whose_nodes_are_gone_is_unattributed(self):
        rig = _Rig()
        rig.to_gate()
        rig.done("changes", note="rename")
        stray = rig.store.create_step(stage="await-merge", role="agent", item=rig.item)
        rig.store.record_escape(ReviewEscape(
            trigger_step=stray, item=rig.item, run_id=rig.rid, verdict_step="GONE-1.9",
            via="change-request", at="2026-10-01T09:00:00+00:00", note="n", source="unknown",
            authors=None))
        orphan = rig.store.create_item("orphan", "d")
        rig.store.add_artifact(orphan, "caused-by", "NOPE-7")
        report = ReviewYieldUseCase(rig.store, _FlowAdapter(_FLOW)).execute(None)
        self.assertEqual(
            [(r["kind"], r["verdict_step"]) for r in report["unattributed_escapes"]],
            [("rework", "GONE-1.9"), ("post-merge", None)])


class _DataRootConfig:
    def __init__(self, data_root, prompts_root):
        self._data_root = data_root
        self._prompts_root = prompts_root

    def data_root(self):
        return self._data_root

    def prompts_root(self):
        return self._prompts_root


class TestDeletedVersionDirectory(unittest.TestCase):
    def _write(self, root, relative, text):
        path = os.path.join(root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def test_a_deleted_version_directory_resolves_from_the_installed_version(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = _DataRootConfig(tmp.name, os.path.join(tmp.name, "prompts"))
        installed = os.path.join(tmp.name, "workflows", "o", "new")
        self._write(installed, "workflows/w.md", "edges:\n  review-code  done  await-merge\n")
        self._write(installed, "steps/review-code.md",
                    "---\nmodel: sonnet\nreview: done\n---\n\nreview\n")
        bundle = WorkflowBundleAdapter()
        source = WorkflowSourceAdapter(config, bundle)
        source.write_registry("o", "https://example.invalid/o", None, "new", False)
        store = FakeStore()
        item = store.create_item("f", "d", workflow="o/w@0ld")
        step = store.create_step(stage="review-code", role="agent", item=item)
        store.complete_step_atomic(step, "done", None, None)
        flow = FlowService(bundle, store, config=config, workflow_source=source)
        (stage,) = ReviewYieldUseCase(store, flow).execute(None)["stages"]
        self.assertEqual((stage["workflow"], stage["verdicts"], stage["passes"]), ("o/w", 1, 1))
        self.assertEqual(stage["verdict_rows"][0]["resolved_by"], "current")


if __name__ == "__main__":
    unittest.main()


class TestDoneRefusesUnexplainedSendBack(unittest.TestCase):
    def _rig(self, token="@lc"):
        store = FakeStore()
        item = store.create_item("f", "d")
        gate_meta = {"step": "await-merge", "phase": "code", "sends-back": "changes",
                     "routes": {"changes": "write-code", "merged": "cleanup"}}
        if token:
            gate_meta["on_mention_token"] = token
        flow = flow_from_metas({
            "w": {"model": "sonnet", "step": "write-code", "routes": {"done": "await-merge"},
                  "phase": "code"},
            "g": gate_meta,
        })
        gate = store.create_step(stage="await-merge", role="human", item=item)
        return RefuseUnexplainedSendBackUseCase(store, _FlowAdapter(flow)), store, gate

    def test_a_send_back_outcome_with_no_note_is_refused_and_leaves_the_step_open(self):
        use_case, store, gate = self._rig()
        for note in (None, "", "   "):
            with self.assertRaises(UseCaseError) as ctx:
                use_case.execute(gate, "changes", note)
            self.assertIn("await-merge", str(ctx.exception))
            self.assertIn("changes", str(ctx.exception))
            self.assertIn("--note", str(ctx.exception))
            self.assertIn("with @lc at the start of a line", str(ctx.exception))
        self.assertNotEqual(store.get_node(gate).state.value, "done")

    def test_a_gate_declaring_no_token_is_refused_with_plain_wording(self):
        use_case, _store, gate = self._rig(token=None)
        with self.assertRaises(UseCaseError) as ctx:
            use_case.execute(gate, "changes", None)
        self.assertIn("as a PR comment instead.", str(ctx.exception))

    def test_a_send_back_outcome_with_a_note_is_accepted(self):
        use_case, _store, gate = self._rig()
        use_case.execute(gate, "changes", "tighten the retry")

    def test_an_outcome_outside_sends_back_needs_no_note(self):
        use_case, _store, gate = self._rig()
        use_case.execute(gate, "merged", None)
