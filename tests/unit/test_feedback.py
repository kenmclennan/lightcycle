import datetime
import json
import unittest

from lightcycle.application.errors import UseCaseError
from lightcycle.application.feedback import (
    ReflectInput,
    ReflectUseCase,
    RetroInput,
    RetroUseCase,
    WorklogInput,
    WorklogUseCase,
)
from lightcycle.application.feedback.retro_scope import (
    LastNScope,
    PendingScope,
    ProjectScope,
    RetroScope,
    SinceScope,
    SubjectScope,
)
from lightcycle.application.services.flow import FlowService
from lightcycle.application.work.pending_reflections import pending_reflection_count
from lightcycle.domain.feedback import UNLABELED_MODEL, Reflection
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step

_METAS = {"reviewer": {"model": "opus", "step": "review", "signals": {"review_rounds": "rejected"}}}


class FakeWorktrees:
    def __init__(self, specs_path="/specs", specs_path_error=None):
        self._specs_path = specs_path
        self._specs_path_error = specs_path_error

    def context_path(self):
        if self._specs_path_error is not None:
            raise self._specs_path_error
        return self._specs_path


def _flow(store):
    return FlowService(FakeFs(_METAS), store)


class _RefCfg:
    def default_origin(self):
        return "lightcycle"


class _WFSource:
    def __init__(self, names, sha="abc"):
        self._names = names
        self._sha = sha

    def current_sha(self, origin):
        return self._sha

    def workflow_names(self, origin, sha):
        return list(self._names)

    def pinned_bundle(self, origin, sha):
        return "/bundle"


def _spec_flow(store):
    return FlowService(
        FakeFs(_METAS, workflow=graph_text_from_metas(_METAS, provides={"spec"})), store
    )


def _add_reflection(store, node_id, feedback):
    store.add_artifact(
        node_id, "reflection", json.dumps({"step": node_id, "feedback": feedback, "spec_hash": "h"})
    )


_LAYER_METAS = {
    "reviewer": {"model": "opus", "step": "review", "review": "done", "phase": "code",
                 "routes": {"done": "merge", "rejected": "review"}},
}


class TestRetroLayerFigures(unittest.TestCase):
    def _rig(self, run_state):
        s = FakeStore()
        item = s.create_item("stacked", "a description", workflow="standard")
        pid = s.open_pass(item)
        rid = s.open_run(item, pid, "code")
        s.set_pr(rid, "https://github.com/a/b/pull/3")
        s.set_stack_seen(rid, json.dumps([
            {"number": n, "state": "merged", "head_ref": "l%d" % n, "base": None}
            for n in (1, 2, 3)
        ]))
        s.close_run(rid, run_state)
        for n in (1, 2, 3):
            k = s.create_step(stage="review", role="agent", item=item)
            s.set_step_pass(k, pid)
            s.add_artifact(k, "review-findings", json.dumps([{
                "severity": "low", "kind": "style", "file": None, "line": None,
                "summary": "nit", "layer": n}]), internal=True)
            s.complete_node(k, "rejected")
        return s, item

    def _row(self, s, item):
        flow = FlowService(FakeFs(_LAYER_METAS), s)
        return RetroUseCase(s, flow).execute(RetroInput(subject=item)).item_signals[0]

    def test_a_merged_three_layer_stack_is_one_item_with_three_prs(self):
        s, item = self._rig("merged")
        row = self._row(s, item)
        self.assertEqual((row.prs, row.prs_merged), (3, 3))
        self.assertEqual(
            row.layers,
            [{"layer": str(n), "rejections": 1, "findings": 1} for n in (1, 2, 3)])

    def test_a_listed_pass_outcome_is_not_a_layer_rejection(self):
        s, item = self._rig("merged")
        metas = {"reviewer": dict(_LAYER_METAS["reviewer"], review="done, rejected")}
        row = RetroUseCase(s, FlowService(FakeFs(metas), s)).execute(
            RetroInput(subject=item)).item_signals[0]
        self.assertEqual([figure["rejections"] for figure in row.layers], [0, 0, 0])

    def test_an_abandoned_stack_has_prs_but_none_merged(self):
        s, item = self._rig("abandoned")
        row = self._row(s, item)
        self.assertEqual((row.prs, row.prs_merged), (3, 0))

    def test_a_pass_row_counts_only_that_passs_runs(self):
        s, item = self._rig("merged")
        second = s.open_pass(item)
        rid = s.open_run(item, second, "code")
        s.set_pr(rid, "https://github.com/a/b/pull/9")
        k = s.create_step(stage="review", role="agent", item=item)
        s.set_step_pass(k, second)
        s.complete_node(k, "done")
        rows = RetroUseCase(s, FlowService(FakeFs(_LAYER_METAS), s)).execute(
            RetroInput(subject=item)).item_signals
        self.assertEqual(rows[0].prs, 4)
        pass_one = [st for st in s.children(item) if st.pass_id != second]
        figures = RetroUseCase(s, FlowService(FakeFs(_LAYER_METAS), s))._figures_resolver()
        self.assertEqual(figures(s.get_node(item), pass_one)["prs"], 3)


