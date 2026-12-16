import unittest

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.engine_steps import HELD_COMMENT_ORIGIN_LABEL
from lightcycle.application.services.flow import FlowService
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.application.work.activate_item import ActivateItemInput, ActivateItemUseCase
from lightcycle.application.work.link_artifact import LinkArtifactInput, LinkArtifactUseCase
from lightcycle.application.work.reset_item import PR_COMMENT, ResetItemInput, ResetItemUseCase
from lightcycle.ports.git import GitReadError
from lightcycle.ports.workers import RegistryUnreadable
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.fake_git import FakeGit
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.null_collaborators import NoFlow, NoopWorktrees
from tests.support.store_seed import held_comment

REPO = "/elsewhere/app"
SPEC_BRANCH = "feat/app-spec"
CODE_BRANCH = "feat/app-code"
SPEC_PR = "https://github.com/acme/app/pull/1"
CODE_PR = "https://github.com/acme/app/pull/2"


class _Cfg:
    def worktree_retries(self):
        return 0

    def worktree_retry_sleep(self):
        return 0

    def branch_prefix(self):
        return "feat"

    def projects_root(self):
        return "/projects"

    def engine_root(self):
        return "lightcycle"

    def max_title_length(self):
        return 200

    def is_worker(self):
        return False


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class _Stubborn(FakeWorkers):
    def kill(self, pid):
        self.killed.append(pid)


class _Unreadable(FakeWorkers):
    def workers_state(self):
        raise RegistryUnreadable("registry is corrupt")


class _BrokenRemoveGit(FakeGit):
    def remove_worktree(self, root, path):
        self.calls.append(("remove_worktree", root, path))
        raise GitReadError("cannot remove")


