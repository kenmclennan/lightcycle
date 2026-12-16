import json
import unittest
from lightcycle.application.flow.complete_step import CompleteStepUseCase
from tests.support.null_collaborators import NoFlow, NoopWorktrees

from lightcycle.application.errors import UseCaseError
from lightcycle.application.work import (
    CloseItemInput,
    CloseItemUseCase,
    EditNodeInput,
    EditNodeUseCase,
    LinkArtifactInput,
    LinkArtifactUseCase,
    RemoveNodeInput,
    RemoveNodeUseCase,
)
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.domain.pool.worker import Worker
from lightcycle.domain.work import State
from lightcycle.ports.store import NodeNotFoundError
from lightcycle.ports.workers import RegistryUnreadable
from tests.support.fake_fs import FakeFs
from tests.support.fake_git import FakeGit
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step

METAS = {"coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}}}


def _complete(store):
    return CompleteStepUseCase(store, NoFlow(), NoopWorktrees(), None)


def _add_reflection(store, node_id, feedback):
    store.add_artifact(
        node_id, "reflection", json.dumps({"step": node_id, "feedback": feedback, "spec_hash": "h"})
    )


class FakeConfig:
    def __init__(self, projects="/projects", title_cap=200):
        self._projects = projects
        self._title_cap = title_cap

    def projects_root(self):
        return self._projects

    def engine_root(self):
        return self._projects

    def branch_prefix(self):
        return "feat"

    def max_title_length(self):
        return self._title_cap


class _RaisingFlow:
    def workspace_for_node(self, node):
        raise ValueError("workflow 'lightcycle/spec-driven' is not a pin '<origin>/<name>@<sha>'")

    def phase_for(self, node):
        raise ValueError("workflow 'lightcycle/spec-driven' is not a pin '<origin>/<name>@<sha>'")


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

    def __init__(self):
        self.removed = []

    def remove(self, item):
        self.removed.append(item)


class _StagePhaseFlow:
    _PHASES = {"spec-handle-feedback": "spec", "code-open-pr": "code"}

    def phase_for(self, node):
        return self._PHASES.get(getattr(node, "stage", None))


class FakeWorktreesForRemove:
    def __init__(self, target="/projects/app", has_repo=True, has_worktree_history=True):
        self._target = target
        self._has_repo = has_repo
        self._has_worktree_history = has_worktree_history
        self.removed = []

    def has_repo(self, item):
        return self._has_repo

    def has_worktree_history(self, item):
        return self._has_worktree_history

    def worktree_path(self, item):
        return "/projects/app/.worktrees/%s" % item

    def worktrees_of(self, item):
        if not self._has_repo:
            return []
        return [(self._target, self.worktree_path(item))]

    def unmerged_refusals(self, item, merged_prs=frozenset()):
        return []

    def remove(self, item):
        self.removed.append(item)


class FakeWorkersForRemove:
    def __init__(self, workers=None, alive_pids=()):
        self._workers = workers or []
        self._alive = set(alive_pids)

    def workers_state(self):
        return [Worker.from_state(d) for d in self._workers]

    def pid_alive(self, pid, started=None):
        return pid in self._alive

    def forget_step(self, step):
        for w in self._workers:
            if w.get("step") == step:
                w["step"] = None


class UnreadableWorkersForRemove:
    def workers_state(self):
        raise RegistryUnreadable("boom")


class RaisingGitForRemove:
    def worktree_registered(self, root, path):
        raise AssertionError("worktree_registered should not be called")

    def has_uncommitted(self, path):
        raise AssertionError("has_uncommitted should not be called")


class TestEditNode(unittest.TestCase):
    def test_edits_an_items_title_and_description(self):
        s = FakeStore()
        tid = s.create_item("old title", "old")
        EditNodeUseCase(s, FakeConfig()).execute(
            EditNodeInput(step=tid, title="new title", description="new")
        )
        t = s.get_item(tid)
        self.assertEqual(t.title, "new title")
        self.assertEqual(t.description, "new")

    def test_a_title_on_a_step_is_refused_before_any_write(self):
        s = FakeStore()
        tid = create_owned_step(s, "old title", role="human")
        with self.assertRaises(UseCaseError):
            EditNodeUseCase(s, FakeConfig()).execute(EditNodeInput(step=tid, title="new title"))
        self.assertEqual(s.get_node(tid).role, "human")

    def test_unspecified_fields_unchanged(self):
        s = FakeStore()
        tid = s.create_item("keep title", "keep desc")
        EditNodeUseCase(s, FakeConfig()).execute(EditNodeInput(step=tid, project="p1"))
        t = s.get_item(tid)
        self.assertEqual(t.title, "keep title")
        self.assertEqual(t.description, "keep desc")

    def test_a_description_on_a_step_is_refused_before_any_write(self):
        s = FakeStore()
        tid = create_owned_step(s, "a step", role="human")
        with self.assertRaises(UseCaseError):
            EditNodeUseCase(s, FakeConfig()).execute(EditNodeInput(step=tid, description="nope"))
        self.assertFalse(hasattr(s.get_step(tid), "description"))

    def test_writes_label_and_notes_itself(self):
        s = FakeStore()
        tid = create_owned_step(s, "a step", role="human")
        EditNodeUseCase(s, FakeConfig()).execute(
            EditNodeInput(step=tid, label="some-label", notes="some notes")
        )
        self.assertIn("some-label", s.labels_of(tid))
        self.assertEqual(s.get_node(tid).notes, "some notes")

    def test_a_failing_third_write_leaves_the_earlier_writes_unapplied(self):
        s = FakeStore()
        tid = create_owned_step(s, "a step", role="human")

        def raising_set_notes(tid, text):
            raise RuntimeError("boom")

        s.set_notes = raising_set_notes
        with self.assertRaises(RuntimeError):
            EditNodeUseCase(s, FakeConfig()).execute(EditNodeInput(step=tid, label="l", notes="n"))
        self.assertNotIn("l", s.labels_of(tid))
        self.assertFalse(hasattr(s.get_node(tid), "description"))

    def test_title_cap_refusal_leaves_the_label_unwritten(self):
        s = FakeStore()
        tid = create_owned_step(s, "original", role="human")
        with self.assertRaises(UseCaseError):
            EditNodeUseCase(s, FakeConfig(title_cap=5)).execute(
                EditNodeInput(step=tid, title="way too long", label="some-label")
            )
        self.assertNotIn("some-label", s.labels_of(tid))


class TestLinkArtifact(unittest.TestCase):
    def test_a_context_artifact_on_a_step_id_is_refused_naming_its_item(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        step = s.create_step(stage="spec-writer", role="agent", item=item)

        with self.assertRaises(UseCaseError) as caught:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=step, atype="spec", value="lightcycle/x.md")
            )

        message = str(caught.exception)
        self.assertIn(step, message)
        self.assertIn("'spec'", message)
        self.assertIn("pass '%s'" % item, message)
        self.assertEqual(s.item_artifacts(step), [])
        self.assertEqual(s.item_artifacts(item), [])

    def test_a_repo_on_a_step_is_refused_naming_its_item(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        step = s.create_step(stage="spec-writer", role="agent", item=item)

        with self.assertRaises(UseCaseError) as caught:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=step, atype="repo", value="widget")
            )

        self.assertEqual(
            str(caught.exception),
            "'%s' is a step - repo belongs to its item '%s'" % (step, item),
        )
        self.assertIsNone(s.get_item(item).repo)

    def test_a_text_artifact_on_a_step_id_still_attaches(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        step = s.create_step(stage="spec-writer", role="agent", item=item)

        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=step, atype="deferred-findings", value="- x")
        )

        arts = [a for a in s.item_artifacts(step) if a.type == "deferred-findings"]
        self.assertEqual(len(arts), 1)

    def test_a_text_artifact_on_an_unknown_id_is_refused_naming_it(self):
        for unknown in ("TST-9", "TST-9.1"):
            with self.subTest(unknown=unknown):
                s = FakeStore()

                with self.assertRaises(UseCaseError) as caught:
                    LinkArtifactUseCase(s, flow=None).execute(
                        LinkArtifactInput(item=unknown, atype="brief", value="x")
                    )

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)

    def test_a_context_artifact_on_an_unknown_id_is_refused_naming_it_a_node(self):
        for unknown in ("TST-9", "TST-9.1"):
            with self.subTest(unknown=unknown):
                s = FakeStore()

                with self.assertRaises(UseCaseError) as caught:
                    LinkArtifactUseCase(s, flow=None).execute(
                        LinkArtifactInput(item=unknown, atype="spec", value="lightcycle/x.md")
                    )

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)

    def test_a_replace_on_an_unknown_id_is_refused(self):
        s = FakeStore()

        with self.assertRaises(UseCaseError) as caught:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item="TST-9", atype="brief", value="x", replace=True)
            )

        self.assertEqual(str(caught.exception), "unknown node 'TST-9'")

    def test_a_repo_on_an_unknown_id_is_refused(self):
        s = FakeStore()

        with self.assertRaises(UseCaseError) as caught:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item="TST-9", atype="repo", value="widget")
            )

        self.assertEqual(str(caught.exception), "unknown node 'TST-9'")

    def test_an_unknown_id_is_refused_while_a_known_item_still_attaches(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        use_case = LinkArtifactUseCase(s, flow=None)

        use_case.execute(LinkArtifactInput(item=item, atype="brief", value="x"))
        with self.assertRaises(UseCaseError):
            use_case.execute(LinkArtifactInput(item="TST-9", atype="brief", value="y"))

        self.assertEqual([(a.type, a.value) for a in s.item_artifacts(item)], [("brief", "x")])

    def test_appends_artifact(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="http://x/1", label="PR 1")
        )
        arts = s.item_artifacts(sid)
        self.assertEqual(arts[0].type, "design")
        self.assertEqual(arts[0].value, "http://x/1")
        self.assertEqual(arts[0].label, "PR 1")

    def test_empty_value_raises_and_writes_no_orphan(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="design", value="")
            )
        self.assertEqual(s.item_artifacts(sid), [])

    def test_replace_empty_value_raises_and_leaves_original(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="specs/old.md")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="spec", value="", replace=True)
            )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/old.md")

    def test_repo_empty_value_raises_and_leaves_repo_unset(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="repo", value="")
            )
        self.assertIsNone(s.get_item(sid).repo)

    def test_repo_empty_value_raises_and_leaves_existing_repo_unchanged(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="widget")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="repo", value="")
            )
        self.assertEqual(s.get_item(sid).repo, "widget")

    def test_repo_derives_project_when_registered_and_project_unset(self):
        s = FakeStore()
        s.add_project("kenmclennan/lightcycle", shortcode="LC")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="kenmclennan/lightcycle")
        )
        self.assertEqual(s.get_item(sid).project, "lightcycle")

    def test_repo_unregistered_leaves_project_unset(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="ghost/repo")
        )
        self.assertIsNone(s.get_item(sid).project)

    def test_repo_leaves_an_already_set_project_untouched(self):
        s = FakeStore()
        s.add_project("kenmclennan/lightcycle", shortcode="LC")
        sid = s.create_item("st", "a description", project="acme/app")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="kenmclennan/lightcycle", replace=True)
        )
        self.assertEqual(s.get_item(sid).project, "acme/app")

    def _two_phase_item(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        pid = s.open_pass(sid)
        spec_run = s.open_run(sid, pid, "spec")
        code_run = s.open_run(sid, pid, "code")
        feedback = s.create_step(stage="spec-handle-feedback", item=sid)
        open_pr = s.create_step(stage="code-open-pr", item=sid)
        return s, sid, spec_run, code_run, feedback, open_pr

    def test_attach_pr_with_an_acting_step_lands_on_that_steps_phase_run(self):
        s, sid, spec_run, code_run, feedback, open_pr = self._two_phase_item()
        LinkArtifactUseCase(s, _StagePhaseFlow()).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/9", step=open_pr)
        )
        self.assertEqual(s.get_run(code_run).pr, "http://x/pull/9")
        self.assertIsNone(s.get_run(spec_run).pr)

    def test_attach_pr_with_an_acting_step_and_no_open_run_for_its_phase_refuses(self):
        s, sid, spec_run, code_run, feedback, open_pr = self._two_phase_item()
        s.close_run(code_run, "merged")
        with self.assertRaisesRegex(UseCaseError, "%s.*'code'" % sid):
            LinkArtifactUseCase(s, _StagePhaseFlow()).execute(
                LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/9", step=open_pr)
            )
        self.assertIsNone(s.get_run(spec_run).pr)

    def test_attach_pr_with_no_acting_step_keeps_the_first_open_step_rule(self):
        s, sid, spec_run, code_run, feedback, open_pr = self._two_phase_item()
        LinkArtifactUseCase(s, _StagePhaseFlow()).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/9")
        )
        self.assertEqual(s.get_run(spec_run).pr, "http://x/pull/9")
        self.assertIsNone(s.get_run(code_run).pr)

    def test_attach_pr_with_no_acting_step_falls_back_to_the_last_open_run(self):
        s, sid, spec_run, code_run, feedback, open_pr = self._two_phase_item()
        s.update_state(feedback, State.DONE)
        s.update_state(open_pr, State.DONE)
        LinkArtifactUseCase(s, _StagePhaseFlow()).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/9")
        )
        self.assertEqual(s.get_run(code_run).pr, "http://x/pull/9")

    def test_run_field_empty_pr_raises_and_leaves_run_unchanged(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="pr", value="")
            )
        self.assertIsNone(s.get_run(rid).pr)

    def test_setting_a_different_pr_nulls_the_content_pin(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        s.record_pr_pin(rid, "http://x/pull/1", "sha1")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/2")
        )
        run = s.get_run(rid)
        self.assertEqual(run.pr, "http://x/pull/2")
        self.assertIsNone(run.content_pin)

    def test_setting_the_same_pr_again_leaves_the_content_pin_untouched(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        s.record_pr_pin(rid, "http://x/pull/1", "sha1")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/1")
        )
        run = s.get_run(rid)
        self.assertEqual(run.pr, "http://x/pull/1")
        self.assertEqual(run.content_pin, "sha1")

    def test_setting_a_pr_on_a_run_with_no_prior_pin_behaves_as_before(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="pr", value="http://x/pull/1")
        )
        run = s.get_run(rid)
        self.assertEqual(run.pr, "http://x/pull/1")
        self.assertIsNone(run.content_pin)

    def test_run_field_empty_branch_raises_and_leaves_run_unchanged(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="branch", value="grid/x")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="branch", value="")
            )
        self.assertEqual(s.get_run(rid).branch, "grid/x")

    def test_run_field_empty_comments_handled_raises_and_leaves_run_unchanged(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="comments-handled", value="1700000000")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="comments-handled", value="")
            )
        self.assertEqual(s.get_run(rid).comments_handled_through, "1700000000")

    def test_empty_spec_value_raises_before_project_mismatch_check(self):
        s = FakeStore()
        s.add_project("acme/widget", local_path="/tmp/widget")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="widget")
        )
        with self.assertRaises(UseCaseError) as ctx:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="spec", value="")
            )
        message = str(ctx.exception)
        self.assertNotIn("not a registered project", message)

    def test_replace_replaces_same_type_artifact(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="specs/old.md")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="specs/new.md", replace=True)
        )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/new.md")

    def test_declared_kind_is_persisted(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="http://x/1", kind="something-explicit")
        )
        self.assertEqual(s.item_artifacts(sid)[0].kind, "something-explicit")

    def test_undeclared_kind_resolves_from_type_default(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="http://x/1")
        )
        self.assertEqual(s.item_artifacts(sid)[0].kind, "text")

    def test_internal_defaults_false(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="http://x/1")
        )
        self.assertFalse(s.item_artifacts(sid)[0].internal)

    def test_internal_true_is_persisted(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="http://x/1", internal=True)
        )
        self.assertTrue(s.item_artifacts(sid)[0].internal)

    def test_spec_with_worktrees_segment_raises(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(
                    item=sid, atype="spec",
                    value="/home/u/specs/.worktrees/LC-1-spec/widget/LC-1.md",
                )
            )
        self.assertEqual(s.item_artifacts(sid), [])

    def test_spec_under_unregistered_directory_raises_naming_it(self):
        s = FakeStore()
        s.add_project("acme/widget", local_path="/tmp/widget")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="widget")
        )
        with self.assertRaises(UseCaseError) as ctx:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="spec", value="nowhere/LC-1.md")
            )
        self.assertIn("nowhere", str(ctx.exception))

    def test_spec_under_a_different_registered_project_raises_naming_both(self):
        s = FakeStore()
        s.add_project("acme/widget", local_path="/tmp/widget")
        s.add_project("acme/gadget", local_path="/tmp/gadget")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="widget")
        )
        with self.assertRaises(UseCaseError) as ctx:
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="spec", value="gadget/LC-1.md")
            )
        message = str(ctx.exception)
        self.assertIn("gadget", message)
        self.assertIn("acme/widget", message)

    def test_spec_bare_directory_against_owner_name_repo_succeeds(self):
        s = FakeStore()
        s.add_project("acme/lightcycle", local_path="/tmp/lc")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="lightcycle")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="lightcycle/LC-1.md")
        )
        self.assertEqual(next(a.value for a in s.item_artifacts(sid) if a.type == "spec"), "lightcycle/LC-1.md")

    def test_spec_owner_name_directory_against_bare_repo_succeeds(self):
        s = FakeStore()
        s.add_project("acme/lightcycle", local_path="/tmp/lc")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="acme/lightcycle")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="lightcycle/LC-1.md")
        )
        self.assertEqual(next(a.value for a in s.item_artifacts(sid) if a.type == "spec"), "lightcycle/LC-1.md")

    def test_spec_on_item_with_no_repo_artifact_succeeds_regardless_of_directory(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="anywhere/LC-1.md")
        )
        self.assertEqual(s.item_artifacts(sid)[0].value, "anywhere/LC-1.md")

    def test_spec_on_item_with_unresolvable_repo_artifact_succeeds_regardless_of_directory(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="unregistered")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="anywhere/LC-1.md")
        )
        self.assertEqual(next(a.value for a in s.item_artifacts(sid) if a.type == "spec"), "anywhere/LC-1.md")

    def test_replace_with_worktrees_segment_raises_and_leaves_original(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="specs/old.md")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(
                    item=sid, atype="spec",
                    value="/home/u/specs/.worktrees/LC-1-spec/widget/LC-1.md",
                    replace=True,
                )
            )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/old.md")

    def test_run_field_on_a_step_id_raises_and_writes_no_orphan(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        tid = s.create_step(item=sid)
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=tid, atype="pr", value="http://x/1")
            )
        self.assertEqual(s.item_artifacts(sid), [])
        self.assertEqual(s.item_artifacts(tid), [])

    def test_run_field_on_an_item_with_no_open_run_raises_and_writes_no_orphan(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="branch", value="grid/x")
            )
        self.assertEqual(s.item_artifacts(sid), [])

    def test_run_field_on_an_item_with_an_open_run_routes_to_the_run(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), "spec")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="comments-handled", value="1700000000")
        )
        self.assertEqual(s.get_run(rid).comments_handled_through, "1700000000")
        self.assertEqual(s.item_artifacts(sid), [])

    def test_run_field_on_an_unknown_id_raises_node_not_found(self):
        s = FakeStore()
        with self.assertRaises(NodeNotFoundError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item="LC-999", atype="pr", value="http://x/1")
            )

    def test_plain_second_attach_of_same_type_raises_and_leaves_original(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="v1")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="design", value="v2")
            )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "v1")

    def test_plain_second_attach_of_same_spec_raises_after_validation_runs(self):
        s = FakeStore()
        s.add_project("acme/widget", local_path="/tmp/widget")
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="repo", value="widget")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="spec", value="widget/LC-1.md")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="spec", value="widget/LC-2.md")
            )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "widget/LC-1.md")

    def test_plain_second_attach_with_different_label_succeeds(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="v1", label="PR 1")
        )
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="v2", label="PR 2")
        )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 2)

    def test_plain_second_attach_with_same_label_raises_and_leaves_original(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        LinkArtifactUseCase(s, flow=None).execute(
            LinkArtifactInput(item=sid, atype="design", value="v1", label="PR 1")
        )
        with self.assertRaises(UseCaseError):
            LinkArtifactUseCase(s, flow=None).execute(
                LinkArtifactInput(item=sid, atype="design", value="v2", label="PR 1")
            )
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "v1")