class TestReflect(unittest.TestCase):
    def test_records_reflection_on_the_task_with_spec_hash(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        s.add_artifact(item, "spec", "/specs/x.md")
        k = s.create_step(stage="build", role="agent", item=item)
        fs = FakeFs(files={"/specs/x.md": b"spec body"})
        resp = ReflectUseCase(s, fs, FakeWorktrees(), _spec_flow(s)).execute(
            ReflectInput(step=k, feedback="went well")
        )
        self.assertEqual(resp.reflection.step, k)
        refl = json.loads(s.item_artifacts(k)[0].value)
        self.assertEqual(refl["step"], k)
        self.assertEqual(refl["feedback"], "went well")
        self.assertNotEqual(refl["spec_hash"], "unknown")

    def test_unknown_spec_hash_when_no_spec(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        k = s.create_step(stage="build", role="human", item=item)
        ReflectUseCase(s, FakeFs(), FakeWorktrees(), _spec_flow(s)).execute(
            ReflectInput(step=k, feedback="fb")
        )
        refl = json.loads(s.item_artifacts(k)[0].value)
        self.assertEqual(refl["spec_hash"], "unknown")

    def test_reflection_artifact_is_internal(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        k = s.create_step(stage="build", role="human", item=item)
        ReflectUseCase(s, FakeFs(), FakeWorktrees(), _spec_flow(s)).execute(
            ReflectInput(step=k, feedback="fb")
        )
        arts = [a for a in s.item_artifacts(k) if a.type == "reflection"]
        self.assertTrue(arts[0].internal)

    def test_relative_spec_path_resolves_against_specs_path(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        s.add_artifact(item, "spec", "lightcycle/x.md")
        k = s.create_step(stage="build", role="agent", item=item)
        fs = FakeFs(files={"/specs-root/lightcycle/x.md": b"spec body"})
        resp = ReflectUseCase(
            s, fs, FakeWorktrees(specs_path="/specs-root"), _spec_flow(s)
        ).execute(ReflectInput(step=k, feedback="went well"))
        refl = json.loads(s.item_artifacts(k)[0].value)
        self.assertNotEqual(refl["spec_hash"], "unknown")
        self.assertEqual(refl["spec_hash"], Reflection.spec_hash_of(b"spec body"))
        self.assertEqual(resp.reflection.spec_hash, Reflection.spec_hash_of(b"spec body"))

    def test_specs_path_resolution_failure_falls_back_to_unknown(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        s.add_artifact(item, "spec", "lightcycle/x.md")
        k = s.create_step(stage="build", role="agent", item=item)
        worktrees = FakeWorktrees(specs_path_error=UseCaseError("not registered"))
        resp = ReflectUseCase(s, FakeFs(), worktrees, _spec_flow(s)).execute(
            ReflectInput(step=k, feedback="fb")
        )
        refl = json.loads(s.item_artifacts(k)[0].value)
        self.assertEqual(refl["spec_hash"], "unknown")
        self.assertEqual(resp.reflection.spec_hash, "unknown")

    def test_a_brief_attached_before_the_spec_is_not_hashed_as_the_spec(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="w")
        s.add_artifact(item, "brief", "/specs/x-brief.md", kind="filepath")
        s.add_artifact(item, "spec", "/specs/x.md", kind="filepath")
        k = s.create_step(stage="build", role="agent", item=item)
        fs = FakeFs(files={"/specs/x-brief.md": b"brief body", "/specs/x.md": b"spec body"})
        resp = ReflectUseCase(s, fs, FakeWorktrees(), _spec_flow(s)).execute(
            ReflectInput(step=k, feedback="fb")
        )
        self.assertEqual(resp.reflection.spec_hash, Reflection.spec_hash_of(b"spec body"))

    def test_refuses_an_item_with_no_pinned_workflow(self):
        s = FakeStore()
        k = create_owned_step(s, "loose step", role="human")
        with self.assertRaises(UseCaseError):
            ReflectUseCase(s, FakeFs(), FakeWorktrees(), _spec_flow(s)).execute(
                ReflectInput(step=k, feedback="fb")
            )
        self.assertIsNotNone(s.get_node(k))
        self.assertEqual([a for a in s.item_artifacts(k) if a.type == "reflection"], [])

    def test_refuses_an_item_whose_workflow_cannot_be_loaded(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="ghost/whatever")
        k = s.create_step(stage="build", role="agent", item=item)
        flow = FlowService(
            FakeFs(_METAS), s, config=_RefCfg(), workflow_source=_WFSource(["a"], sha=None)
        )
        with self.assertRaises(UseCaseError) as caught:
            ReflectUseCase(s, FakeFs(), FakeWorktrees(), flow).execute(
                ReflectInput(step=k, feedback="fb")
            )
        self.assertIn("ghost/whatever", str(caught.exception))
        self.assertIsNotNone(s.get_node(k))
        self.assertEqual([a for a in s.item_artifacts(k) if a.type == "reflection"], [])


class TestRetroItemScope(unittest.TestCase):
    def test_story_scope_returns_single_row(self):
        s = FakeStore()
        item = s.create_item("standalone item", "a description")
        k = s.create_step(stage="build", role="agent", item=item)
        _add_reflection(s, k, "item feedback")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(resp.reflection_count, 1)
        self.assertEqual(resp.feedback[0].text, "item feedback")
        self.assertEqual(len(resp.item_signals), 1)
        self.assertEqual(resp.item_signals[0].item.id, item)
        self.assertEqual(resp.item_signals[0].reflections, 1)

    def test_story_scope_with_no_tasks(self):
        s = FakeStore()
        item = s.create_item("empty item", "a description")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(resp.reflection_count, 0)
        self.assertEqual(len(resp.item_signals), 1)
        self.assertEqual(resp.item_signals[0].item.id, item)

    def test_story_with_rejected_task_tallies_signal(self):
        s = FakeStore()
        item = s.create_item("item", "a description", workflow="standard")
        k = s.create_step(stage="review", role="agent", item=item)
        s.complete_node(k, "rejected")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(resp.item_signals[0].signals.get("review_rounds"), {UNLABELED_MODEL: 1})

    def test_each_item_is_tallied_with_its_own_workflow_signals(self):
        s = FakeStore()
        wf_a = "entry: review\n\nedges:\n  review  rejected  review\n\nsignals:\n  review  rounds_a  rejected\n"
        wf_b = "entry: review\n\nedges:\n  review  rejected  review\n\nsignals:\n  review  rounds_b  rejected\n"
        flow = FlowService(FakeFs(_METAS, workflow={"wf-a": wf_a, "wf-b": wf_b}), s)
        a = s.create_item("a", "a description", workflow="wf-a")
        b = s.create_item("b", "a description", workflow="wf-b")
        s.complete_node(s.create_step(stage="review", role="agent", item=a), "rejected")
        s.complete_node(s.create_step(stage="review", role="agent", item=b), "rejected")
        s.complete_node(a, "merged")
        s.complete_node(b, "merged")

        rows = {r.item.id: r.signals for r in RetroUseCase(s, flow).execute(RetroInput(last=2)).item_signals}

        self.assertIn("rounds_a", rows[a])
        self.assertNotIn("rounds_b", rows[a])
        self.assertIn("rounds_b", rows[b])
        self.assertNotIn("rounds_a", rows[b])

    def test_an_unresolvable_item_workflow_yields_empty_signals_not_a_raise(self):
        s = FakeStore()
        flow = FlowService(FakeFs(_METAS, workflow={"wf-a": "entry: review\n"}), s)
        item = s.create_item("gone", "a description", workflow="pruned-workflow")
        s.complete_node(s.create_step(stage="review", role="agent", item=item), "rejected")

        resp = RetroUseCase(s, flow).execute(RetroInput(subject=item))

        self.assertEqual(resp.item_signals[0].signals, {})

    def test_item_level_only_reflection_counts(self):
        s = FakeStore()
        item = s.create_item("item-level feedback only", "a description")
        _add_reflection(s, item, "item-level feedback")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(resp.reflection_count, 1)

    def test_unparseable_reflection_is_reported_as_unreadable_not_dropped_silently(self):
        s = FakeStore()
        item = s.create_item("item with a corrupt reflection", "a description")
        s.add_artifact(item, "reflection", "not valid json")
        _add_reflection(s, item, "good feedback")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(resp.reflection_count, 1)
        self.assertEqual(resp.unreadable, ["not valid json"])


class TestRetroSinceScope(unittest.TestCase):
    def test_since_aggregates_closed_tasks_across_stories(self):
        s = FakeStore()
        story1 = s.create_item("story1", "a description")
        k1 = s.create_step(stage="build", role="agent", item=story1)
        s.complete_node(k1, "done")
        _add_reflection(s, k1, "reflection from story1")

        story2 = s.create_item("story2", "a description")
        k2 = s.create_step(stage="build", role="agent", item=story2)
        s.complete_node(k2, "done")
        _add_reflection(s, k2, "reflection from story2")

        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(since="2020-01-01"))
        self.assertEqual(resp.reflection_count, 2)
        self.assertEqual(len(resp.item_signals), 2)
        story_ids = {row.item.id for row in resp.item_signals}
        self.assertIn(story1, story_ids)
        self.assertIn(story2, story_ids)

    def test_since_excludes_open_tasks(self):
        s = FakeStore()
        item = s.create_item("item", "a description")
        k = s.create_step(stage="build", role="agent", item=item)
        _add_reflection(s, k, "not closed yet")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(since="2020-01-01"))
        self.assertEqual(resp.reflection_count, 0)

    def test_since_label_in_response(self):
        s = FakeStore()
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(since="2024-06-01"))
        self.assertEqual(resp.subject, "since:2024-06-01")

    def test_since_includes_epicless_story_task(self):
        s = FakeStore()
        item = s.create_item("epicless item", "a description")
        s._records[item]["parent"] = None
        k = s.create_step(role="agent", item=item)
        s.complete_node(k, "done")
        _add_reflection(s, k, "epicless fb")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(since="2020-01-01"))
        self.assertEqual(resp.reflection_count, 1)


class TestRetroProjectScope(unittest.TestCase):
    def _closed_item(self, s, title, project, text):
        item = s.create_item(title, "a description", project=project)
        s.complete_node(item, "merged")
        k = s.create_step(stage="build", role="agent", item=item)
        s.complete_node(k, "done")
        _add_reflection(s, k, text)
        return item

    def test_project_scope_gathers_only_that_project(self):
        s = FakeStore()
        saga = self._closed_item(s, "saga work", "saga", "saga friction")
        self._closed_item(s, "lc work", None, "lc friction")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(project="saga"))
        self.assertEqual({row.item.id for row in resp.item_signals}, {saga})
        self.assertEqual(resp.reflection_count, 1)
        self.assertEqual(resp.subject, "project:saga")

    def test_project_scope_excludes_retroed_items(self):
        s = FakeStore()
        item = self._closed_item(s, "saga work", "saga", "friction")
        s.label_add(item, "retroed")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(project="saga"))
        self.assertEqual(resp.item_signals, [])

    def test_project_scope_matches_a_full_identity_stored_on_the_item(self):
        s = FakeStore()
        horde = self._closed_item(s, "horde work", "acme/horde", "horde friction")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(project="horde"))
        self.assertEqual({row.item.id for row in resp.item_signals}, {horde})
        self.assertEqual(resp.reflection_count, 1)


