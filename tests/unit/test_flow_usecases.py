from tests.support.fake_github_budget import FakeGithubBudget
import os
import unittest
from tests.support.null_collaborators import NoopWorktrees

from lightcycle.domain.pool import SpinLedger
from pathlib import Path

from lightcycle.adapters.workflow_bundle import parse_step, step_roles, workflow_text
from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow import (
    AdvanceInput,
    AdvanceStepUseCase,
    BlockInput,
    BlockStepUseCase,
    ClaimInput,
    ClaimStepUseCase,
    CompleteInput,
    CompleteStepUseCase,
    FlowCheckInput,
    FlowCheckUseCase,
    UnblockInput,
    UnblockStepUseCase,
)
from lightcycle.application.flow.engine_steps import (
    AUDIT_STEP, DAILY_SUMMARY_STEP, ENGINE_STEP_OUTCOMES, FINDINGS_STEP, HELD_COMMENT_STEP, LIFECYCLE_FAILURE_STEP,
    OVERTAKEN_COMMENTS_STEP,
    TRIAGE_HELD_COMMENT_STEP,
    MATERIAL_AUDIT_STEP,
)
from lightcycle.application.flow.next_step import NextStepResolver
from lightcycle.application.services.flow import FlowService
from lightcycle.domain.flow.flow import Flow
from lightcycle.domain.work import State, compose_step_title
from lightcycle.ports.workers import RegistryUnreadable
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.fake_spin import FakeSpinPort
from tests.support.fake_store import FakeStore
from tests.support.sqlite_store_factory import make_sqlite_store
from tests.support.step_factory import create_owned_step

_ROOT = str(Path(__file__).resolve().parents[1] / "support" / "library")


class _RealFs:
    def step_roles(self, project=None):
        return step_roles(_ROOT)

    def parse_step(self, role, project=None):
        return parse_step(_ROOT, role)

    def workflow_text(self, name, project=None):
        return workflow_text(_ROOT, name)


class _RealConfig:
    def default_workflow(self):
        return "spec-driven"

    def default_workflow_for(self, project):
        return "spec-driven"

METAS = {
    "coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}},
    "reviewer": {
        "model": "opus",
        "step": "review",
        "produces": {"pr": "required"},
        "routes": {"done": "open-pr", "rejected": "build"},
    },
    "pr-watcher": {
        "model": "sonnet",
        "step": "open-pr",
        "accepts": {"pr": "required"},
    },
}
SPEC_METAS = {
    "coder": {
        "model": "sonnet",
        "step": "build",
        "accepts": {"spec": "required"},
        "routes": {"done": "review"},
    },
}


def flow_for(metas, store):
    return FlowService(FakeFs(metas), store)


def spec_flow_for(metas, store):
    return FlowService(FakeFs(metas, workflow=graph_text_from_metas(metas, provides={"spec"})), store)


class _BrokenSelectorFlow:
    def workflow_for(self, node):
        return "ghost/whatever"

    def resolve_selection(self, selection):
        raise ValueError("origin 'ghost' has no pulled version; run `lc workflow add`/`upgrade`")


class FakeWorktrees:
    def teardown_refusals(self, item, merged_prs=frozenset()):
        return []

    def pass_release_refusals(self, item, runs, merged_prs=frozenset()):
        return []

    def phase_release_refusals(self, run):
        return []

    def release_run(self, run, delete_remote=True):
        self.released = getattr(self, "released", [])
        self.released.append(run.id)

    def __init__(self, ensure_error=None, sync_specs_error=None, specs_path="/specs",
                 workspace=None, branch=None, run_path=None):
        self.removed = []
        self._ensure_error = ensure_error
        self._sync_specs_error = sync_specs_error
        self._specs_path = specs_path
        self._workspace = workspace
        self._branch = branch
        self._run_path = run_path
        self.sync_specs_calls = 0
        self.ensured = []
        self.branched = []

    def ensure(self, node):
        self.ensured.append(node)
        if self._ensure_error is not None:
            raise self._ensure_error
        return self._workspace

    def item_branch(self, node):
        self.branched.append(node)
        return self._branch

    def path_for_run(self, run):
        return self._run_path

    def sync_context(self):
        self.sync_specs_calls += 1
        if self._sync_specs_error is not None:
            raise self._sync_specs_error

    def context_path(self):
        return self._specs_path

    def remove(self, item):
        self.removed.append(item)


class FakeWorkers:
    def __init__(self, assigned=None, raise_on_step_for=False, raise_on_set_step=False):
        self.stamped = []
        self._assigned = dict(assigned or {})
        self._raise_on_step_for = raise_on_step_for
        self._raise_on_set_step = raise_on_set_step
        self.state = []

    def set_step(self, spawnid, step):
        if self._raise_on_set_step:
            raise RegistryUnreadable("boom")
        self.stamped.append((spawnid, step))
        self._assigned[spawnid] = step

    def step_for(self, spawnid):
        if self._raise_on_step_for:
            raise RegistryUnreadable("boom")
        return self._assigned.get(spawnid)

    def workers_state(self):
        return list(self.state)


class FakeConfig:
    def __init__(self, spawn=None):
        self._spawn = spawn

    def spawn_id(self):
        return self._spawn

    def projects_root(self):
        return "/projects"


class PromptsConfig:
    def prompts_root(self):
        return "/prompts"


class TestAdvanceTask(unittest.TestCase):
    def test_creates_next_task(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        resp = AdvanceStepUseCase(s, flow_for(METAS, s)).execute(
            AdvanceInput(step=bid, outcome="done")
        )
        nt = s.get_node(resp.next_step)
        self.assertEqual(nt.stage, "review")
        self.assertEqual(nt.role, "agent")

    def test_unknown_outcome_returns_none(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        resp = AdvanceStepUseCase(s, flow_for(METAS, s)).execute(
            AdvanceInput(step=bid, outcome="nope")
        )
        self.assertIsNone(resp.next_step)


class TestCompleteTask(unittest.TestCase):
    def test_closes_and_advances(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        resp = CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="done")
        )
        self.assertEqual(s.get_node(bid).state, "done")
        self.assertEqual(s.get_node(resp.next_step).stage, "review")

    def test_completion_notes_the_outcome_on_the_step(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="done")
        )
        self.assertIn("outcome: done", s.get_node(bid).notes or "")

    def test_worker_with_mismatched_spawn_id_is_fenced_at_the_use_case(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        s.assign(bid, "w1")
        with self.assertRaises(UseCaseError) as ctx:
            CompleteStepUseCase(
                s, flow_for(METAS, s), config=FakeConfig("w2"), worktrees=None
            ).execute(CompleteInput(step=bid, outcome="done"))
        self.assertIn(bid, str(ctx.exception))
        self.assertIn("claimed by another worker", str(ctx.exception))
        self.assertEqual(s.get_node(bid).state, "running")
        self.assertIsNone(s.get_node(bid).notes)

    def test_worker_with_matching_spawn_id_completes(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        s.assign(bid, "w1")
        resp = CompleteStepUseCase(
            s, flow_for(METAS, s), config=FakeConfig("w1"), worktrees=None
        ).execute(CompleteInput(step=bid, outcome="done"))
        self.assertIsNotNone(resp.next_step)
        self.assertEqual(s.get_node(bid).state, "done")

    def test_a_worker_can_route_an_unclaimed_step_it_does_not_own(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        resp = CompleteStepUseCase(
            s, flow_for(METAS, s), config=FakeConfig("handle-feedback-worker"), worktrees=None
        ).execute(CompleteInput(step=bid, outcome="done"))
        self.assertIsNotNone(resp.next_step)
        self.assertEqual(s.get_node(bid).state, "done")

    def test_completing_already_done_step_is_noop(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="done")
        )
        count_after_first = len(s._records)
        resp = CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="done")
        )
        self.assertIsNone(resp.next_step)
        self.assertEqual(len(s._records), count_after_first)

    def test_invalid_outcome_raises(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        with self.assertRaises(UseCaseError):
            CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
                CompleteInput(step=bid, outcome="banana")
            )

    def test_missing_required_output_raises(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        rid = s.create_step(stage="review", role="agent", item=item)
        with self.assertRaises(UseCaseError):
            CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
                CompleteInput(step=rid, outcome="done")
            )

    def test_terminal_step_closes_without_routing(self):
        terminal_metas = {"finaliser": {"model": "sonnet", "step": "finalise"}}
        s = FakeStore()
        tid = create_owned_step(s, "finalise: x", stage="finalise", role="agent")
        resp = CompleteStepUseCase(s, flow_for(terminal_metas, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=tid, outcome="done")
        )
        self.assertEqual(s.get_node(tid).state, "done")
        self.assertIsNone(resp.next_step)

    def test_step_with_routes_unknown_outcome_still_errors(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        with self.assertRaises(UseCaseError):
            CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
                CompleteInput(step=bid, outcome="typo")
            )

    def test_declared_terminal_outcome_closes_silently_alongside_a_routed_one(self):
        metas = {"coder": {"model": "sonnet"}, "reviewer": {"model": "opus"}}
        graph_text = (
            "entry: build\n\n"
            "nodes:\n"
            "  build   coder\n"
            "  review  reviewer\n\n"
            "edges:\n"
            "  build  done   review\n"
            "  build  clean\n"
        )
        s = FakeStore()
        flow_svc = FlowService(FakeFs(metas, workflow=graph_text), s)
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        resp = CompleteStepUseCase(s, flow_svc, worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="clean")
        )
        self.assertEqual(s.get_node(bid).state, "done")
        self.assertIsNone(resp.next_step)

    def test_unknown_stage_routes_to_human_instead_of_silent_close(self):
        s = FakeStore()
        rid = create_owned_step(s, "review-code: x", stage="review-code", role="agent")
        resp = CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=rid, outcome="done")
        )
        self.assertIsNone(resp.next_step)
        node = s.get_node(rid)
        self.assertNotEqual(node.state, "done")
        self.assertEqual(node.role, "human")
        self.assertIn("review-code", node.notes or "")
        self.assertIn("review-code", node.park.needs or "")
        self.assertTrue((node.park.reason or "").strip())
        self.assertNotEqual(node.park.needs, node.park.reason)

    def test_fileless_declared_terminal_closes_instead_of_parking(self):
        metas = {
            "scope-and-code": {
                "model": "sonnet", "step": "scope-and-code",
                "routes": {"too-big": "review-scope"},
            },
        }
        s = FakeStore()
        flow_svc = FlowService(FakeFs(metas), s)
        item = s.create_item("st", "a description", workflow="small-change", shortcode="GRID")
        sac = s.create_step(stage="scope-and-code", role="agent", item=item)
        resp = CompleteStepUseCase(s, flow_svc, worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=sac, outcome="too-big")
        )
        rs = resp.next_step
        resp2 = CompleteStepUseCase(s, flow_svc, worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=rs, outcome="rescoped")
        )
        self.assertIsNone(resp2.next_step)
        node = s.get_node(rs)
        self.assertEqual(node.state, "done")
        self.assertEqual(node.outcome, "rescoped")
        self.assertIsNone(node.park.reason)
        self.assertIsNone(node.park.needs)

    def test_terminal_step_with_required_produce_does_not_demand_it(self):
        terminal_metas = {
            "finaliser": {
                "model": "sonnet",
                "step": "finalise",
                "produces": {"widget": "required"},
            },
        }
        s = FakeStore()
        tid = create_owned_step(s, "finalise: x", stage="finalise", role="agent")
        resp = CompleteStepUseCase(s, flow_for(terminal_metas, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=tid, outcome="done")
        )
        self.assertEqual(s.get_node(tid).state, "done")
        self.assertIsNone(resp.next_step)