class TestCloseItem(unittest.TestCase):
    def test_closes_story_open_children_and_removes_worktree(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        k = s.create_step(stage="build", role="agent", item=sid)
        wt = FakeWorktrees()
        CloseItemUseCase(s, wt).execute(CloseItemInput(item=sid, reason="merged", disposition="completed"))
        self.assertEqual(s.get_node(sid).state, "done")
        self.assertEqual(s.get_node(sid).disposition, "completed")
        self.assertEqual(s.get_node(k).state, "done")
        self.assertFalse(hasattr(s.get_node(k), "disposition"))
        self.assertEqual(wt.removed, [sid])

    def test_disposition_is_passed_explicitly_only_for_the_item_being_closed(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        k = s.create_step(stage="build", role="agent", item=sid)
        calls = []
        original_close = s.complete_node

        def spy_close(tid, reason, disposition=None, note=None):
            calls.append((tid, disposition))
            return original_close(tid, reason, disposition, note)

        s.complete_node = spy_close
        wt = FakeWorktrees()
        CloseItemUseCase(s, wt).execute(CloseItemInput(item=sid, reason="merged", disposition="completed"))
        self.assertIn((sid, "completed"), calls)
        self.assertIn((k, None), calls)

    def test_closes_linked_backlog_item_on_item_close(self):
        s = FakeStore()
        backlog = create_owned_step(s, "a backlog item", role="human")
        sid = s.create_item("st", "a description")
        s.add_artifact(sid, "resolves", backlog)
        wt = FakeWorktrees()
        CloseItemUseCase(s, wt).execute(CloseItemInput(item=sid, reason="merged", disposition="completed"))
        self.assertEqual(s.get_node(backlog).state, "done")
        self.assertEqual(
            [(a.type, a.value) for a in s.item_artifacts(backlog)], [("resolved-by", sid)]
        )

    def test_no_backlog_link_on_item_close_is_unaffected(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        wt = FakeWorktrees()
        CloseItemUseCase(s, wt).execute(CloseItemInput(item=sid, reason="merged", disposition="completed"))
        self.assertEqual(s.get_node(sid).state, "done")

    def test_closes_a_never_activated_backlogged_item_without_crashing(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        wt = WorktreeService(s, FakeGit(), FakeFs(), FakeConfig(), flow=_RaisingFlow())
        CloseItemUseCase(s, wt).execute(CloseItemInput(item=sid, reason="wontfix", disposition="abandoned"))
        self.assertEqual(s.get_node(sid).state, "done")
        self.assertEqual(s.get_node(sid).disposition, "abandoned")


class TestCloseItemBacklogResolution(unittest.TestCase):
    def test_closes_every_linked_backlog_item_on_item_close(self):
        s = FakeStore()
        b1 = create_owned_step(s, "a backlog item", role="human")
        b2 = create_owned_step(s, "another backlog item", role="human")
        item = s.create_item("my item", "a description")
        s.add_artifact(item, "resolves", b1)
        s.add_artifact(item, "resolves", b2)
        _close_item(s, item)
        self.assertEqual(s.get_node(b1).state, "done")
        self.assertEqual(s.get_node(b2).state, "done")
        self.assertEqual(
            [(a.type, a.value) for a in s.item_artifacts(b1)], [("resolved-by", item)]
        )

    def test_already_done_backlog_item_is_left_alone(self):
        s = FakeStore()
        backlog = create_owned_step(s, "a backlog item", role="human")
        item = s.create_item("my item", "a description")
        s.add_artifact(item, "resolves", backlog)
        s.complete_node(backlog, "already handled")
        _close_item(s, item)
        self.assertEqual(s.get_node(backlog).outcome, "already handled")
        self.assertEqual(s.item_artifacts(backlog), [])

    def test_no_backlog_link_is_a_no_op(self):
        s = FakeStore()
        item = s.create_item("my item", "a description")
        _close_item(s, item)
        self.assertEqual(s.get_node(item).state, "done")


def _close_item(store, item):
    CloseItemUseCase(
        store, WorktreeService(store, FakeGit(), FakeFs(), FakeConfig(), flow=NoFlow())
    ).execute(CloseItemInput(item=item, reason="done", disposition="completed"))


class TestWorktreeServiceItemBranch(unittest.TestCase):
    def test_none_then_the_runs_branch(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        svc = WorktreeService(s, None, None, None, flow=NoFlow())
        self.assertIsNone(svc.item_branch(s.get_node(sid)))
        rid = s.open_run(sid, s.open_pass(sid), None)
        s.set_branch(rid, "feat/x")
        self.assertEqual(svc.item_branch(s.get_node(sid)), "feat/x")


class TestWorktreeServiceBranchFor(unittest.TestCase):
    def test_no_branch_artifact_falls_back_to_id_slug(self):
        s = FakeStore()
        sid = s.create_item("Branch name is the entire item title slugified (100+ chars); use the item id " "or a short truncated slug", "a description")
        svc = WorktreeService(s, None, None, FakeConfig(), flow=NoFlow())
        branch = svc._branch_for(s.get_node(sid))
        self.assertTrue(branch.startswith("feat/%s-" % sid))
        self.assertLessEqual(len(branch), len("feat/%s-" % sid) + 40)

    def test_the_open_runs_branch_wins(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        rid = s.open_run(sid, s.open_pass(sid), None)
        s.set_branch(rid, "feat/custom-branch")
        svc = WorktreeService(s, None, None, FakeConfig(), flow=NoFlow())
        self.assertEqual(svc._branch_for(s.get_node(sid)), "feat/custom-branch")


class TestWorktreeServiceRemove(unittest.TestCase):
    def test_remove_requests_remote_branch_delete(self):
        s = FakeStore()
        sid = s.create_item("my item", "a description")
        s.add_project("acme/app", local_path="/projects/app")
        s.add_artifact(sid, "repo", "app")
        rid = s.open_run(sid, s.open_pass(sid), None)
        s.set_branch(rid, "feat/my-branch")
        git = FakeGit(repos={"/projects/app"})
        svc = WorktreeService(s, git, FakeFs(), FakeConfig("/projects"), flow=NoFlow())
        svc.remove(sid)
        self.assertIn(("/projects/app", "feat/my-branch"), git.remote_deletes)

    def test_remove_skips_remote_delete_when_not_git_repo(self):
        s = FakeStore()
        sid = s.create_item("my item", "a description")
        s.add_project("acme/app", local_path="/projects/app")
        s.add_artifact(sid, "repo", "app")
        s.add_artifact(sid, "branch", "feat/my-branch")
        git = FakeGit(repos=set())
        svc = WorktreeService(s, git, FakeFs(), FakeConfig("/projects"), flow=NoFlow())
        svc.remove(sid)
        self.assertEqual(git.remote_deletes, [])

    def test_remove_is_a_noop_without_a_repo_artifact(self):
        s = FakeStore()
        sid = s.create_item("my item", "a description")
        svc = WorktreeService(s, git=None, fs=FakeFs(), config=FakeConfig("/projects"), flow=NoFlow())
        svc.remove(sid)


class TestRemoveNode(unittest.TestCase):
    def test_refuses_when_a_claimed_step_is_covered_by_a_live_worker(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        s.update_state(step, "in_progress")
        workers = FakeWorkersForRemove(
            workers=[{"spawnid": "live-sp", "pid": 111, "step": step, "started": 100}],
            alive_pids={111},
        )
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(step, str(ctx.exception))
        self.assertEqual(s.get_node(item).id, item)

    def test_refuses_when_worker_registry_is_unreadable(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        workers = UnreadableWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(item, str(ctx.exception))
        self.assertEqual(wt.removed, [])
        self.assertEqual(s.get_node(item).id, item)
        self.assertEqual(s.get_node(step).id, step)

    def test_refuses_when_worktree_is_dirty(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        path = wt.worktree_path(item)
        git = FakeGit(registered={path}, dirty={path})
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(item, str(ctx.exception))
        self.assertEqual(wt.removed, [])
        self.assertEqual(s.get_node(item).id, item)

    def test_refuses_when_worktree_registered_check_is_unreadable(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit(raises={"worktree_registered"})
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(item, str(ctx.exception))
        self.assertEqual(wt.removed, [])
        self.assertEqual(s.get_node(item).id, item)

    def test_refuses_when_has_uncommitted_check_is_unreadable(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit(registered={wt.worktree_path(item)}, raises={"has_uncommitted"})
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(item, str(ctx.exception))
        self.assertEqual(wt.removed, [])
        self.assertEqual(s.get_node(item).id, item)

    def test_force_overrides_an_unreadable_worktree(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit(raises={"worktree_registered"})
        resp = RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(
            RemoveNodeInput(id=item, force=True)
        )
        self.assertTrue(resp.worktree_removed)
        self.assertEqual(wt.removed, [item])
        with self.assertRaises(KeyError):
            s.get_node(item)

    def test_refuses_a_step_claimed_by_a_live_worker_still_mid_claim(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        s.update_state(step, "in_progress")
        s.assign(step, "worker-sp")
        workers = FakeWorkersForRemove(
            workers=[{"spawnid": "worker-sp", "pid": 111, "step": None, "started": 100}],
            alive_pids={111},
        )
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertIn(step, str(ctx.exception))
        self.assertEqual(s.get_node(item).id, item)

    def test_stale_claim_does_not_block(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        s.update_state(step, "in_progress")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        with self.assertRaises(KeyError):
            s.get_node(item)
        with self.assertRaises(KeyError):
            s.get_node(step)

    def test_refuses_a_gate_an_open_feedback_step_watches(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        gate = s.create_step(stage="pr", role="human", item=item)
        feedback = s.create_step(stage="pr-feedback", role="agent", item=item)
        s.set_watched_step(feedback, gate)
        with self.assertRaises(UseCaseError) as ctx:
            RemoveNodeUseCase(
                s, FakeWorkersForRemove(), FakeWorktreesForRemove(), FakeGit(),
                _complete(s)
            ).execute(RemoveNodeInput(id=gate, force=True))
        self.assertIn(feedback, str(ctx.exception))
        self.assertIn("close or remove", str(ctx.exception))
        self.assertEqual(s.get_node(gate).id, gate)
        self.assertEqual(s.get_node(feedback).watched_step, gate)

    def test_removes_a_gate_no_open_feedback_step_watches(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        gate = s.create_step(stage="pr", role="human", item=item)
        feedback = s.create_step(stage="pr-feedback", role="agent", item=item)
        s.set_watched_step(feedback, gate)
        s.update_state(feedback, "done")
        resp = RemoveNodeUseCase(
            s, FakeWorkersForRemove(), FakeWorktreesForRemove(), FakeGit(),
            _complete(s)
        ).execute(RemoveNodeInput(id=gate))
        self.assertEqual(resp.steps_removed, 0)
        with self.assertRaises(KeyError):
            s.get_node(gate)

    def test_success_path_removes_worktree_and_step_rows(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        resp = RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertEqual(resp.steps_removed, 1)
        self.assertTrue(resp.worktree_removed)
        self.assertEqual(wt.removed, [item])
        with self.assertRaises(KeyError):
            s.get_node(item)
        with self.assertRaises(KeyError):
            s.get_node(step)

    def test_force_overrides_dirty_worktree(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        path = wt.worktree_path(item)
        git = FakeGit(registered={path}, dirty={path})
        resp = RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(
            RemoveNodeInput(id=item, force=True)
        )
        self.assertTrue(resp.worktree_removed)
        self.assertEqual(wt.removed, [item])
        with self.assertRaises(KeyError):
            s.get_node(item)

    def test_force_still_refuses_a_genuinely_live_worker(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        s.update_state(step, "in_progress")
        workers = FakeWorkersForRemove(
            workers=[{"spawnid": "live-sp", "pid": 111, "step": step, "started": 100}],
            alive_pids={111},
        )
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        with self.assertRaises(UseCaseError):
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(
                RemoveNodeInput(id=item, force=True)
            )

    def test_repo_less_item_is_never_dirty_and_removes_cleanly(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove(has_repo=False)
        git = FakeGit(registered={wt.worktree_path(item)}, dirty={wt.worktree_path(item)})
        resp = RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertTrue(resp.worktree_removed)
        self.assertEqual(wt.removed, [item])

    def test_missing_node_is_a_clear_error(self):
        s = FakeStore()
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit()
        with self.assertRaises(UseCaseError):
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id="nope"))

    def test_never_activated_item_is_not_treated_as_dirty(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove(has_worktree_history=False)
        git = RaisingGitForRemove()
        resp = RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))
        self.assertTrue(resp.worktree_removed)
        with self.assertRaises(KeyError):
            s.get_node(item)

    def test_a_failing_final_delete_leaves_the_children_and_worktree_unremoved(self):
        s = FakeStore()
        item = s.create_item("feature", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        workers = FakeWorkersForRemove()
        wt = FakeWorktreesForRemove()
        git = FakeGit()

        original_delete = s.delete

        def raising_delete(tid):
            if tid == item:
                raise RuntimeError("boom")
            return original_delete(tid)

        s.delete = raising_delete
        with self.assertRaises(RuntimeError):
            RemoveNodeUseCase(s, workers, wt, git, _complete(s)).execute(RemoveNodeInput(id=item))

        self.assertEqual(s.get_node(item).id, item)
        self.assertEqual(s.get_node(step).id, step)
        self.assertEqual(wt.removed, [])


if __name__ == "__main__":
    unittest.main()