class TestRetroPendingScope(unittest.TestCase):
    def _closed_item(self, s, title, project, text):
        item = s.create_item(title, "a description", project=project)
        s.complete_node(item, "merged")
        k = s.create_step(stage="build", role="agent", item=item)
        s.complete_node(k, "done")
        _add_reflection(s, k, text)
        return item

    def test_pending_scope_gathers_feedback_across_projects_and_projectless_items(self):
        s = FakeStore()
        saga = self._closed_item(s, "saga work", "saga", "saga friction")
        lc = self._closed_item(s, "lc work", "lightcycle", "lc friction")
        orphan = self._closed_item(s, "orphan work", None, "orphan friction")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual({row.item.id for row in resp.item_signals}, {saga, lc, orphan})
        self.assertEqual(resp.reflection_count, 3)
        self.assertEqual(resp.subject, "pending")

    def test_pending_scope_excludes_feedback_less_items(self):
        s = FakeStore()
        item = s.create_item("no feedback", "a description")
        s.complete_node(item, "done")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual(resp.item_signals, [])

    def test_pending_scope_excludes_retroed_items(self):
        s = FakeStore()
        item = self._closed_item(s, "saga work", "saga", "friction")
        s.label_add(item, "retroed")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual(resp.item_signals, [])

    def test_pending_scope_reflection_count_matches_shared_helper(self):
        s = FakeStore()
        self._closed_item(s, "saga work", "saga", "saga friction")
        self._closed_item(s, "lc work", "lightcycle", "lc friction")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual(resp.reflection_count, pending_reflection_count(s))

    def test_pending_scope_counts_per_reflection_not_per_item(self):
        s = FakeStore()
        item = s.create_item("saga work", "a description")
        s.complete_node(item, "merged")
        s.add_artifact(item, "repo", "saga")
        k = s.create_step(stage="build", role="agent", item=item)
        s.complete_node(k, "done")
        _add_reflection(s, k, "first friction")
        _add_reflection(s, k, "second friction")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual(resp.reflection_count, 2)
        self.assertEqual(len(resp.item_signals), 1)

    def test_pending_scope_surfaces_feedback_from_a_closed_pass_of_a_still_open_item(self):
        s = FakeStore()
        item = s.create_item("looping item", "a description")
        pid = s.open_pass(item)
        k = s.create_step(stage="build", role="agent", item=item)
        s.set_step_pass(k, pid)
        s.complete_node(k, "done")
        _add_reflection(s, k, "loop friction")
        s.close_pass(pid)
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual({row.item.id for row in resp.item_signals}, {item})
        self.assertEqual([f.text for f in resp.feedback], ["loop friction"])

    def test_pending_scope_excludes_a_closed_pass_already_labelled_retroed(self):
        s = FakeStore()
        item = s.create_item("looping item", "a description")
        pid = s.open_pass(item)
        k = s.create_step(stage="build", role="agent", item=item)
        s.set_step_pass(k, pid)
        s.complete_node(k, "done")
        _add_reflection(s, k, "loop friction")
        s.close_pass(pid)
        s.label_add(pid, "retroed")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual(resp.item_signals, [])

    def test_pending_scope_includes_item_whose_only_reflection_is_item_level(self):
        s = FakeStore()
        item = s.create_item("item-level feedback only", "a description")
        _add_reflection(s, item, "item-level feedback")
        s.complete_node(item, "done")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        self.assertEqual({row.item.id for row in resp.item_signals}, {item})
        self.assertEqual(resp.reflection_count, 1)

    def test_pending_scope_never_resurfaces_a_retroed_pass_reflection_after_item_closes(self):
        s = FakeStore()
        item = s.create_item("looping item", "a description")

        pid1 = s.open_pass(item)
        k1 = s.create_step(stage="build", role="agent", item=item)
        s.set_step_pass(k1, pid1)
        s.complete_node(k1, "done")
        _add_reflection(s, k1, "pass one friction")
        s.close_pass(pid1)
        s.label_add(pid1, "retroed")

        pid2 = s.open_pass(item)
        k2 = s.create_step(stage="build", role="agent", item=item)
        s.set_step_pass(k2, pid2)
        s.complete_node(k2, "done")
        _add_reflection(s, k2, "pass two friction")
        s.close_pass(pid2)

        s.complete_node(item, "done")

        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(pending=True))
        texts = [f.text for f in resp.feedback]
        self.assertIn("pass two friction", texts)
        self.assertNotIn("pass one friction", texts)