class TestCompleteStepEngineAudit(unittest.TestCase):
    def _uc(self, store):
        return CompleteStepUseCase(store, flow_for(METAS, store), FakeWorktrees(), config=None)

    def _retro_batch(self, store, title="custom batch title"):
        item = store.create_item(title, "a description", shortcode="GRID")
        store.label_add(item, "retro-origin")
        return item

    def _reviewed_item(self, store, repo=None, reflection=True):
        item = store.create_item("reviewed", "a description", shortcode="GRID")
        store.complete_node(item, "done")
        if repo is not None:
            store.add_artifact(item, "repo", repo)
        if reflection:
            k = store.create_step(stage="build", role="agent", item=item)
            store.complete_node(k, "done")
            store.add_artifact(k, "reflection", "fb")
        return item

    def _audit_step(self, store, batch):
        return store.create_step(stage="audit", role="agent", item=batch)

    def test_findings_marks_retroed_and_surfaces_a_human_inbox_step(self):
        s = FakeStore()
        reviewed = self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        resp = self._uc(s).execute(CompleteInput(step=aid, outcome="findings", note="the digest"))
        self.assertIsNone(resp.next_step)
        self.assertNotIn(reviewed, [i.id for i in s.closed_unretroed_items()])
        human = [c for c in s.children(batch) if c.role == "human"]
        self.assertEqual(len(human), 1)
        self.assertEqual(human[0].stage, FINDINGS_STEP)
        self.assertEqual(human[0].state, "waiting")

    def test_review_findings_notes_begin_by_naming_the_audit_step(self):
        s = FakeStore()
        self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="findings", note="the digest"))
        human = [c for c in s.children(batch) if c.role == "human"][0]
        self.assertTrue(
            (s.get_node(human.id).notes or "").startswith("findings: lc show %s\n" % aid))

    def test_findings_step_title_derives_from_the_batch_items_actual_title(self):
        s = FakeStore()
        batch = self._retro_batch(s, title="custom batch title")
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="findings", note="the digest"))
        findings = [c for c in s.children(batch) if c.role == "human"][0]
        self.assertEqual(
            compose_step_title(findings.stage, s.get_node(findings.item).title),
            "review-findings: custom batch title",
        )

    def test_findings_step_closes_terminally_when_reviewed(self):
        s = FakeStore()
        self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="findings", note="the digest"))
        findings = [c for c in s.children(batch) if c.role == "human"][0]
        resp = self._uc(s).execute(CompleteInput(step=findings.id, outcome="reviewed"))
        self.assertIsNone(resp.next_step)
        self.assertEqual(s.get_node(findings.id).state, "done")
        self.assertEqual(s.get_node(batch).state, "done")

    def test_findings_step_keeps_the_note_given_on_close(self):
        s = FakeStore()
        self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="findings", note="the digest"))
        findings = [c for c in s.children(batch) if c.role == "human"][0]
        self._uc(s).execute(
            CompleteInput(step=findings.id, outcome="reviewed", note="filed 2, refuted 1"))
        closed = s.get_node(findings.id)
        self.assertIn("outcome: reviewed", closed.notes or "")
        self.assertEqual(closed.report, "filed 2, refuted 1")

    def test_clean_marks_retroed_with_no_inbox_step(self):
        s = FakeStore()
        reviewed = self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        resp = self._uc(s).execute(CompleteInput(step=aid, outcome="clean"))
        self.assertIsNone(resp.next_step)
        self.assertNotIn(reviewed, [i.id for i in s.closed_unretroed_items()])
        self.assertEqual([c for c in s.children(batch) if c.role == "human"], [])
        self.assertEqual(s.get_node(batch).state, "done")

    def test_non_audit_step_completion_does_not_mark_retroed(self):
        s = FakeStore()
        reviewed = self._reviewed_item(s)
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(CompleteInput(step=bid, outcome="done"))
        self.assertIn(reviewed, [i.id for i in s.closed_unretroed_items()])

    def test_bundle_declared_audit_stage_on_an_ordinary_item_completes_as_a_workflow_step(self):
        metas = {
            "auditor": {"model": "sonnet", "step": "audit", "routes": {"done": "next"}},
            "closer": {"model": "sonnet", "step": "next"},
        }
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        aid = s.create_step(stage="audit", role="agent", item=item)
        resp = CompleteStepUseCase(s, flow_for(metas, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=aid, outcome="done")
        )
        self.assertIsNotNone(resp.next_step)
        self.assertEqual(s.get_node(resp.next_step).stage, "next")

    def test_item_with_no_reflection_is_not_marked_retroed(self):
        s = FakeStore()
        no_feedback = self._reviewed_item(s, reflection=False)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="clean"))
        self.assertIn(no_feedback, [i.id for i in s.closed_unretroed_items()])

    def test_feedback_bearing_items_with_different_repos_are_all_marked_retroed(self):
        s = FakeStore()
        one = self._reviewed_item(s, repo="lightcycle")
        two = self._reviewed_item(s, repo="saga")
        three = self._reviewed_item(s)
        batch = self._retro_batch(s)
        aid = self._audit_step(s, batch)
        self._uc(s).execute(CompleteInput(step=aid, outcome="clean"))
        remaining = [i.id for i in s.closed_unretroed_items()]
        self.assertNotIn(one, remaining)
        self.assertNotIn(two, remaining)
        self.assertNotIn(three, remaining)


