import os
import unittest

from lightcycle.application.flow import CompleteInput, CompleteStepUseCase
from lightcycle.application.flow.passes import PassBook
from lightcycle.application.flow.record_merged_gate_run import (
    RecordMergedGateRunInput, RecordMergedGateRunUseCase,
)
from lightcycle.application.services.flow import FlowService
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.domain.runs import RunState
from tests.support.fake_fs import FakeFs
from tests.support.fake_git import FakeGit
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.unit.test_worktree_service import _Cfg as _BaseCfg

PROJECTS = "/projects"
TARGET = os.path.join(PROJECTS, "app")
BRANCH = "feat/app-code"
PR = "https://github.com/x/y/pull/7"
METAS = {
    "coder": {"model": "sonnet", "step": "write-code"},
    "gate": {"step": "gate"},
    "cleaner": {"step": "cleanup", "script": "scripts/cleanup.py"},
}
WORKFLOW = (
    "entry: write-code\n\n"
    "phase:\n"
    "  write-code  code\n"
    "  code-gate   code\n"
    "  cleanup     code\n\n"
    "nodes:\n"
    "  write-code  coder\n"
    "  code-gate   gate\n"
    "  cleanup     cleaner\n\n"
    "edges:\n"
    "  write-code  done    code-gate\n"
    "  code-gate   merged  cleanup\n"
    "  cleanup     done\n\n"
    "hooks:\n"
    "  pr_merge  code-gate  merged\n\n"
    "disposition:\n"
    "  merged  completed\n"
)


class _Cfg(_BaseCfg):
    def spawn_id(self):
        return None


class _Scaffold:
    def is_dir(self, path):
        return True

    def make_dir(self, path):
        return None


class _World:
    def __init__(self, dirty=False, run_state=None):
        self.store = FakeStore()
        self.flow = FlowService(FakeFs(METAS, workflow={"wf": WORKFLOW}), self.store)
        self.git = FakeGit(repos={TARGET}, base="origin/main", branches={(TARGET, BRANCH)})
        self.github = FakeGitHub(merged_prs={PR})
        self.item = self.store.create_item("story", "a description", workflow="wf")
        self.store.add_project("acme/app", local_path=TARGET)
        self.store.add_artifact(self.item, "repo", "app")
        self.pass_id = self.store.open_pass(self.item)
        self.run_id = self.store.open_run(self.item, self.pass_id, "code")
        self.store.set_branch(self.run_id, BRANCH)
        self.store.set_pr(self.run_id, PR)
        if run_state:
            self.store.close_run(self.run_id, run_state)
        self.worktrees = WorktreeService(
            self.store, self.git, FakeFs(), _Cfg(PROJECTS), flow=self.flow, scaffold=_Scaffold())
        self.path = self.worktrees.path_for_run(self.store.get_run(self.run_id))
        self.git._registered.add(self.path)
        if dirty:
            self.git._uncommitted[self.path] = ["a.py"]
            self.git.dirty.add(self.path)
        self.gate = self.store.create_step(stage="code-gate", role="human", item=self.item)
        self.book = PassBook(self.store, self.flow)

    def complete(self, step, outcome):
        return CompleteStepUseCase(self.store, self.flow, self.worktrees, _Cfg(PROJECTS)).execute(
            CompleteInput(step=step, outcome=outcome))

    def merge_with_lc_done(self):
        RecordMergedGateRunUseCase(self.store, self.github, self.flow).execute(
            RecordMergedGateRunInput(step=self.gate, outcome="merged"))
        return self.complete(self.gate, "merged")

    def merge_with_pool(self):
        self.store.close_run(self.run_id, RunState.MERGED)
        self.worktrees.release_run(self.store.get_run(self.run_id))
        return self.complete(self.gate, "merged")

    def cleanup_step(self, resp):
        return self.store.get_node(resp.next_step)

    def enrol(self, stage):
        step = self.store.create_step(stage=stage, role="agent", item=self.item)
        return self.book.enrol(self.item, step, stage, "wf")

    def runs(self):
        return [(r.id, r.state) for r in self.store.runs_of(self.item)]

    def merged_only(self):
        return [(self.run_id, RunState.MERGED)]

    def add_calls(self):
        return [c for c in self.git.calls if c[0] == "add_worktree"]


class TestCleanupUsesTheMergedRun(unittest.TestCase):
    def test_a_merge_marked_by_lc_done_leaves_one_merged_run(self):
        w = _World()

        cleanup = w.cleanup_step(w.merge_with_lc_done())

        self.assertEqual(w.worktrees.ensure(cleanup), w.path)
        self.assertEqual(w.worktrees.item_branch(cleanup), BRANCH)
        self.assertEqual(w.add_calls(), [])
        closed = w.complete(cleanup.id, "done")
        self.assertIsNone(closed.teardown_refusal)
        self.assertEqual(w.store.get_node(w.item).state, "done")
        self.assertEqual(w.runs(), w.merged_only())

    def test_a_merge_detected_by_the_pool_leaves_one_merged_run(self):
        w = _World()

        cleanup = w.cleanup_step(w.merge_with_pool())

        self.assertFalse(w.git.worktree_registered(TARGET, w.path))
        self.assertEqual(w.worktrees.ensure(cleanup), w.path)
        self.assertEqual([c[3] for c in w.add_calls()], [BRANCH])
        closed = w.complete(cleanup.id, "done")
        self.assertIsNone(closed.teardown_refusal)
        self.assertIn("remove_worktree", [c[0] for c in w.git.calls])
        self.assertEqual(w.store.get_node(w.item).state, "done")
        self.assertEqual(w.runs(), w.merged_only())

    def test_cleanup_is_handed_the_dirty_merged_worktree_and_the_item_stays_open(self):
        w = _World(dirty=True)

        cleanup = w.cleanup_step(w.merge_with_lc_done())

        self.assertEqual(w.worktrees.ensure(cleanup), w.path)
        closed = w.complete(cleanup.id, "done")
        self.assertIn("a.py", closed.teardown_refusal)
        self.assertNotEqual(w.store.get_node(w.item).state, "done")
        self.assertEqual(w.runs(), w.merged_only())


class TestOnlyAClosingScriptStageReusesTheRun(unittest.TestCase):
    def test_only_a_closing_script_stage_reuses_a_merged_run(self):
        w = _World(run_state=RunState.MERGED)

        w.enrol("write-code")
        self.assertEqual([s for _, s in w.runs()], [RunState.MERGED, RunState.OPEN])
        self.assertEqual(w.store.runs_of(w.item)[1].round, 2)

        w2 = _World(run_state=RunState.MERGED)
        w2.enrol("code-gate")
        self.assertEqual(len(w2.runs()), 2)

    def test_a_closing_script_stage_reuses_a_merged_run_in_enrol(self):
        w = _World(run_state=RunState.MERGED)

        w.enrol("cleanup")

        self.assertEqual(w.runs(), w.merged_only())

    def test_a_closing_script_stage_after_an_abandoned_run_opens_the_next_round(self):
        w = _World(run_state=RunState.ABANDONED)

        w.enrol("cleanup")

        self.assertEqual([s for _, s in w.runs()], [RunState.ABANDONED, RunState.OPEN])