class TestRetroLastScope(unittest.TestCase):
    def _make_closed_item(self, s, title):
        item = s.create_item(title, "a description")
        k = s.create_step(role="agent", item=item)
        _add_reflection(s, k, "fb from %s" % title)
        s.complete_node(item, "merged")
        return item

    def test_last_n_aggregates_exactly_n_closed_items(self):
        s = FakeStore()
        self._make_closed_item(s, "item1")
        self._make_closed_item(s, "item2")
        self._make_closed_item(s, "item3")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(last=2))
        self.assertEqual(resp.reflection_count, 2)
        self.assertEqual(len(resp.item_signals), 2)

    def test_last_1_gives_most_recent_item(self):
        s = FakeStore()
        self._make_closed_item(s, "older")
        self._make_closed_item(s, "newer")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(last=1))
        self.assertEqual(resp.reflection_count, 1)

    def test_last_label_in_response(self):
        s = FakeStore()
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(last=3))
        self.assertEqual(resp.subject, "last:3")

    def test_last_more_than_available_returns_all(self):
        s = FakeStore()
        self._make_closed_item(s, "only item")
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(last=5))
        self.assertEqual(resp.reflection_count, 1)


class TestRetroScopePrecedence(unittest.TestCase):
    def test_subject_wins_over_every_other_field(self):
        scope = RetroScope.from_input(
            RetroInput(subject="i1", since="2020-01-01", project="p", pending=True, last=3)
        )
        self.assertIsInstance(scope, SubjectScope)

    def test_since_wins_over_project_pending_and_last(self):
        scope = RetroScope.from_input(
            RetroInput(since="2020-01-01", project="p", pending=True, last=3)
        )
        self.assertIsInstance(scope, SinceScope)

    def test_project_wins_over_pending_and_last(self):
        scope = RetroScope.from_input(RetroInput(project="p", pending=True, last=3))
        self.assertIsInstance(scope, ProjectScope)

    def test_pending_wins_over_last(self):
        scope = RetroScope.from_input(RetroInput(pending=True, last=3))
        self.assertIsInstance(scope, PendingScope)

    def test_last_is_the_fallback(self):
        scope = RetroScope.from_input(RetroInput(last=3))
        self.assertIsInstance(scope, LastNScope)