class TestEngineStepOutcomes(unittest.TestCase):
    def _uc(self, store):
        return CompleteStepUseCase(store, flow_for(METAS, store), FakeWorktrees(), config=None)

    def _step(self, store, stage, label):
        item = store.create_item("engine", "a description", shortcode="GRID")
        store.label_add(item, label)
        return item, store.create_step(stage=stage, role="agent", item=item)

    def test_table_declares_exactly_the_outcomes_in_use(self):
        self.assertEqual(
            ENGINE_STEP_OUTCOMES,
            {
                AUDIT_STEP: ("findings", "clean"),
                MATERIAL_AUDIT_STEP: ("findings", "clean"),
                FINDINGS_STEP: ("done", "filed", "reviewed"),
                DAILY_SUMMARY_STEP: ("done", "abandoned"),
                HELD_COMMENT_STEP: ("dealt", "superseded", "withdrawn", "reject"),
                TRIAGE_HELD_COMMENT_STEP: ("asks", "quiet", "superseded", "withdrawn", "reject"),
                LIFECYCLE_FAILURE_STEP: ("done",),
                OVERTAKEN_COMMENTS_STEP: ("done",),
            },
        )

    def test_undeclared_outcome_is_refused_naming_the_valid_ones_and_closes_nothing(self):
        for stage, label in (
            (AUDIT_STEP, "retro-origin"),
            (MATERIAL_AUDIT_STEP, "retro-origin"),
            (FINDINGS_STEP, "retro-origin"),
            (DAILY_SUMMARY_STEP, "summary-origin"),
            (TRIAGE_HELD_COMMENT_STEP, "held-comment-origin"),
        ):
            s = FakeStore()
            item, sid = self._step(s, stage, label)
            with self.assertRaises(UseCaseError) as ctx:
                self._uc(s).execute(CompleteInput(step=sid, outcome="bogus"))
            for valid in ENGINE_STEP_OUTCOMES[stage]:
                self.assertIn(valid, str(ctx.exception))
            self.assertNotEqual(s.get_node(sid).state, "done")
            self.assertNotEqual(s.get_node(item).state, "done")
            self.assertNotIn("outcome: bogus", s.get_node(sid).notes or "")

    def test_each_engine_origin_path_stores_the_note_as_the_report(self):
        for stage, label, outcome in (
            (AUDIT_STEP, "retro-origin", "clean"),
            (MATERIAL_AUDIT_STEP, "retro-origin", "clean"),
            (FINDINGS_STEP, "retro-origin", "done"),
            (DAILY_SUMMARY_STEP, "summary-origin", "abandoned"),
            (HELD_COMMENT_STEP, "held-comment-origin", "reject"),
            (LIFECYCLE_FAILURE_STEP, "lifecycle-origin", "done"),
        ):
            with self.subTest(stage):
                s = FakeStore()
                _, sid = self._step(s, stage, label)
                if stage == HELD_COMMENT_STEP:
                    s.file_hold("run-1", "inline:1", "a", "b", None, None, 1.0)
                    s.attach_hold("run-1", "inline:1", s.get_node(sid).item, sid)
                self._uc(s).execute(CompleteInput(step=sid, outcome=outcome, note="the why"))
                closed = s.get_node(sid)
                self.assertEqual(closed.report, "the why")
                self.assertNotIn("the why", closed.notes or "")

    def test_each_declared_outcome_still_closes_its_step(self):
        for stage, label in (
            (AUDIT_STEP, "retro-origin"),
            (MATERIAL_AUDIT_STEP, "retro-origin"),
            (FINDINGS_STEP, "retro-origin"),
            (DAILY_SUMMARY_STEP, "summary-origin"),
        ):
            for outcome in ENGINE_STEP_OUTCOMES[stage]:
                s = FakeStore()
                _, sid = self._step(s, stage, label)
                self._uc(s).execute(CompleteInput(step=sid, outcome=outcome))
                self.assertEqual(s.get_node(sid).state, "done")


class TestEngineStepDisposition(unittest.TestCase):
    def _close(self, stage, label, outcome, flow=None, workflow=None):
        s = FakeStore()
        item = s.create_item("engine", "a description", workflow=workflow, shortcode="GRID")
        s.label_add(item, label)
        sid = s.create_step(stage=stage, role="agent", item=item)
        if stage != DAILY_SUMMARY_STEP:
            s.file_hold("run-1", "inline:1", "a", "b", None, None, 1.0)
            s.attach_hold("run-1", "inline:1", item, sid)
        CompleteStepUseCase(
            s, flow or flow_for(METAS, s), FakeWorktrees(), config=None,
        ).execute(CompleteInput(step=sid, outcome=outcome, by_engine=True))
        return s.get_node(item)

    def _assert_abandoned(self, stage, label, outcome):
        item = self._close(stage, label, outcome)
        self.assertEqual(item.state, "done")
        self.assertEqual(item.disposition, "abandoned")

    def test_abandoned_daily_summary_records_abandoned(self):
        self._assert_abandoned(DAILY_SUMMARY_STEP, "summary-origin", "abandoned")

    def test_rejected_held_comment_records_abandoned(self):
        self._assert_abandoned(HELD_COMMENT_STEP, "held-comment-origin", "reject")

    def test_withdrawn_held_comment_records_abandoned(self):
        self._assert_abandoned(HELD_COMMENT_STEP, "held-comment-origin", "withdrawn")

    def test_superseded_held_comment_records_abandoned(self):
        self._assert_abandoned(HELD_COMMENT_STEP, "held-comment-origin", "superseded")

    def test_rejected_triage_records_abandoned(self):
        self._assert_abandoned(TRIAGE_HELD_COMMENT_STEP, "held-comment-origin", "reject")

    def test_withdrawn_triage_records_abandoned(self):
        self._assert_abandoned(TRIAGE_HELD_COMMENT_STEP, "held-comment-origin", "withdrawn")

    def test_superseded_triage_records_abandoned(self):
        self._assert_abandoned(TRIAGE_HELD_COMMENT_STEP, "held-comment-origin", "superseded")

    def test_unmapped_engine_outcome_records_completed(self):
        item = self._close(HELD_COMMENT_STEP, "held-comment-origin", "dealt")
        self.assertEqual(item.disposition, "completed")

    def test_workflow_declared_disposition_wins_over_the_engine_one(self):
        class Declaring:
            def flow_for(self, item):
                return Flow({}, disposition={"abandoned": "completed"})

        item = self._close(
            DAILY_SUMMARY_STEP, "summary-origin", "abandoned",
            flow=Declaring(), workflow="spec-driven")
        self.assertEqual(item.disposition, "completed")


