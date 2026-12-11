from tests.support.store_seed import held_comment, seed_hold_state
import dataclasses
import json
import unittest
from unittest import mock
from tests.support.null_collaborators import NoopWorktrees

from lightcycle.application.errors import UseCaseError
from lightcycle.application.feedback.review_yield import ReviewYieldUseCase
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.flow.escapes import EscapeRecorder
from lightcycle.application.flow.refuse_unexplained_send_back import RefuseUnexplainedSendBackUseCase
from lightcycle.application.pool.dispatch_pr_feedback import DispatchPrFeedbackUseCase
from lightcycle.application.work.link_artifact import LinkArtifactInput, LinkArtifactUseCase
from lightcycle.application.work.link_source import LinkSourceUseCase
from lightcycle.domain.feedback.review_yield import (
    classify_source,
    parse_findings,
)
from lightcycle.domain.money import Cost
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
_TRUST = dict(trusted_authors=lambda: frozenset({"ken"}), review_bots=lambda: frozenset({"ken"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0, wall_clock=lambda: 0.0,
              poll_epoch=lambda: 0, unread_note_polls=lambda: 3)


_SEVERAL_FLOW = flow_from_metas(dict(
    _METAS,
    reviewer={"model": "sonnet", "step": "review-code", "phase": "code",
              "review": "next, complete",
              "routes": {"next": "write-code", "complete": "await-merge",
                         "rejected": "write-code"}},
))


class _Rig:
    def __init__(self, flow=_FLOW):
        self.flow = flow
        self.store = FakeStore()
        self.item = self.store.create_item("feature", "d")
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

    def test_layer_accepts_positive_integer_or_null(self):
        parse_findings(json.dumps([dict(self.good, layer=2)]))
        parse_findings(json.dumps([dict(self.good, layer=None)]))

    def test_layer_refuses_zero_bool_and_string(self):
        self._refused(layer=0)
        self._refused(layer=True)
        self._refused(layer="2")

    def test_not_an_array_or_not_json_is_refused(self):
        with self.assertRaises(ValueError):
            parse_findings("{}")
        with self.assertRaises(ValueError):
            parse_findings("nope")


class TestAttachFindings(unittest.TestCase):
    def setUp(self):
        self.rig = _Rig()
        self.uc = LinkArtifactUseCase(self.rig.store, FakeGitHub(), _FlowAdapter(_FLOW))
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
            {"step", "item", "pass", "phase", "outcome", "closed_at", "cost_usd", "findings", "layers", "effort"})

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
            set(report), {"since", "stages", "unattributed_escapes", "undeclared_steps"})
        self.assertEqual(
            set(report["stages"][0]),
            {"workflow", "stage", "pass_outcome", "verdicts", "passes", "rejections", "cost_usd",
             "findings", "escapes", "verdict_rows", "escape_rows", "items", "prs",
             "layer_rejections", "findings_by_layer"})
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

    def test_layer_findings_on_a_listed_outcome_are_not_rejections(self):
        rig, planned, rejected, completed = self._rig()
        for step in (planned, rejected, completed):
            rig.store.add_artifact(
                step, "review-findings", json.dumps([_finding(layer=1)]), internal=True)
        (stage,) = ReviewYieldUseCase(
            rig.store, _FlowAdapter(_SEVERAL_FLOW)).execute(None)["stages"]
        self.assertEqual(stage["layer_rejections"], 1)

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


def _finding(layer=None, **extra):
    element = {"severity": "low", "kind": "style", "file": None, "line": None, "summary": "nit"}
    if layer is not None:
        element["layer"] = layer
    return dict(element, **extra)


class TestLayerFigures(unittest.TestCase):
    def _rig(self, layer_count=3, state="merged"):
        rig = _Rig()
        record = [
            {"number": n, "state": "merged", "head_ref": "layer-%d" % n, "base": None}
            for n in range(1, layer_count + 1)
        ]
        rig.store.set_stack_seen(rig.rid, json.dumps(record))
        rig.store.close_run(rig.rid, state)
        return rig

    def _verdict(self, rig, outcome, findings):
        rig.done("done")
        LinkArtifactUseCase(rig.store, FakeGitHub(), _FlowAdapter(_FLOW)).execute(LinkArtifactInput(
            item=rig.current, atype="review-findings", value=json.dumps(findings)))
        rig.done(outcome)

    def _stage(self, rig):
        report = ReviewYieldUseCase(rig.store, _FlowAdapter(_FLOW)).execute(None)
        (stage,) = report["stages"]
        return stage

    def test_three_rejections_on_three_layers_are_three_prs_for_one_item(self):
        rig = self._rig()
        for n in (1, 2, 3):
            self._verdict(rig, "rejected", [_finding(n)])
        stage = self._stage(rig)
        self.assertEqual(
            (stage["rejections"], stage["layer_rejections"], stage["prs"], stage["items"]),
            (3, 3, 3, 1))

    def test_one_rejection_naming_three_layers_counts_three_layer_rejections(self):
        rig = self._rig()
        self._verdict(rig, "rejected", [_finding(1), _finding(2), _finding(3)])
        stage = self._stage(rig)
        self.assertEqual((stage["rejections"], stage["layer_rejections"]), (1, 3))
        self.assertEqual(stage["verdict_rows"][0]["layers"], [1, 2, 3])

    def test_an_unstacked_rejection_without_layer_matches_rejections(self):
        rig = self._rig(layer_count=0)
        rig.store.set_stack_seen(rig.rid, None)
        self._verdict(rig, "rejected", [_finding(), _finding()])
        stage = self._stage(rig)
        self.assertEqual((stage["rejections"], stage["layer_rejections"]), (1, 1))
        self.assertEqual(stage["findings_by_layer"], {"unlayered": 2})
        self.assertEqual(stage["prs"], 1)

    def test_a_mixed_verdict_counts_against_the_layer_and_unlayered(self):
        rig = self._rig()
        self._verdict(rig, "rejected", [_finding(2), _finding()])
        stage = self._stage(rig)
        self.assertEqual(stage["layer_rejections"], 2)
        self.assertEqual(stage["findings_by_layer"], {"2": 1, "unlayered": 1})

    def test_a_passing_verdict_adds_findings_but_no_rejection(self):
        rig = self._rig()
        self._verdict(rig, "done", [_finding(1)])
        stage = self._stage(rig)
        self.assertEqual((stage["rejections"], stage["layer_rejections"]), (0, 0))
        self.assertEqual(stage["findings_by_layer"], {"1": 1})


if __name__ == "__main__":
    unittest.main()


class TestDoneRefusesUnexplainedSendBack(unittest.TestCase):
    def _rig(self):
        store = FakeStore()
        item = store.create_item("f", "d")
        flow = flow_from_metas({
            "w": {"model": "sonnet", "step": "write-code", "routes": {"done": "await-merge"},
                  "phase": "code"},
            "g": {"step": "await-merge", "phase": "code", "sends-back": "changes",
                  "routes": {"changes": "write-code", "merged": "cleanup"}},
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
        self.assertNotEqual(store.get_node(gate).state.value, "done")

    def test_a_send_back_outcome_with_a_note_is_accepted(self):
        use_case, _store, gate = self._rig()
        use_case.execute(gate, "changes", "tighten the retry")

    def test_an_outcome_outside_sends_back_needs_no_note(self):
        use_case, _store, gate = self._rig()
        use_case.execute(gate, "merged", None)