class TestWorklog(unittest.TestCase):
    def _now(self):
        n = datetime.datetime.now().astimezone()
        return n.date(), n.tzinfo

    def test_lists_stories_closed_in_period(self):
        s = FakeStore()
        sid = s.create_item("shipped item", "a description")
        s.complete_node(sid, "merged")
        today, tz = self._now()
        resp = WorklogUseCase(s).execute(WorklogInput(period_args=[], today=today, tz=tz))
        self.assertIn(sid, [e.id for e in resp.entries])

    def test_empty_when_nothing_closed(self):
        s = FakeStore()
        s.create_item("still open", "a description")
        today, tz = self._now()
        resp = WorklogUseCase(s).execute(WorklogInput(period_args=[], today=today, tz=tz))
        self.assertEqual(resp.entries, [])


if __name__ == "__main__":
    unittest.main()


def _closed_step(store, item, stage, seconds, log=None):
    sid = store.create_step(stage=stage, role="agent", item=item)
    store.accrue_active_seconds([sid], seconds)
    store.complete_node(sid, "done")
    if log:
        store.set_log(sid, log)
    return sid


class TestRetroSlowSteps(unittest.TestCase):
    def _history(self, store, item, count=20):
        for n in range(count):
            _closed_step(store, item, "review-code", 60 * (n + 1))

    def test_item_with_a_slow_step_lists_its_details(self):
        s = FakeStore()
        other = s.create_item("history", "d")
        self._history(s, other)
        item = s.create_item("slow one", "d")
        slow = _closed_step(s, item, "review-code", 2160, log="/logs/w.log")
        row = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item)).item_signals[0]
        self.assertEqual([x.step.id for x in row.slow_steps], [slow])
        found = row.slow_steps[0]
        self.assertEqual((found.step.stage, found.active_seconds, found.threshold_seconds),
                         ("review-code", 2160, 2160))
        self.assertEqual(found.step.log_path, "/logs/w.log")

    def test_item_without_a_slow_step_lists_none(self):
        s = FakeStore()
        other = s.create_item("history", "d")
        self._history(s, other)
        item = s.create_item("quick", "d")
        _closed_step(s, item, "review-code", 120)
        row = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item)).item_signals[0]
        self.assertEqual(row.slow_steps, [])

    def test_baseline_comes_from_other_items_steps(self):
        s = FakeStore()
        self._history(s, s.create_item("history", "d"))
        item = s.create_item("only one", "d")
        _closed_step(s, item, "review-code", 5000)
        resp = RetroUseCase(s, _flow(s)).execute(RetroInput(subject=item))
        self.assertEqual(len(resp.item_signals[0].slow_steps), 1)

    def _printed(self, store, item):
        import contextlib
        import io

        from lightcycle.commands.feedback import _print_retro

        resp = RetroUseCase(store, _flow(store)).execute(RetroInput(subject=item))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_retro(resp)
        return out.getvalue()

    def test_print_shows_a_slow_line_with_every_detail(self):
        s = FakeStore()
        self._history(s, s.create_item("history", "d"))
        item = s.create_item("slow one", "d")
        slow = _closed_step(s, item, "review-code", 2160, log="/logs/w.log")
        line = next(x for x in self._printed(s, item).splitlines() if "slow " in x)
        for part in (slow, "review-code", "active=36m", "threshold=36m", "[unknown]",
                     "log:/logs/w.log"):
            self.assertIn(part, line)

    def test_print_shows_no_slow_line_when_none_flagged(self):
        s = FakeStore()
        self._history(s, s.create_item("history", "d"))
        item = s.create_item("quick", "d")
        _closed_step(s, item, "review-code", 120)
        self.assertNotIn("slow ", self._printed(s, item))