class TestCompleteStepCascadeClose(unittest.TestCase):
    TERMINAL_METAS = {"finaliser": {"model": "sonnet", "step": "finalise"}}

    def test_terminal_step_auto_closes_item_and_removes_worktree(self):
        s = FakeStore()
        item = s.create_item("it", "a description", shortcode="GRID")
        tid = s.create_step(stage="finalise", role="agent", item=item)
        wt = FakeWorktrees()
        CompleteStepUseCase(s, flow_for(self.TERMINAL_METAS, s), wt, config=None).execute(
            CompleteInput(step=tid, outcome="done")
        )
        self.assertEqual(s.get_node(item).state, "done")
        self.assertEqual(wt.removed, [item])

    def test_intermediate_step_does_not_close_item(self):
        s = FakeStore()
        item = s.create_item("it", "a description", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        CompleteStepUseCase(s, flow_for(METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=bid, outcome="done")
        )
        self.assertEqual(s.get_node(item).state, "queued")

    def test_a_closing_item_leaves_a_sibling_item_untouched(self):
        s = FakeStore()
        item = s.create_item("it", "a description", shortcode="GRID")
        tid = s.create_step(stage="finalise", role="agent", item=item)
        sibling = s.create_item("still open", "a description", shortcode="GRID")
        CompleteStepUseCase(s, flow_for(self.TERMINAL_METAS, s), FakeWorktrees(), config=None).execute(
            CompleteInput(step=tid, outcome="done")
        )
        self.assertEqual(s.get_node(item).state, "done")
        self.assertEqual(s.get_node(sibling).state, "backlogged")


class TestCompleteTaskOutcomeScopedProduce(unittest.TestCase):
    DIVERSION_METAS = {
        "alpha-role": {
            "model": "sonnet",
            "step": "alpha",
            "produces": {"widget": "required"},
            "routes": {"forward": "beta", "sideways": "gamma"},
        },
        "beta-role": {"model": "sonnet", "step": "beta", "accepts": {"widget": "required"}},
        "gamma-role": {"model": "sonnet", "step": "gamma"},
    }

    def test_blocked_on_outcome_whose_target_requires_the_produce(self):
        s = FakeStore()
        aid = create_owned_step(s, "alpha: x", stage="alpha", role="agent")
        with self.assertRaises(UseCaseError):
            CompleteStepUseCase(s, flow_for(self.DIVERSION_METAS, s), worktrees=NoopWorktrees(), config=None).execute(
                CompleteInput(step=aid, outcome="forward")
            )

    def test_allowed_on_outcome_whose_target_does_not_require_the_produce(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        aid = s.create_step(stage="alpha", role="agent", item=item)
        resp = CompleteStepUseCase(s, flow_for(self.DIVERSION_METAS, s), worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=aid, outcome="sideways")
        )
        self.assertEqual(s.get_node(aid).state, "done")
        self.assertEqual(s.get_node(resp.next_step).stage, "gamma")


class TestOpenPrConflictRouteWithRealSteps(unittest.TestCase):
    def _uc(self, store):
        return CompleteStepUseCase(store, FlowService(_RealFs(), store, _RealConfig()), worktrees=NoopWorktrees(), config=None)

    def test_conflicted_outcome_closes_without_a_pr_and_routes_to_resolve(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        tid = s.create_step(stage="code-open-pr", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=tid, outcome="conflicted"))
        self.assertEqual(s.get_node(tid).state, "done")
        self.assertEqual(s.get_node(resp.next_step).stage, "resolve-conflict")

    def test_done_outcome_still_requires_a_pr(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        tid = s.create_step(stage="code-open-pr", role="agent", item=item)
        with self.assertRaises(UseCaseError):
            self._uc(s).execute(CompleteInput(step=tid, outcome="done"))


class TestCiFailedCapRouting(unittest.TestCase):
    GRAPH_TEXT = (
        "entry: build\n"
        "\n"
        "nodes:\n"
        "  build   coder\n"
        "  watch   watcher\n"
        "\n"
        "edges:\n"
        "  build  done       watch\n"
        "  watch  ci-failed  build\n"
        "  watch  done       ship\n"
        "\n"
        "hooks:\n"
        "  ci_failed_cap  watch  ci-failed  2  escalate-step\n"
    )
    METAS = {
        "coder": {"model": "sonnet"},
        "watcher": {"model": "sonnet"},
    }

    def _uc(self, store):
        return CompleteStepUseCase(
            store, FlowService(FakeFs(self.METAS, workflow=self.GRAPH_TEXT), store), worktrees=NoopWorktrees(), config=None
        )

    def _fail_n_times(self, store, item, n):
        for _ in range(n):
            old = store.create_step(stage="watch", role="agent", item=item)
            store.complete_node(old, "ci-failed")

    def test_under_cap_routes_normally(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 1)
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(wid).outcome, "ci-failed")
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_at_cap_escalates_instead_of_looping(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(wid).outcome, "ci-failed")
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")
        self.assertEqual(s.get_node(resp.next_step).role, "human")

    def test_cap_counts_only_this_item(self):
        s = FakeStore()
        other = s.create_item("other", "a description", shortcode="GRID")
        self._fail_n_times(s, other, 2)
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_cap_counts_only_the_matching_outcome(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 3)
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="done"))
        self.assertEqual(s.get_node(resp.next_step).stage, "ship")

    def test_repeated_done_never_escalates_even_past_cap(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        for _ in range(2):
            old = s.create_step(stage="watch", role="agent", item=item)
            s.complete_node(old, "done")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="done"))
        self.assertEqual(s.get_node(resp.next_step).stage, "ship")

    def test_note_becomes_the_report_and_the_escalated_step_records_its_predecessor(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(
            CompleteInput(step=wid, outcome="ci-failed", note="job X / test Y failed")
        )
        self.assertEqual(s.get_node(wid).report, "job X / test Y failed")
        self.assertEqual(s.get_node(resp.next_step).previous_step, wid)

    def test_no_cap_declared_never_escalates(self):
        no_cap_metas = {"coder": {"model": "sonnet"}, "watcher": {"model": "sonnet"}}
        no_cap_graph = (
            "entry: build\n\nnodes:\n  build  coder\n  watch  watcher\n\n"
            "edges:\n  build  done       watch\n  watch  ci-failed  build\n"
        )
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        uc = CompleteStepUseCase(s, FlowService(FakeFs(no_cap_metas, workflow=no_cap_graph), s), worktrees=NoopWorktrees(), config=None)
        for _ in range(5):
            old = s.create_step(stage="watch", role="agent", item=item)
            s.complete_node(old, "ci-failed")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_cap_counting_orders_mixed_utc_offsets_chronologically_not_as_raw_strings(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        done_step = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(done_step, "done")
        s._records[done_step]["created_at"] = "2026-01-01T10:00:00+00:00"
        first_fail = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(first_fail, "ci-failed")
        s._records[first_fail]["created_at"] = "2026-01-01T05:00:00-12:00"
        second_fail = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(second_fail, "ci-failed")
        s._records[second_fail]["created_at"] = "2026-01-01T20:00:00+00:00"

        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))

        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")

    def test_reset_prevents_escalation_despite_total_rejections_exceeding_cap(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        passed = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(passed, "done")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_boundary_exactly_n_rejections_since_last_pass_still_escalates(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        passed = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(passed, "done")
        self._fail_n_times(s, item, 2)
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")

    def test_one_rejection_short_of_cap_since_last_pass_routes_normally(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        passed = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(passed, "done")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_tie_broken_by_numeric_suffix_not_insertion_order(self):
        s = FakeStore(now=lambda: "2026-01-01T00:00:00")
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        pass_id = s.create_step(stage="watch", role="agent", item=item, id="%s.30" % item
        )
        s.complete_node(pass_id, "done")
        reject_a = s.create_step(stage="watch", role="agent", item=item, id="%s.10" % item
        )
        s.complete_node(reject_a, "ci-failed")
        reject_b = s.create_step(stage="watch", role="agent", item=item, id="%s.20" % item
        )
        s.complete_node(reject_b, "ci-failed")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")


class _ReviewRoundsCapConfig:
    def __init__(self, n):
        self._n = n

    def review_rounds_cap(self):
        return self._n


class TestReviewRoundsCapRouting(unittest.TestCase):
    GRAPH_TEXT = (
        "entry: build\n"
        "\n"
        "nodes:\n"
        "  build   coder\n"
        "  review  reviewer\n"
        "\n"
        "edges:\n"
        "  build   done      review\n"
        "  review  rejected  build\n"
        "  review  done      ship\n"
        "\n"
        "hooks:\n"
        "  review_rounds_cap  review  rejected  escalate-step\n"
    )
    METAS = {
        "coder": {"model": "sonnet"},
        "reviewer": {"model": "sonnet"},
    }

    def _uc(self, store, cap_n=2):
        return CompleteStepUseCase(
            store,
            FlowService(
                FakeFs(self.METAS, workflow=self.GRAPH_TEXT), store,
                _ReviewRoundsCapConfig(cap_n),
            ), worktrees=NoopWorktrees(), config=None,
        )

    def _reject_n_times(self, store, item, n):
        for _ in range(n):
            old = store.create_step(stage="review", role="agent", item=item)
            store.complete_node(old, "rejected")

    def test_under_cap_routes_normally(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._reject_n_times(s, item, 1)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_at_cap_escalates_instead_of_looping(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._reject_n_times(s, item, 2)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")
        self.assertEqual(s.get_node(resp.next_step).role, "human")

    def test_cap_counts_only_the_matching_outcome(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._reject_n_times(s, item, 3)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="done"))
        self.assertEqual(s.get_node(resp.next_step).stage, "ship")

    def test_reset_prevents_escalation_despite_total_rejections_exceeding_cap(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._reject_n_times(s, item, 2)
        passed = s.create_step(stage="review", role="agent", item=item)
        s.complete_node(passed, "done")
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def _fire(self, s, item):
        self._reject_n_times(s, item, 2)
        firing = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=firing, outcome="rejected"))
        escalation = s.get_node(resp.next_step)
        self.assertEqual(escalation.stage, "escalate-step")
        self.assertEqual(escalation.previous_step, firing)
        s.complete_node(escalation.id, "done")
        return firing

    def test_cap_counts_from_zero_after_the_escalation_closes(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fire(s, item)
        self._reject_n_times(s, item, 1)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_cap_fires_again_after_limit_steps_since_the_firing_step(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fire(s, item)
        self._reject_n_times(s, item, 2)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")

    def test_a_different_outcome_after_the_cut_still_breaks_the_streak(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fire(s, item)
        self._reject_n_times(s, item, 1)
        passed = s.create_step(stage="review", role="agent", item=item)
        s.complete_node(passed, "done")
        self._reject_n_times(s, item, 1)
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    BOTH_CAPS_GRAPH = (
        "entry: build\n\nnodes:\n  build   coder\n  review  reviewer\n\n"
        "edges:\n  build   done      review\n  review  rejected  build\n  review  done      ship\n\n"
        "hooks:\n  ci_failed_cap      review  rejected  2  escalate-a\n"
        "  review_rounds_cap  review  rejected  escalate-b\n"
    )

    def _both_caps_uc(self, store):
        return CompleteStepUseCase(
            store,
            FlowService(
                FakeFs(self.METAS, workflow=self.BOTH_CAPS_GRAPH), store,
                _ReviewRoundsCapConfig(3),
            ), worktrees=NoopWorktrees(), config=None,
        )

    def test_a_stage_with_both_caps_restarts_both_after_either_fires(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        uc = self._both_caps_uc(s)
        self._reject_n_times(s, item, 2)
        firing = s.create_step(stage="review", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=firing, outcome="rejected"))
        escalation = s.get_node(resp.next_step)
        self.assertEqual(escalation.stage, "escalate-a")
        self.assertEqual(escalation.previous_step, firing)
        s.complete_node(escalation.id, "done")
        self._reject_n_times(s, item, 1)

        wid = s.create_step(stage="review", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=wid, outcome="rejected"))

        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_no_cap_declared_never_escalates(self):
        no_cap_metas = {"coder": {"model": "sonnet"}, "reviewer": {"model": "sonnet"}}
        no_cap_graph = (
            "entry: build\n\nnodes:\n  build  coder\n  review  reviewer\n\n"
            "edges:\n  build  done      review\n  review  rejected  build\n"
        )
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        uc = CompleteStepUseCase(
            s, FlowService(FakeFs(no_cap_metas, workflow=no_cap_graph), s), worktrees=NoopWorktrees(), config=None
        )
        for _ in range(5):
            old = s.create_step(stage="review", role="agent", item=item)
            s.complete_node(old, "rejected")
        wid = s.create_step(stage="review", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=wid, outcome="rejected"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_a_ci_failed_cap_declaring_stage_is_unaffected_by_review_rounds_cap(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        uc = CompleteStepUseCase(
            s, FlowService(
                FakeFs(TestCiFailedCapRouting.METAS, workflow=TestCiFailedCapRouting.GRAPH_TEXT),
                s,
            ), worktrees=NoopWorktrees(), config=None,
        )
        for _ in range(2):
            old = s.create_step(stage="watch", role="agent", item=item)
            s.complete_node(old, "ci-failed")
        wid = s.create_step(stage="watch", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")
        self.assertEqual(s.get_node(resp.next_step).role, "human")


class TestCiFailedCapAdvancePath(unittest.TestCase):
    GRAPH_TEXT = TestCiFailedCapRouting.GRAPH_TEXT
    METAS = TestCiFailedCapRouting.METAS

    def _fail_n_times(self, store, item, n):
        for _ in range(n):
            old = store.create_step(stage="watch", role="agent", item=item)
            store.complete_node(old, "ci-failed")

    def test_advance_under_cap_routes_normally(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 1)
        wid = s.create_step(stage="watch", role="agent", item=item)
        flow = FlowService(FakeFs(self.METAS, workflow=self.GRAPH_TEXT), s)
        resp = AdvanceStepUseCase(s, flow).execute(AdvanceInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")

    def test_advance_at_cap_escalates_instead_of_looping(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        wid = s.create_step(stage="watch", role="agent", item=item)
        flow = FlowService(FakeFs(self.METAS, workflow=self.GRAPH_TEXT), s)
        resp = AdvanceStepUseCase(s, flow).execute(AdvanceInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "escalate-step")
        self.assertEqual(s.get_node(resp.next_step).role, "human")


class TestAdvanceAndCompleteAgreeOnCappedTransitions(unittest.TestCase):
    GRAPH_TEXT = TestCiFailedCapRouting.GRAPH_TEXT
    METAS = TestCiFailedCapRouting.METAS

    def _fail_n_times(self, store, item, n):
        for _ in range(n):
            old = store.create_step(stage="watch", role="agent", item=item)
            store.complete_node(old, "ci-failed")

    def _setup(self, prior_failures):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, prior_failures)
        wid = s.create_step(stage="watch", role="agent", item=item)
        flow = FlowService(FakeFs(self.METAS, workflow=self.GRAPH_TEXT), s)
        return s, wid, flow

    def test_below_cap_same_next_step_both_paths(self):
        s, wid, flow = self._setup(prior_failures=1)
        advanced = AdvanceStepUseCase(s, flow).execute(AdvanceInput(step=wid, outcome="ci-failed"))
        s2, wid2, flow2 = self._setup(prior_failures=1)
        completed = CompleteStepUseCase(s2, flow2, worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=wid2, outcome="ci-failed")
        )
        self.assertEqual(
            s.get_node(advanced.next_step).stage, s2.get_node(completed.next_step).stage
        )

    def test_at_cap_same_next_step_both_paths(self):
        s, wid, flow = self._setup(prior_failures=2)
        advanced = AdvanceStepUseCase(s, flow).execute(AdvanceInput(step=wid, outcome="ci-failed"))
        s2, wid2, flow2 = self._setup(prior_failures=2)
        completed = CompleteStepUseCase(s2, flow2, worktrees=NoopWorktrees(), config=None).execute(
            CompleteInput(step=wid2, outcome="ci-failed")
        )
        self.assertEqual(s.get_node(advanced.next_step).stage, "escalate-step")
        self.assertEqual(
            s.get_node(advanced.next_step).stage, s2.get_node(completed.next_step).stage
        )

    def test_advance_step_observes_the_same_reset_on_pass(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        self._fail_n_times(s, item, 2)
        passed = s.create_step(stage="watch", role="agent", item=item)
        s.complete_node(passed, "done")
        wid = s.create_step(stage="watch", role="agent", item=item)
        flow = FlowService(FakeFs(self.METAS, workflow=self.GRAPH_TEXT), s)
        resp = AdvanceStepUseCase(s, flow).execute(AdvanceInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "build")


class TestNextStepResolverSpecFor(unittest.TestCase):
    def test_spec_for_returns_none_without_a_transition(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        t = s.get_node(bid)
        resolver = NextStepResolver(s, flow_for(METAS, s))
        self.assertIsNone(resolver.spec_for(t, None))

    def test_spec_for_matches_transition_next_step_spec(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item)
        t = s.get_node(bid)
        flow = flow_for(METAS, s)
        resolver = NextStepResolver(s, flow)
        transition = resolver.resolve(t, "done", flow.workflow_for(t))
        self.assertEqual(
            resolver.spec_for(t, transition),
            transition.next_step_spec(t),
        )


class TestCiFailedCapWithRealSteps(unittest.TestCase):
    def _uc(self, store):
        return CompleteStepUseCase(store, FlowService(_RealFs(), store, _RealConfig()), worktrees=NoopWorktrees(), config=None)

    def test_under_cap_routes_to_write_code(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        wid = s.create_step(stage="watch-ci", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(wid).outcome, "ci-failed")
        self.assertEqual(s.get_node(resp.next_step).stage, "write-code")

    def test_cap_reached_escalates_to_review_ci(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        for _ in range(3):
            old = s.create_step(stage="watch-ci", role="agent", item=item)
            s.complete_node(old, "ci-failed")
        wid = s.create_step(stage="watch-ci", role="agent", item=item)
        resp = self._uc(s).execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "review-ci")
        self.assertEqual(s.get_node(resp.next_step).role, "human")


    def test_ci_failed_cap_restarts_after_the_escalation_closes(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        uc = self._uc(s)
        for _ in range(3):
            old = s.create_step(stage="watch-ci", role="agent", item=item)
            s.complete_node(old, "ci-failed")
        firing = s.create_step(stage="watch-ci", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=firing, outcome="ci-failed"))
        escalation = s.get_node(resp.next_step)
        self.assertEqual(escalation.stage, "review-ci")
        self.assertEqual(escalation.previous_step, firing)
        s.complete_node(escalation.id, "done")
        for _ in range(2):
            old = s.create_step(stage="watch-ci", role="agent", item=item)
            s.complete_node(old, "ci-failed")

        wid = s.create_step(stage="watch-ci", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=wid, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "write-code")

        again = s.create_step(stage="watch-ci", role="agent", item=item)
        resp = uc.execute(CompleteInput(step=again, outcome="ci-failed"))
        self.assertEqual(s.get_node(resp.next_step).stage, "review-ci")


class TestNextStepTitleTracksTheItem(unittest.TestCase):
    CHAIN_METAS = {
        "coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}},
        "reviewer": {
            "model": "opus",
            "step": "review",
            "routes": {"done": "open-pr", "rejected": "build"},
        },
        "pr-watcher": {"model": "sonnet", "step": "open-pr"},
    }

    def test_title_derives_from_the_item_through_repeated_rework(self):
        s = FakeStore()
        item = s.create_item("fix auth bug", "a description", workflow="spec-driven", shortcode="GRID")
        bid = s.create_step(stage="build", role="agent", item=item
        )
        uc = CompleteStepUseCase(s, flow_for(self.CHAIN_METAS, s), worktrees=NoopWorktrees(), config=None)

        rid = uc.execute(CompleteInput(step=bid, outcome="done")).next_step
        self.assertEqual(s.get_node(rid).item, item)
        self.assertEqual(
            compose_step_title(s.get_node(rid).stage, s.get_node(item).title),
            "review: fix auth bug",
        )

        bid2 = uc.execute(CompleteInput(step=rid, outcome="rejected")).next_step
        self.assertEqual(s.get_node(bid2).item, item)
        self.assertEqual(
            compose_step_title(s.get_node(bid2).stage, s.get_node(item).title),
            "build: fix auth bug",
        )

        rid2 = uc.execute(CompleteInput(step=bid2, outcome="done")).next_step
        self.assertEqual(s.get_node(rid2).item, item)
        self.assertEqual(
            compose_step_title(s.get_node(rid2).stage, s.get_node(item).title),
            "review: fix auth bug",
        )

        oid = uc.execute(CompleteInput(step=rid2, outcome="done")).next_step
        self.assertEqual(s.get_node(oid).item, item)
        self.assertEqual(
            compose_step_title(s.get_node(oid).stage, s.get_node(item).title),
            "open-pr: fix auth bug",
        )


class _PhasedFlow(FlowService):
    def __init__(self, phase, *args):
        super().__init__(*args)
        self._phase = phase

    def phase_for(self, node):
        return self._phase


class TestClaimWorkspaceGuard(unittest.TestCase):
    def _setup(self, worktrees, phase="code", spawn=None):
        s = FakeStore()
        item = s.create_item("i", "a description", workflow="standard", shortcode="GRID")
        step = s.create_step(stage="build", role="agent", item=item)
        rid = s.open_run(item, s.open_pass(item), phase)
        s.set_branch(rid, "feat/x")
        flow = _PhasedFlow(phase, FakeFs(METAS), s)
        workers = FakeWorkers(assigned={spawn: step} if spawn else None)
        uc = ClaimStepUseCase(s, flow, worktrees, workers, FakeConfig(spawn=spawn), FakeGithubBudget())
        return s, step, uc

    def test_a_workspace_that_disagrees_with_the_phases_run_parks_the_step_and_returns_no_work(self):
        wt = FakeWorktrees(workspace="/wt/spec", branch="feat/x", run_path="/wt/code")
        s, step, uc = self._setup(wt)

        resp = uc.execute(ClaimInput(role="agent"))

        self.assertIsNone(resp)
        node = s.get_node(step)
        self.assertEqual(node.role, "human")
        self.assertNotEqual(node.state, State.QUEUED)
        self.assertTrue((node.park.reason or "").strip())
        self.assertTrue((node.park.needs or "").strip())
        self.assertNotEqual(node.park.reason, node.park.needs)

    def test_a_branch_that_disagrees_with_the_phases_run_parks_the_step(self):
        wt = FakeWorktrees(workspace="/wt/code", branch="feat/other", run_path="/wt/code")
        s, step, uc = self._setup(wt)

        self.assertIsNone(uc.execute(ClaimInput(role="agent")))
        self.assertEqual(s.get_node(step).role, "human")

    def test_a_step_whose_phase_run_is_already_closed_is_not_parked(self):
        wt = FakeWorktrees(workspace="/wt/code", branch=None, run_path="/wt/other")
        s, step, uc = self._setup(wt)
        s.close_run(s.runs_of(s.get_node(step).item)[0].id, "merged")

        self.assertEqual(uc.execute(ClaimInput(role="agent")).workspace, "/wt/code")
        self.assertEqual(s.get_node(step).role, "agent")

    def test_an_agreeing_workspace_returns_the_response_unchanged(self):
        wt = FakeWorktrees(workspace="/wt/code", branch="feat/x", run_path="/wt/code")
        s, step, uc = self._setup(wt)

        resp = uc.execute(ClaimInput(role="agent"))

        self.assertEqual(resp.workspace, "/wt/code")
        self.assertEqual(resp.branch, "feat/x")
        self.assertEqual(s.get_node(step).role, "agent")

    def test_the_guard_is_skipped_when_no_workspace_is_returned(self):
        wt = FakeWorktrees(workspace=None, run_path="/never/compared")
        s, step, uc = self._setup(wt)

        self.assertEqual(uc.execute(ClaimInput(role="agent")).view.step.id, step)

    def test_the_guard_is_skipped_when_the_step_has_no_phase(self):
        wt = FakeWorktrees(workspace="/wt/any", branch="other", run_path="/wt/different")
        s, step, uc = self._setup(wt, phase=None)

        self.assertEqual(uc.execute(ClaimInput(role="agent")).workspace, "/wt/any")

    def test_a_fresh_claim_resolves_from_the_claimed_step(self):
        wt = FakeWorktrees()
        s, step, uc = self._setup(wt)

        uc.execute(ClaimInput(role="agent"))

        self.assertEqual([n.id for n in wt.ensured], [step])
        self.assertEqual([n.id for n in wt.branched], [step])

    def test_an_in_flight_reentry_resolves_from_the_claimed_step(self):
        wt = FakeWorktrees()
        s, step, uc = self._setup(wt, spawn="sp1")
        s.update_state(step, State.RUNNING)
        s.assign(step, "sp1")

        uc.execute(ClaimInput(role="agent"))

        self.assertEqual([n.id for n in wt.ensured], [step])
        self.assertEqual([n.id for n in wt.branched], [step])

    def test_a_fresh_claim_carries_an_empty_workflow_config(self):
        s, step, uc = self._setup(FakeWorktrees())

        self.assertEqual(uc.execute(ClaimInput(role="agent")).as_dict()["workflow_config"], {})

    def test_a_resumed_claim_carries_an_empty_workflow_config(self):
        s, step, uc = self._setup(FakeWorktrees(), spawn="sp1")
        s.update_state(step, State.RUNNING)
        s.assign(step, "sp1")

        self.assertEqual(uc.execute(ClaimInput(role="agent")).as_dict()["workflow_config"], {})


class TestClaimTask(unittest.TestCase):
    def _uc(self, store, config=None):
        return ClaimStepUseCase(
            store, spec_flow_for(METAS, store), FakeWorktrees(), FakeWorkers(), config or FakeConfig(), FakeGithubBudget())

    def test_claims_ready_task(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.view.step.id, bid)

    def test_one_agent_role_claims_a_ready_step_of_any_stage(self):
        s = FakeStore()
        item = s.create_item("i", "a description", workflow="standard", shortcode="GRID")
        review = s.create_step(stage="review", role="agent", item=item)
        claimed = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(claimed.view.step.id, review)
        self.assertEqual(claimed.view.step.stage, "review")

    def test_the_claim_resolves_the_step_file_from_the_stage_not_the_role(self):
        s = FakeStore()
        item = s.create_item("i", "a description", workflow="standard", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        claimed = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(claimed.step_file, "coder")
        self.assertNotEqual(claimed.step_file, claimed.view.step.role)

    def test_records_model_from_role_frontmatter(self):
        s = FakeStore()
        bid = s.create_step(stage="build", role="agent",
                            item=s.create_item("i", "a description", workflow="standard", shortcode="GRID"))
        self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(bid).model, "sonnet")

    def test_records_model_for_a_workflow_less_step_from_its_own_frontmatter(self):
        s = FakeStore()
        bid = s.create_step(stage="audit", role="agent",
                            item=s.create_item("i", "a description", shortcode="GRID"))
        flow = FlowService(FakeFs({"audit": {"model": "sonnet", "step": "audit"}}), s, PromptsConfig())
        uc = ClaimStepUseCase(s, flow, FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget())
        uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(bid).model, "sonnet")

    def test_nothing_ready_returns_none(self):
        self.assertIsNone(self._uc(FakeStore()).execute(ClaimInput(role="agent")))

    def test_item_scoped_claim_ignores_a_ready_step_of_the_same_role_in_a_different_item(self):
        s = FakeStore()
        other_item = s.create_item("i1", "a description", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=other_item)
        item = s.create_item("i2", "a description", shortcode="GRID")
        wanted = s.create_step(stage="build", role="agent", item=item)
        claimed = self._uc(s).execute(ClaimInput(role="agent", item=item))
        self.assertEqual(claimed.view.step.id, wanted)

    def test_stage_scoped_claim_ignores_a_ready_step_of_the_same_role_and_item_at_a_different_stage(self):
        s = FakeStore()
        item = s.create_item("i", "a description", workflow="standard", shortcode="GRID")
        s.create_step(stage="review-conflict", role="agent", item=item)
        wanted = s.create_step(stage="await-merge", role="agent", item=item)
        claimed = self._uc(s).execute(ClaimInput(role="agent", item=item, stage="await-merge"))
        self.assertEqual(claimed.view.step.id, wanted)

    def test_omitting_item_and_stage_still_claims_the_first_ready_step_of_the_role(self):
        s = FakeStore()
        item = s.create_item("i", "a description", workflow="standard", shortcode="GRID")
        first = s.create_step(stage="review-conflict", role="agent", item=item)
        s.create_step(stage="await-merge", role="agent", item=item)
        claimed = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(claimed.view.step.id, first)

    def _inprogress(self, s, tid, owner):
        s.update_state(tid, State.RUNNING)
        s.assign(tid, owner)

    def _idempotent_uc(self, s, workers):
        return ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(), workers, FakeConfig(spawn="sp1"), FakeGithubBudget())

    def test_idempotent_returns_assigned_inflight_without_a_fresh_claim(self):
        s = FakeStore()
        assigned = create_owned_step(s, "build: x", stage="build", role="agent")
        self._inprogress(s, assigned, "sp1")
        later = create_owned_step(s, "build: y", stage="build", role="agent")
        resp = self._idempotent_uc(s, FakeWorkers(assigned={"sp1": assigned})).execute(
            ClaimInput(role="agent"))
        self.assertEqual(resp.view.step.id, assigned)
        self.assertEqual(s.get_node(later).state, "queued")

    def test_idempotent_refuses_a_further_claim_when_assignment_is_done(self):
        s = FakeStore()
        old = create_owned_step(s, "build: x", stage="build", role="agent")
        s.complete_node(old, "done")
        fresh = create_owned_step(s, "build: y", stage="build", role="agent")
        uc = self._idempotent_uc(s, FakeWorkers(assigned={"sp1": old}))
        with self.assertRaisesRegex(UseCaseError, "sp1.*%s" % old):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(fresh).state, "queued")

    def test_idempotent_refuses_a_further_claim_when_reassigned_to_another_worker(self):
        s = FakeStore()
        stolen = create_owned_step(s, "build: x", stage="build", role="agent")
        self._inprogress(s, stolen, "other")
        fresh = create_owned_step(s, "build: y", stage="build", role="agent")
        uc = self._idempotent_uc(s, FakeWorkers(assigned={"sp1": stolen}))
        with self.assertRaises(UseCaseError):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(fresh).state, "queued")

    def test_resume_after_a_real_claim_ready_agrees_on_owner(self):
        s = FakeStore(config=FakeConfig(spawn="sp1"))
        step = create_owned_step(s, "build: x", stage="build", role="agent")
        workers = FakeWorkers()
        uc = ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(), workers, FakeConfig(spawn="sp1"), FakeGithubBudget())
        first = uc.execute(ClaimInput(role="agent"))
        self.assertEqual(first.view.step.id, step)
        resume = uc.execute(ClaimInput(role="agent"))
        self.assertEqual(resume.view.step.id, step)

    def test_idempotent_refuses_a_further_claim_when_assigned_step_is_gone(self):
        s = FakeStore()
        fresh = create_owned_step(s, "build: y", stage="build", role="agent")
        uc = self._idempotent_uc(s, FakeWorkers(assigned={"sp1": "ghost"}))
        with self.assertRaises(UseCaseError):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(fresh).state, "queued")

    def test_idempotent_path_does_not_reclaim_on_assembly_failure(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        x = s.create_step(stage="build", role="agent", item=item)
        self._inprogress(s, x, "sp1")
        uc = ClaimStepUseCase(
            s, spec_flow_for(SPEC_METAS, s),
            FakeWorktrees(sync_specs_error=RuntimeError("net")),
            FakeWorkers(assigned={"sp1": x}), FakeConfig(spawn="sp1"), FakeGithubBudget())
        with self.assertRaises(RuntimeError):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(x).state, "running")
        self.assertEqual(s.get_node(x).claimed_by, "sp1")

    def test_fresh_claim_reclaims_on_assembly_failure(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        x = s.create_step(stage="build", role="agent", item=item)
        uc = ClaimStepUseCase(
            s, spec_flow_for(SPEC_METAS, s),
            FakeWorktrees(sync_specs_error=RuntimeError("net")),
            FakeWorkers(), FakeConfig(spawn="sp1"), FakeGithubBudget())
        with self.assertRaises(RuntimeError):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(x).state, "queued")

    def test_carries_the_resolved_pin(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="lightcycle/spec-driven@abc", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.pin, "lightcycle/spec-driven@abc")

    def test_stamps_spawn_id_when_present(self):
        s = FakeStore()
        create_owned_step(s, "build: x", stage="build", role="agent")
        workers = FakeWorkers()
        ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(), workers, FakeConfig(spawn="sp1"), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        self.assertEqual(len(workers.stamped), 1)

    def test_unreadable_registry_on_step_for_propagates_without_claiming(self):
        s = FakeStore(config=FakeConfig(spawn="sp1"))
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        workers = FakeWorkers(raise_on_step_for=True)
        uc = ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(), workers, FakeConfig(spawn="sp1"), FakeGithubBudget())
        with self.assertRaises(RegistryUnreadable):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(bid).state, "queued")

    def test_unreadable_registry_on_set_step_reclaims_the_step(self):
        s = FakeStore(config=FakeConfig(spawn="sp1"))
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        workers = FakeWorkers(raise_on_set_step=True)
        uc = ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(), workers, FakeConfig(spawn="sp1"), FakeGithubBudget())
        with self.assertRaises(RegistryUnreadable):
            uc.execute(ClaimInput(role="agent"))
        self.assertEqual(s.get_node(bid).state, "queued")
        self.assertFalse(s.get_node(bid).claimed_by)

    def test_missing_required_input_routes_to_human(self):
        s = FakeStore()
        bid = s.create_step(stage="build", role="agent",
                            item=s.create_item("i", "a description", workflow="standard", shortcode="GRID"))
        resp = ClaimStepUseCase(
            s, flow_for(SPEC_METAS, s), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp)
        node = s.get_node(bid)
        self.assertEqual(node.role, "human")
        self.assertIn("missing required input(s): spec", node.park.needs or "")
        self.assertTrue((node.park.reason or "").strip())
        self.assertNotEqual(node.park.needs, node.park.reason)

    def test_unresolvable_workflow_selector_routes_to_human(self):
        s = FakeStore()
        bid = s.create_step(stage="build", role="agent",
                            item=s.create_item("i", "a description", workflow="ghost/whatever", shortcode="GRID"))
        resp = ClaimStepUseCase(
            s, _BrokenSelectorFlow(), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp)
        node = s.get_node(bid)
        self.assertEqual(node.role, "human")
        self.assertIn("ghost/whatever", node.park.reason or "")
        self.assertIn("could not be resolved", node.park.needs or "")
        self.assertTrue((node.park.reason or "").strip())
        self.assertNotEqual(node.park.needs, node.park.reason)

    def test_missing_required_input_park_can_be_unblocked_symmetrically(self):
        s = FakeStore()
        bid = s.create_step(stage="build", role="agent",
                            item=s.create_item("i", "a description", workflow="standard", shortcode="GRID"))
        ClaimStepUseCase(
            s, flow_for(SPEC_METAS, s), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        node_before = s.get_node(bid)
        expected_reason = node_before.park.reason
        expected_needs = node_before.park.needs
        UnblockStepUseCase(s, flow_for(SPEC_METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        node = s.get_node(bid)
        self.assertIsNone(node.park.needs)
        self.assertNotIn("BLOCKED:", node.notes or "")
        self.assertIn(
            "PARK RESOLVED: reason=%s | needs=%s" % (expected_reason, expected_needs),
            node.notes or "",
        )
        self.assertEqual(node.role, "agent")

    def test_resolves_spec_path_against_specs_root(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.spec_path, os.path.join("/specs", "specs/X.md"))

    def test_resolves_project_subdir_spec_path_against_specs_root(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "myproject/LC-1-my-spec.md")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(
            resp.spec_path, os.path.join("/specs", "myproject/LC-1-my-spec.md")
        )

    def test_hands_over_the_items_description(self):
        s = FakeStore()
        item = s.create_item("st", "the settled design", workflow="spec-driven", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.description, "the settled design")

    def test_the_description_is_the_items_not_the_steps(self):
        s = FakeStore()
        item = s.create_item("st", "the item's design", workflow="spec-driven", shortcode="GRID")
        sid = s.create_step(stage="build", role="agent", item=item)
        s.edit_node(sid, description="the step's own note")
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.description, "the item's design")

    def test_resolves_repo_path_against_projects_root(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_project("acme/app", local_path=os.path.join("/projects", "app"))
        s.add_artifact(item, "repo", "app")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.repo_path, os.path.join("/projects", "app"))

    def test_resolves_absolute_repo_path_directly(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "repo", "/elsewhere/app")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.repo_path, "/elsewhere/app")

    def test_omits_repo_path_when_no_repo_artifact(self):
        s = FakeStore()
        create_owned_step(s, "build: x", stage="build", role="agent")
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp.repo_path)

    def test_claim_exposes_the_declared_phase(self):
        s = FakeStore()
        s.create_step(stage="build", role="agent",
                     item=s.create_item("i", "a description", workflow="standard", shortcode="GRID"))
        metas = {"coder": {"model": "sonnet", "step": "build", "phase": "spec",
                           "routes": {"done": "review"}}}
        resp = ClaimStepUseCase(
            s, flow_for(metas, s), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.phase, "spec")

    def test_claim_phase_is_none_when_undeclared(self):
        s = FakeStore()
        create_owned_step(s, "build: x", stage="build", role="agent")
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp.phase)

    def test_ensure_failure_rolls_back_claim_to_ready(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        uc = ClaimStepUseCase(
            s, flow_for(METAS, s), FakeWorktrees(ensure_error=RuntimeError("boom")),
            FakeWorkers(), FakeConfig(), FakeGithubBudget())
        with self.assertRaises(RuntimeError):
            uc.execute(ClaimInput(role="agent"))
        t = s.get_node(bid)
        self.assertEqual(str(t.state), "queued")
        self.assertIsNone(t.claimed_by)

    def test_claim_syncs_specs_when_a_spec_artifact_is_present(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        s.create_step(stage="build", role="agent", item=item)
        worktrees = FakeWorktrees()

        ClaimStepUseCase(
            s, spec_flow_for(METAS, s), worktrees, FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))

        self.assertEqual(worktrees.sync_specs_calls, 1)

    def test_claim_does_not_sync_specs_without_a_spec_artifact(self):
        s = FakeStore()
        create_owned_step(s, "build: x", stage="build", role="agent")
        worktrees = FakeWorktrees()

        ClaimStepUseCase(
            s, flow_for(METAS, s), worktrees, FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))

        self.assertEqual(worktrees.sync_specs_calls, 0)

    def test_a_brief_attached_before_the_spec_is_not_read_as_the_spec(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "brief", "specs/X-brief.md", kind="filepath")
        s.add_artifact(item, "spec", "specs/X.md", kind="filepath")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.spec_path, os.path.join("/specs", "specs/X.md"))

    def test_no_spec_path_when_the_workflow_provides_nothing(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md", kind="filepath")
        s.create_step(stage="build", role="agent", item=item)
        worktrees = FakeWorktrees()
        resp = ClaimStepUseCase(
            s, flow_for(METAS, s), worktrees, FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp.spec_path)
        self.assertEqual(worktrees.sync_specs_calls, 0)

    def test_sync_specs_failure_reclaims_the_step_and_propagates(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        bid = s.create_step(stage="build", role="agent", item=item)
        uc = ClaimStepUseCase(
            s, spec_flow_for(METAS, s), FakeWorktrees(sync_specs_error=RuntimeError("boom")),
            FakeWorkers(), FakeConfig(), FakeGithubBudget())

        with self.assertRaises(RuntimeError):
            uc.execute(ClaimInput(role="agent"))

        t = s.get_node(bid)
        self.assertEqual(str(t.state), "queued")
        self.assertIsNone(t.claimed_by)


class TestClaimConfigWithRealSteps(unittest.TestCase):
    def _uc(self, store):
        return ClaimStepUseCase(
            store,
            FlowService(_RealFs(), store, _RealConfig()),
            FakeWorktrees(),
            FakeWorkers(),
            FakeConfig(), FakeGithubBudget())

    def test_surfaces_extra_frontmatter_as_config(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "pr", "https://github.com/x/y/pull/1")
        s.create_step(stage="watch-ci", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertEqual(resp.config, {"ci-wait": "15m"})

    def test_omits_config_when_step_has_no_extra_frontmatter(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/X.md")
        s.create_step(stage="build", role="agent", item=item)
        resp = self._uc(s).execute(ClaimInput(role="agent"))
        self.assertIsNone(resp.config)


class TestClaimConfigOmitsAlwaysRun(unittest.TestCase):
    def test_always_run_stays_out_of_the_claim_config(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        metas = {"coder": {"model": "sonnet", "step": "build", "always-run": True, "ci-wait": "1m"}}

        resp = ClaimStepUseCase(
            s, flow_for(metas, s), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))

        self.assertNotIn("always-run", resp.config)
        self.assertEqual(resp.config["ci-wait"], "1m")


class TestClaimConfigOmitsPrincipalOutput(unittest.TestCase):
    def test_principal_output_stays_out_of_the_claim_config(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        metas = {"coder": {
            "model": "sonnet", "step": "build", "principal-output": "code", "ci-wait": "1m"}}

        resp = ClaimStepUseCase(
            s, flow_for(metas, s), FakeWorktrees(), FakeWorkers(), FakeConfig(), FakeGithubBudget()).execute(ClaimInput(role="agent"))

        self.assertNotIn("principal-output", resp.config)
        self.assertEqual(resp.config["ci-wait"], "1m")


class TestClaimRecordsEffort(unittest.TestCase):
    def _claim(self, meta):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        step = s.create_step(stage="build", role="agent", item=item)
        metas = {"coder": {"model": "sonnet", "step": "build", "ci-wait": "1m", **meta}}
        resp = ClaimStepUseCase(
            s, flow_for(metas, s), FakeWorktrees(), FakeWorkers(), FakeConfig(),
            FakeGithubBudget()).execute(ClaimInput(role="agent"))
        return s.get_node(step), resp

    def test_claim_records_the_declared_effort(self):
        step, resp = self._claim({"effort": "low"})
        self.assertEqual(step.effort, "low")
        self.assertNotIn("effort", resp.config)

    def test_claim_without_effort_records_none(self):
        step, _resp = self._claim({})
        self.assertIsNone(step.effort)


class TestBlockTask(unittest.TestCase):
    def test_routes_to_human_with_resume(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="decide X", reason="oops")
        )
        t = s.get_node(bid)
        self.assertEqual(t.role, "human")
        self.assertEqual(t.park.needs, "decide X")

    def test_empty_reason_raises(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        with self.assertRaises(UseCaseError):
            BlockStepUseCase(s).execute(BlockInput(step=bid, needs="decide X", reason=""))

    def test_resume_fields_round_trip(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="decide X", reason="oops", tried="a,b")
        )
        t = s.get_node(bid)
        self.assertEqual(t.park.reason, "oops")
        self.assertEqual(t.park.tried, "a,b")


class TestFlowCheck(unittest.TestCase):
    def test_returns_owner_routes_and_analysis(self):
        s = FakeStore()
        resp = FlowCheckUseCase(flow_for(METAS, s)).execute(FlowCheckInput())
        self.assertEqual(resp.owner["build"], "agent")
        self.assertEqual(resp.routes["build"], {"done": "review"})
        self.assertIn("ok", resp.analysis)
        self.assertEqual(resp.hooks, {})

    def test_hooks_surfaced_from_arbitrary_on_key(self):
        metas = {"deployer": {"model": "sonnet", "step": "deploy", "on_ship_it": True}}
        s = FakeStore()
        resp = FlowCheckUseCase(flow_for(metas, s)).execute(FlowCheckInput())
        self.assertEqual(resp.hooks, {"on_ship_it": ["deploy"]})


class TestUnblockTask(unittest.TestCase):
    def test_flips_back_to_agent_role(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="human")
        resp = UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        self.assertEqual(resp.role, "agent")
        self.assertEqual(s.get_node(bid).role, "agent")
        self.assertEqual(s.get_node(bid).notes or "", "")

    def test_block_then_single_unblock_restores_role_on_fake_store(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(BlockInput(step=bid, needs="decide X", reason="oops"))
        resp = UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        self.assertEqual(resp.role, "agent")
        self.assertEqual(s.get_node(bid).role, "agent")

    def test_block_then_single_unblock_restores_role_on_sqlite_store(self):
        s = make_sqlite_store()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(BlockInput(step=bid, needs="decide X", reason="oops"))
        resp = UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        self.assertEqual(resp.role, "agent")
        self.assertEqual(s.get_node(bid).role, "agent")

    def test_no_agent_owner_raises(self):
        s = FakeStore()
        bid = create_owned_step(s, "a todo", role="human")
        with self.assertRaises(UseCaseError):
            UnblockStepUseCase(
                s, flow_for(METAS, s), spin_port=FakeSpinPort()
            ).execute(UnblockInput(step=bid))

    def test_clears_needs_and_blocked_note(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="confirm approach", reason="oops")
        )
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        t = s.get_node(bid)
        self.assertIsNone(t.park.needs)
        self.assertNotIn("BLOCKED:", t.notes or "")
        self.assertIn("PARK RESOLVED: reason=oops | needs=confirm approach", t.notes or "")

    def test_unblock_history_note_includes_tried(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="decide X", reason="oops", tried="a,b")
        )
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        t = s.get_node(bid)
        self.assertIsNone(t.park.reason)
        self.assertIsNone(t.park.needs)
        self.assertIsNone(t.park.tried)
        self.assertIn(
            "PARK RESOLVED: reason=oops | needs=decide X | tried=a,b", t.notes or ""
        )

    def test_preserves_notes_unrelated_to_block(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        s.note(bid, "from review: lgtm")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="confirm approach", reason="oops")
        )
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        t = s.get_node(bid)
        notes = t.notes or ""
        self.assertIn("from review: lgtm", notes)
        self.assertNotIn("BLOCKED:", notes)
        self.assertIn("PARK RESOLVED: reason=oops | needs=confirm approach", notes)
        self.assertLess(
            notes.index("from review: lgtm"),
            notes.index("PARK RESOLVED:"),
        )

    def test_unblock_collapses_multiline_reason_into_one_history_line(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(
            BlockInput(step=bid, needs="decide X", reason="line one\nline two")
        )
        before_lines = (s.get_node(bid).notes or "").split("\n")
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=FakeSpinPort()).execute(
            UnblockInput(step=bid)
        )
        t = s.get_node(bid)
        notes = t.notes or ""
        lines = notes.split("\n")
        self.assertEqual(len(lines), len(before_lines))
        history_lines = [l for l in lines if l.startswith("PARK RESOLVED:")]
        self.assertEqual(len(history_lines), 1)
        self.assertIn("reason=line one line two", history_lines[0])
        self.assertNotIn("line one\nline two", notes)

    def test_clears_the_steps_spin_streak(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="human")
        spin_port = FakeSpinPort({"steps": {bid: {"count": 3, "since": 0, "last_line": "x"}}})
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=spin_port).execute(
            UnblockInput(step=bid)
        )
        self.assertIsNone(spin_port.load().entry(bid))

    def test_unblock_without_a_spin_streak_is_a_noop_for_spin_state(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="human")
        spin_port = FakeSpinPort({})
        UnblockStepUseCase(s, flow_for(METAS, s), spin_port=spin_port).execute(
            UnblockInput(step=bid)
        )
        self.assertEqual(spin_port.load(), SpinLedger())

    def test_a_failing_route_leaves_the_earlier_writes_unapplied(self):
        s = FakeStore()
        bid = create_owned_step(s, "build: x", stage="build", role="agent")
        BlockStepUseCase(s).execute(BlockInput(step=bid, needs="decide X", reason="oops"))
        before = s.get_node(bid)
        before_metadata = (before.park.reason, before.park.needs, before.park.tried)
        before_notes = before.notes

        def raising_assign(tid, assignee):
            raise RuntimeError("boom")

        s.assign = raising_assign
        with self.assertRaises(RuntimeError):
            UnblockStepUseCase(
                s, flow_for(METAS, s), spin_port=FakeSpinPort()
            ).execute(UnblockInput(step=bid))
        after = s.get_node(bid)
        self.assertEqual(
            (after.park.reason, after.park.needs, after.park.tried), before_metadata
        )
        self.assertEqual(after.notes, before_notes)
        self.assertEqual(after.role, "human")


if __name__ == "__main__":
    unittest.main()