class _World(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.clock = _Clock()
        self.workers = FakeWorkers(alive_pids={101, 202})
        self.github = FakeGitHub()
        self.git = FakeGit(branches={(REPO, SPEC_BRANCH), (REPO, CODE_BRANCH)})
        self.flow = NoFlow()

    def worktrees(self):
        return WorktreeService(self.store, self.git, FakeFs(), _Cfg(), self.flow)

    def use_case(self):
        return ResetItemUseCase(
            self.store, self.workers, self.worktrees(), self.github,
            CompleteStepUseCase(self.store, NoFlow(), NoopWorktrees(), None),
            self.clock, self.clock.sleep, 5,
        )

    def reset(self, item):
        return self.use_case().execute(ResetItemInput(item=item))

    def attach(self, item, atype, value, producer=None, replace=False):
        LinkArtifactUseCase(self.store, NoFlow()).execute(LinkArtifactInput(
            item=item, atype=atype, value=value, producer=producer, replace=replace))

    def hold_worker(self, item, step, spawnid, pid):
        self.store.claim_ready("agent", spawnid, item=item)
        self.workers.seed(self.workers._workers + [
            {"spawnid": spawnid, "pid": pid, "step": step, "role": "agent"}])

    def full_item(self, spawnid="sp1", pid=101):
        item = self.store.create_item("story", "a description")
        self.store.add_artifact(item, "repo", REPO)
        done = self.store.create_step(stage="spec-writer", role="agent", item=item)
        self.store.save_step_inputs(done, "now", "{}")
        self.store.complete_node(done, "done")
        pass_id = self.store.open_pass(item)
        spec = self.store.open_run(item, pass_id, "spec")
        self.store.set_branch(spec, SPEC_BRANCH)
        self.store.set_pr(spec, SPEC_PR)
        self.store.close_run(spec, "merged")
        code = self.store.open_run(item, pass_id, "code")
        self.store.set_branch(code, CODE_BRANCH)
        self.store.set_pr(code, CODE_PR)
        running = self.store.create_step(stage="write-code", role="agent", item=item)
        self.hold_worker(item, running, spawnid, pid)
        self.attach(item, "jira", "APP-1")
        self.attach(item, "spec", "app/spec.md", producer=done)
        return item, done, running


class TestResetRefusals(_World):
    def test_refuses_and_changes_nothing(self):
        item, done, running = self.full_item()
        closed, _, _ = self.full_item("sp2", 202)
        self.store.complete_node(closed, "closed", disposition="completed")
        fresh = self.store.create_item("never", "d")
        cases = [
            ("NOPE-1", "unknown node 'NOPE-1'"),
            (running, "'%s' is a step; lc reset takes an item" % running),
            (closed, "%s is closed; run lc reopen %s first" % (closed, closed)),
            (fresh, "%s has never been activated; nothing to reset" % fresh),
        ]
        for target, message in cases:
            with self.subTest(target=target):
                with self.assertRaises(UseCaseError) as ctx:
                    self.reset(target)
                self.assertEqual(str(ctx.exception), message)
        with self.subTest("unreadable registry"):
            self.workers = _Unreadable()
            with self.assertRaises(UseCaseError) as ctx:
                self.reset(item)
            self.assertIn("could not tell whether a worker is running", str(ctx.exception))
        self.assertEqual([s.id for s in self.store.children(item)], [done, running])
        self.assertEqual(len(self.store.runs_of(item)), 2)


class TestResetDeletes(_World):
    def test_deletes_every_record_of_the_attempt(self):
        item, done, running = self.full_item()
        pass_id = self.store.current_pass(item).id
        self.store.label_add(pass_id, "retroed")
        self.store.label_add(item, "release-pending")
        self.store.label_add(item, "retroed")
        self.store.label_add(item, "keep-me")
        self.store.update_state(item, "queued")
        for atype in ("teardown-refused", "expired-holds", "quiet-comment"):
            self.store.add_artifact(item, atype, "x", internal=True)
        self.assertTrue(self.store.step_inputs(done))
        self.assertTrue(self.store.history(item))
        self.assertEqual(len(self.store.passes_of(item)), 1)
        self.assertEqual(len(self.store.runs_of(item)), 2)
        self.assertEqual(self.store.labels_of(pass_id), ["retroed"])
        self.assertIn("release-pending", self.store.labels_of(item))
        self.assertIn(
            "teardown-refused", [a.type for a in self.store.item_artifacts(item)])

        response = self.reset(item)

        self.assertEqual(response.steps, (done, running))
        self.assertEqual(self.store.children(item), [])
        self.assertEqual(self.store.passes_of(item), [])
        self.assertEqual(self.store.runs_of(item), [])
        self.assertIsNone(self.store.step_inputs(done))
        self.assertEqual(self.store.history(item), [])
        self.assertEqual(self.store.labels_of(pass_id), [])
        self.assertEqual(self.store.labels_of(item), ["keep-me"])
        self.assertEqual(
            [a.type for a in self.store.item_artifacts(item)], ["jira"])
        self.assertEqual(response.state, "backlogged")

    def test_keeps_what_a_person_attached(self):
        item, done, running = self.full_item()
        self.attach(item, "spec-amendment", "by hand")
        self.attach(item, "digest", "from a step", producer=done)
        self.attach(item, "digest", "edited by hand", replace=True)
        self.store.add_artifact(item, "brief", "from before records")

        response = self.reset(item)

        self.assertEqual(
            sorted(a.type for a in self.store.item_artifacts(item)),
            ["brief", "digest", "jira", "spec-amendment"])
        self.assertEqual(response.kept, ("jira", "spec-amendment", "digest", "brief"))

    def test_drops_the_unmet_blockers_of_open_steps(self):
        item, _done, running = self.full_item()
        other = self.store.create_item("other", "d")
        self.store.dep_add(running, other)

        response = self.reset(item)

        self.assertEqual(response.dependencies, ((running, (other,)),))

    def test_restores_the_workflow_selector_and_can_be_activated_again(self):
        metas = {"coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}}}
        flow = FlowService(
            FakeFs(metas, workflow=graph_text_from_metas(metas, entry="build")), self.store)
        item = self.store.create_item("x", "a description", workflow="lc/standard@abc123")
        first = self.store.create_step(stage="build", role="agent", item=item)

        self.reset(item)

        self.assertEqual(self.store.item_workflow(item), "lc/standard")
        activated = ActivateItemUseCase(self.store, flow, None, None, scaffold=None).execute(
            ActivateItemInput(item=item))
        self.assertNotEqual(activated.step, first)
        self.assertEqual(self.store.get_node(activated.step).stage, "build")


class TestResetStopsWorkers(_World):
    def test_stops_only_this_items_worker(self):
        item, _done, running = self.full_item()
        self.full_item("sp2", 202)

        response = self.reset(item)

        self.assertEqual(self.workers.killed, [101])
        self.assertEqual(response.workers, ("sp1",))
        self.assertIn(("mark_halted", "sp1"), self.workers.events)
        self.assertIsNone(self.workers.step_for("sp1"))
        self.assertIsNotNone(self.workers.step_for("sp2"))

    def test_a_worker_that_outlives_the_grace_is_a_failure(self):
        self.workers = _Stubborn(alive_pids={101})
        item, _done, _running = self.full_item()

        response = self.reset(item)

        self.assertEqual(response.workers, ())
        self.assertEqual(
            [(f.action, f.target) for f in response.failures], [("stop-worker", "sp1")])
        self.assertGreaterEqual(self.clock.now, 5)
        self.assertEqual(self.store.children(item), [])


class TestResetPrsAndGit(_World):
    def test_closes_open_prs_and_leaves_merged(self):
        item, _done, _running = self.full_item()

        response = self.reset(item)

        closes = [c for c in self.github.calls if c[0] == "close_pr"]
        self.assertEqual(closes, [("close_pr", CODE_PR, PR_COMMENT)])
        self.assertEqual(response.prs_closed, (CODE_PR,))
        self.assertEqual(response.prs_not_open, ((SPEC_PR, "merged"),))

    def test_a_pr_found_closed_is_listed_with_its_state(self):
        self.github = FakeGitHub(closed_prs={CODE_PR})
        item, _done, _running = self.full_item()

        response = self.reset(item)

        self.assertEqual(response.prs_closed, ())
        self.assertIn((CODE_PR, "closed"), response.prs_not_open)

    def test_discards_worktrees_and_branches(self):
        item, _done, _running = self.full_item()
        paths = [self.worktrees().path_for_run(r) for r in self.store.runs_of(item)]
        self.git = FakeGit(
            branches={(REPO, SPEC_BRANCH), (REPO, CODE_BRANCH)}, registered=set(paths))

        response = self.reset(item)

        for path, branch in zip(paths, (SPEC_BRANCH, CODE_BRANCH)):
            self.assertIn(("remove_worktree", REPO, path), self.git.calls)
            self.assertIn(("delete_branch", REPO, branch), self.git.calls)
            self.assertIn(("delete_remote_branch", REPO, branch), self.git.calls)
        self.assertEqual(response.worktrees, tuple(paths))
        self.assertEqual(response.branches, (SPEC_BRANCH, CODE_BRANCH))
        self.assertEqual(response.remote_branches, (SPEC_BRANCH, CODE_BRANCH))
        self.assertEqual(response.failures, ())

    def test_carries_on_after_git_and_github_failures(self):
        self.github = FakeGitHub(failing_prs={CODE_PR})
        self.git = _BrokenRemoveGit(
            branches={(REPO, SPEC_BRANCH), (REPO, CODE_BRANCH)}, remote_delete_fails=True)
        item, _done, _running = self.full_item()

        response = self.reset(item)

        self.assertEqual(
            sorted({f.action for f in response.failures}),
            ["close-pr", "delete-remote-branch", "remove-worktree"])
        self.assertEqual(response.branches, (SPEC_BRANCH, CODE_BRANCH))
        self.assertEqual(response.remote_branches, ())
        self.assertIn(("delete_remote_branch", REPO, CODE_BRANCH), self.git.calls)
        self.assertEqual(self.store.children(item), [])
        self.assertEqual(self.store.runs_of(item), [])

    def test_a_target_that_is_not_a_repo_is_a_failure_naming_the_run(self):
        self.git = FakeGit(is_repo=False)
        item, _done, _running = self.full_item()
        runs = [r.id for r in self.store.runs_of(item)]

        response = self.reset(item)

        self.assertEqual([(f.action, f.target) for f in response.failures],
                         [("discard-run", r) for r in runs])
        self.assertIn(CODE_BRANCH, response.failures[1].detail)

    def test_a_workflow_that_cannot_load_is_a_failure_naming_the_run(self):
        item, _done, _running = self.full_item()
        self.store.edit_node(item, workflow="lc/gone")
        self.flow = FlowService(FakeFs(workflows={"lc/gone": None}), self.store)
        runs = [r.id for r in self.store.runs_of(item)]

        response = self.reset(item)

        self.assertEqual([(f.action, f.target) for f in response.failures],
                         [("discard-run", r) for r in runs])
        self.assertIn(CODE_BRANCH, response.failures[1].detail)
        self.assertIn("workflow 'lc/gone' not found", response.failures[1].detail)
        self.assertEqual(response.branches, ())
        self.assertEqual(self.store.children(item), [])

    def test_rejects_open_held_comments(self):
        item, _done, _running = self.full_item()
        run = self.store.current_run(item, "code")
        triage_item = self.store.create_item("triage", "d")
        triage = self.store.create_step(
            stage="triage-held-comment", role="agent", item=triage_item)
        self.store.file_hold(run.id, "mention:c1", "mallory", "body", None, None, 1.0)
        self.store.attach_hold(run.id, "mention:c1", triage_item, triage)
        self.store.label_add(triage_item, HELD_COMMENT_ORIGIN_LABEL)

        self.reset(item)

        self.assertEqual(self.store.get_node(triage).outcome, "reject")
        self.assertIsNone(held_comment(self.store, run.id, "mention:c1"))


if __name__ == "__main__":
    unittest.main()
