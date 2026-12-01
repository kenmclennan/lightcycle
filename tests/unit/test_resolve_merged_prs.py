from lightcycle.application.work.stack_layers import StackLayers
import contextlib
import io
import unittest
from tests.support.null_collaborators import NoopWorktrees, NoFlow

from tests.support.hold_notes import NoHoldNotes
from lightcycle.application.flow import ClaimInput, ClaimStepUseCase
from tests.support.fake_github_budget_status import FakeGithubBudgetStatus
from tests.unit.test_flow_usecases import FakeConfig as ClaimConfig
from tests.unit.test_flow_usecases import FakeWorkers as ClaimWorkers
from tests.unit.test_flow_usecases import FakeWorktrees as FakeClaimWorktrees
from tests.unit.test_github_budget import _budget as _claim_budget
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteResponse
from lightcycle.application.pool.pr_lookups import active_step_any
from lightcycle.application.pool.release_interrupted_runs import ReleaseInterruptedRunsUseCase
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.application.pool.check_content_pin import CheckContentPinUseCase
from lightcycle.application.pool.pr_lookups import latest_step
from lightcycle.application.pool.resolve_merged_prs import ResolveMergedPrsUseCase
from lightcycle.domain.runs import RunState
from lightcycle.application.services.flow import FlowService
from lightcycle.domain.work import State
from lightcycle.application.work.close_item import RELEASE_PENDING_LABEL
from lightcycle.ports.git import GitReadError
from tests.support.fake_fs import FakeFs, flow_from_metas
from tests.support.fake_git import FakeGit
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step
from tests.unit.test_release_interrupted_runs import _Scaffold
from tests.unit.test_worktree_service import _Cfg, _FakeFlow


def plant_pr(store, item, url, phase=None, branch=None, n=1, state="open"):
    while store.current_pass(item) is None or store.current_pass(item).n < n:
        current = store.current_pass(item)
        if current is not None:
            store.close_pass(current.id)
        store.open_pass(item)
    rid = store.open_run(item, store.current_pass(item).id, phase)
    store.set_branch(rid, branch)
    store.set_pr(rid, url)
    if state != "open":
        store.close_run(rid, state)
    return rid


class _FlowAdapter:
    def __init__(self, flow):
        self._flow = flow

    def workflow_for(self, step):
        return "wf"

    def unpinned_workflow(self, node):
        return None

    def load_flow(self, name=None, project=None):
        return self._flow

    def flow_for(self, node):
        return self._flow

    def flow_next(self, step, outcome, name=None, project=None):
        return self._flow.next(step, outcome)

    def outcomes_for(self, step, name=None, project=None):
        return sorted(self._flow.step_def(step).routes.keys())

    def meta_for_step(self, step, name=None, project=None):
        return {}

    def owner_of(self, step, name=None, project=None):
        return self._flow.step_def(step).owner

    def escalated_transition(self, transition, outcome, history, name=None, project=None):
        return self._flow.escalated_transition(transition, outcome, history, lambda key: None)

    def phase_for(self, node):
        return self._flow.step_def(getattr(node, "stage", None)).phase

    def phase_for_stage(self, stage, name=None):
        return "code"

    def ends_pass(self, stage, outcome, name=None):
        return False


_FLOW = flow_from_metas(
    {
        "reviewer": {
            "step": "ready-merge",
            "routes": {"merged": "cleanup", "changes": "build"},
            "on_pr_merge": "merged",
            "on_pr_close": "abandoned",
        }
    },
    disposition={"merged": "completed", "abandoned": "abandoned"},
)

_MERGE_ONLY_FLOW = flow_from_metas(
    {
        "reviewer": {
            "step": "ready-merge",
            "routes": {"merged": "cleanup", "changes": "build"},
            "on_pr_merge": "merged",
        }
    },
    disposition={"merged": "completed"},
)

_CLOSE_ROUTES_TO_HUMAN_GATE_FLOW = flow_from_metas(
    {
        "confirm-abandon": {
            "step": "confirm-abandon",
        },
        "reviewer": {
            "step": "ready-merge",
            "routes": {"merged": "cleanup", "changes": "build", "abandoned": "confirm-abandon"},
            "on_pr_merge": "merged",
            "on_pr_close": "abandoned",
        },
    }
)


_ROUTES_TO_STAGE_FLOW = flow_from_metas(
    {
        "reviewer": {
            "step": "ready-merge",
            "routes": {"merged": "cleanup", "abandoned": "build"},
            "on_pr_merge": "merged",
            "on_pr_close": "abandoned",
        },
        "cleanup": {"step": "cleanup"},
        "build": {"step": "build"},
    }
)


class FakeWorktrees:
    def teardown_refusals(self, item, merged_prs=frozenset()):
        return []

    def pass_release_refusals(self, item, runs, merged_prs=frozenset()):
        return []

    def phase_release_refusals(self, run):
        return []

    def release_run(self, run, delete_remote=True):
        if self.release_failures > 0:
            self.release_failures -= 1
            raise GitReadError("boom")
        self.released = getattr(self, "released", [])
        self.released.append(run.id)

    def __init__(self, release_failures=0):
        self.removed = []
        self.release_failures = release_failures

    def remove(self, item):
        self.removed.append(item)


class _TripwireFlow:
    def workflow_for(self, node):
        raise AssertionError("resolved the flow for a PR-less item")

    def flow_for(self, node):
        raise AssertionError("resolved the flow for a PR-less item")

    def load_flow(self, name=None):
        raise AssertionError("loaded the flow for a PR-less item")


class _RecordingComplete:
    def __init__(self):
        self.inputs = []

    def execute(self, inp):
        self.inputs.append(inp)


class TestExpireHoldsSkipsAMissingStep(unittest.TestCase):
    def _rig(self):
        store = FakeStore()
        item = store.create_item("deliver", "a description")
        run_id = store.open_run(item, store.open_pass(item), None)
        step = store.create_step(stage="triage", role="agent", item=item)
        store.file_hold(run_id, "k1", "a", "body", None, None, 1.0)
        store.attach_hold(run_id, "k1", item, step)
        complete = _RecordingComplete()
        gh = FakeGitHub()
        uc = ResolveMergedPrsUseCase(
            store, gh, FakeWorktrees(), NoFlow(), complete,
            CheckContentPinUseCase(store, gh, NoFlow(), trusted_authors=lambda: frozenset()),
        )
        run = store.runs_of(item)[0]
        return store, step, uc, run, complete

    def test_expire_holds_skips_a_hold_whose_step_is_gone(self):
        store, step, uc, run, complete = self._rig()

        store.delete(step)
        uc._expire_holds(run)

        self.assertEqual(complete.inputs, [])

    def test_expire_holds_skips_a_legacy_hold_naming_a_missing_step(self):
        store, step, uc, run, complete = self._rig()
        store.attach_hold(run.id, "k1", run.item, "ghost-step")

        uc._expire_holds(run)

        self.assertEqual(complete.inputs, [])

    def test_expire_holds_still_completes_a_hold_whose_step_exists(self):
        store, step, uc, run, complete = self._rig()

        uc._expire_holds(run)

        self.assertEqual([i.step for i in complete.inputs], [step])


class TestMonitorPrsSkipsPrlessItems(unittest.TestCase):
    def test_backlogged_item_with_an_inherited_selector_is_never_flow_resolved(self):
        store = FakeStore()
        store.create_item("backlog", "a description", workflow="lightcycle/spec-driven")
        _gh = FakeGitHub()
        uc = ResolveMergedPrsUseCase(
            store, _gh, FakeWorktrees(), _TripwireFlow(), None, CheckContentPinUseCase(store, _gh, _TripwireFlow(), trusted_authors=lambda: frozenset({"review-code"}))
        )
        result = uc.execute()
        self.assertEqual(result.merged, [])
        self.assertEqual(result.abandoned, [])




class TestMonitorPrsSkipsItemsWithNoOpenStep(unittest.TestCase):
    def _backlogged_with_pr(self, url):
        store = FakeStore()
        item = store.create_item("put back", "a description")
        plant_pr(store, item, url)
        return store, item

    def _use_case(self, store, github):
        return ResolveMergedPrsUseCase(
            store, github, FakeWorktrees(), _FlowAdapter(_FLOW), None,
            CheckContentPinUseCase(store, github, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"})),
        )

    def test_backlogged_item_whose_run_carries_a_merged_pr_is_not_closed(self):
        url = "https://github.com/x/y/pull/61"
        store, item = self._backlogged_with_pr(url)

        result = self._use_case(store, FakeGitHub(merged_prs={url})).execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(item).state, "done")
        self.assertEqual(store.get_node(item).state, State.BACKLOGGED)

    def test_backlogged_item_whose_run_carries_a_closed_pr_is_not_closed(self):
        url = "https://github.com/x/y/pull/62"
        store, item = self._backlogged_with_pr(url)

        result = self._use_case(store, FakeGitHub(closed_prs={url})).execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(store.get_node(item).state, State.BACKLOGGED)

    def test_live_await_merge_step_still_closes_the_item_on_merge(self):
        url = "https://github.com/x/y/pull/63"
        store, item = self._backlogged_with_pr(url)
        store.create_step(stage="ready-merge", role="human", item=item)

        result = self._use_case(store, FakeGitHub(merged_prs={url})).execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, "done")


class TestMonitorPrsMultiWorkflow(unittest.TestCase):
    def test_merge_reason_is_resolved_per_item_workflow(self):
        fs = FakeFs(
            metas={},
            workflow={
                "standard": (
                    "entry: write-code\n\n"
                    "edges:\n"
                    "  write-code   done    open-pr\n"
                    "  open-pr      done    await-merge\n"
                    "  await-merge  changes write-code\n\n"
                    "hooks:\n"
                    "  pr_merge   await-merge  merged\n"
                    "  pr_close   await-merge  abandoned\n\n"
                    "disposition:\n"
                    "  merged     completed\n"
                    "  abandoned  abandoned\n"
                ),
                "spec": (
                    "entry: spec-writer\n\n"
                    "edges:\n"
                    "  spec-writer  done    open-pr\n"
                    "  open-pr      done    await-merge\n"
                    "  await-merge  changes spec-writer\n\n"
                    "hooks:\n"
                    "  pr_merge   await-merge  spec-merged\n"
                    "  pr_close   await-merge  abandoned\n\n"
                    "disposition:\n"
                    "  spec-merged  completed\n"
                    "  abandoned    abandoned\n"
                ),
            },
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)

        code_item = store.create_item("code feature", "a description", workflow="standard")
        code_url = "https://github.com/x/y/pull/100"
        plant_pr(store, code_item, code_url)
        store.create_step(stage="await-merge", role="human", item=code_item
        )

        spec_item = store.create_item("a spec", "a description", workflow="spec")
        spec_url = "https://github.com/x/y/pull/101"
        plant_pr(store, spec_item, spec_url)
        store.create_step(stage="await-merge", role="human", item=spec_item
        )

        worktrees = FakeWorktrees()
        github = FakeGitHub(merged_prs={code_url, spec_url})
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow_service, None, CheckContentPinUseCase(store, github, flow_service, trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(set(result.merged), {code_item, spec_item})
        self.assertEqual(store.get_node(code_item).outcome, "merged")
        self.assertEqual(store.get_node(spec_item).outcome, "spec-merged")


_SPEC_DRIVEN = (
    "entry: spec-writer\n\n"
    "requires: brief repo\n\n"
    "workspace:\n"
    "  spec-await-merge  specs\n\n"
    "phase:\n"
    "  spec-writer       spec\n"
    "  spec-await-merge  spec\n"
    "  write-code        code\n"
    "  code-open-pr      code\n"
    "  code-await-merge  code\n\n"
    "nodes:\n"
    "  write-code        coder\n"
    "  spec-await-merge  await-merge\n"
    "  code-await-merge  await-merge\n\n"
    "edges:\n"
    "  spec-await-merge  spec-merged  write-code\n"
    "  spec-await-merge  changes      spec-writer\n"
    "  write-code        done         code-open-pr\n"
    "  code-await-merge  merged       cleanup\n"
    "  code-await-merge  changes      write-code\n\n"
    "hooks:\n"
    "  pr_merge  spec-await-merge  spec-merged\n"
    "  pr_merge  code-await-merge  merged\n"
    "  pr_close  spec-await-merge  abandoned\n"
    "  pr_close  code-await-merge  abandoned\n"
)


_LOOPING = (
    "entry: plan-next\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  plan-next         plan\n"
    "  write-code        code\n"
    "  code-open-pr      code\n"
    "  code-await-merge  code\n"
    "  cleanup           code\n\n"
    "nodes:\n"
    "  plan-next         planner\n"
    "  write-code        coder\n"
    "  code-await-merge  await-merge\n"
    "  cleanup           cleanup\n\n"
    "edges:\n"
    "  plan-next         item-selected  write-code\n"
    "  write-code        done           code-open-pr\n"
    "  code-await-merge  merged         cleanup\n"
    "  code-await-merge  changes        write-code\n"
    "  cleanup           done           plan-next\n\n"
    "hooks:\n"
    "  pr_merge  code-await-merge  merged\n"
)




class TestMonitorPrsMergeIntoAHumanStage(unittest.TestCase):
    def _setup(self):
        fs = FakeFs(
            metas={
                "planner": {"model": "sonnet"},
                "coder": {"model": "sonnet"},
                "await-merge": {"step": "await-merge"},
                "cleanup": {"step": "cleanup"},
            },
            workflow={"looping": _LOOPING},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        item = store.create_item("deliver the plan", "a description", workflow="looping", project="lightcycle")
        store.add_artifact(item, "repo", "lightcycle")
        url = "https://github.com/x/y/pull/77"
        plant_pr(store, item, url, "code")
        step = store.create_step(stage="code-await-merge",
            role="human", item=item)
        _gh = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, FakeWorktrees(), flow_service, CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None), CheckContentPinUseCase(store, _gh, flow_service, trusted_authors=lambda: frozenset({"review-code"}))
        )
        return store, item, step, uc

    def test_merge_routes_to_the_human_cleanup_stage_and_leaves_the_item_open(self):
        store, item, step, uc = self._setup()

        uc.execute()

        self.assertEqual(store.get_node(step).state, "done")
        self.assertEqual(store.get_node(step).outcome, "merged")
        self.assertEqual(store.get_node(item).state, State.WAITING)
        created = [n for n in store.all_steps() if n.stage == "cleanup" and n.item == item]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].role, "human")




class _RaisingComplete:
    def execute(self, inp):
        raise RuntimeError("completion failed")


class _RacingComplete:
    def __init__(self, store):
        self._store = store

    def execute(self, inp):
        self._store.complete_step_atomic(inp.step, inp.outcome, "", None)
        return CompleteResponse(next_step=None)


class TestMonitorPrsLosingTheCompletionRace(unittest.TestCase):
    def test_a_lost_race_still_records_the_run_close(self):
        store = FakeStore()
        item = store.create_item("deliver", "a description")
        url = "https://github.com/x/y/pull/71"
        rid = plant_pr(store, item, url)
        step = store.create_step(stage="ready-merge", role="human", item=item)
        github = FakeGitHub(merged_prs={url})
        flow = _FlowAdapter(_ROUTES_TO_STAGE_FLOW)
        uc = ResolveMergedPrsUseCase(
            store, github, FakeWorktrees(), flow, _RacingComplete(store),
            CheckContentPinUseCase(store, github, flow, trusted_authors=lambda: frozenset({"review-code"})),
        )

        uc.execute()

        self.assertEqual(store.open_runs_of(item), [])
        self.assertEqual(store.get_run(rid).state, "merged")
        self.assertEqual(store.get_node(step).state, "done")


class TestMonitorPrsResolvePairIsOneTransaction(unittest.TestCase):
    def _setup(self, github_kwargs):
        store = FakeStore()
        item = store.create_item("deliver", "a description")
        url = "https://github.com/x/y/pull/71"
        rid = plant_pr(store, item, url)
        step = store.create_step(stage="ready-merge", role="human", item=item)
        worktrees = FakeWorktrees()
        github = FakeGitHub(**github_kwargs(url))
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, _FlowAdapter(_ROUTES_TO_STAGE_FLOW), _RaisingComplete(),
            CheckContentPinUseCase(store, github, _FlowAdapter(_ROUTES_TO_STAGE_FLOW), trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, rid, step, worktrees, uc

    def test_failed_completion_on_merge_leaves_the_run_open_for_the_next_tick(self):
        store, item, rid, step, worktrees, uc = self._setup(lambda url: {"merged_prs": {url}})

        with self.assertRaises(RuntimeError):
            uc.execute()

        self.assertEqual([r.id for r in store.open_runs_of(item)], [rid])
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(getattr(worktrees, "released", []), [])

    def test_failed_completion_on_close_leaves_the_run_open_for_the_next_tick(self):
        store, item, rid, step, worktrees, uc = self._setup(
            lambda url: {"closed_prs": {url}}
        )

        with self.assertRaises(RuntimeError):
            uc.execute()

        self.assertEqual([r.id for r in store.open_runs_of(item)], [rid])
        self.assertNotEqual(store.get_node(step).state, "done")


class TestMonitorPrsSpecMergeContinuesToCode(unittest.TestCase):
    def _setup(self):
        fs = FakeFs(
            metas={
                "coder": {"model": "sonnet", "accepts": {"spec": "required"}},
                "await-merge": {"step": "await-merge"},
            },
            workflow={"spec-driven": _SPEC_DRIVEN},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        spec_item = store.create_item("LC-59: phase c1", "a description", workflow="spec-driven", project="lightcycle")
        store.add_artifact(spec_item, "repo", "lightcycle")
        store.add_artifact(spec_item, "spec", "lightcycle/LC-59-phase-c1.md")
        store.add_artifact(spec_item, "branch", "spec/LC-59-phase-c1", label="spec")
        spec_url = "https://github.com/x/y/pull/101"
        plant_pr(store, spec_item, spec_url, "spec")
        store.create_step(stage="spec-await-merge", role="human", item=spec_item
        )
        worktrees = FakeWorktrees()
        github = FakeGitHub(merged_prs={spec_url})
        complete = CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None)
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow_service, complete, CheckContentPinUseCase(store, github, flow_service, trusted_authors=lambda: frozenset({"review-code"}))
        )
        return store, spec_item, uc, spec_url, worktrees, github

    def test_spec_merge_advances_the_same_item_to_write_code(self):
        store, spec_item, uc, spec_url, worktrees, github = self._setup()

        result = uc.execute()

        self.assertEqual(result.merged, [spec_item])
        node = store.get_node(spec_item)
        self.assertEqual(node.id, spec_item)
        self.assertEqual(node.workflow, "spec-driven")
        self.assertEqual(node.state, State.QUEUED)
        all_items = [n for n in store.all_nodes() if n.type == "item"]
        self.assertEqual([n.id for n in all_items], [spec_item])
        steps = [s for s in store.children(spec_item) if s.state != "done"]
        self.assertEqual([s.stage for s in steps], ["write-code"])

    def test_crossing_the_phase_boundary_releases_only_the_spec_run(self):
        store, spec_item, uc, spec_url, worktrees, github = self._setup()

        uc.execute()

        self.assertEqual(worktrees.released, ["%s.p1.spec" % spec_item])
        self.assertEqual(worktrees.removed, [])
        self.assertNotEqual(store.get_node(spec_item).state, "done")

    def test_running_twice_does_not_re_advance(self):
        store, spec_item, uc, spec_url, worktrees, github = self._setup()
        uc.execute()
        first_run_steps = {s.id for s in store.children(spec_item)}

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual({s.id for s in store.children(spec_item)}, first_run_steps)

    def test_phase_filtered_pr_lookup_ignores_the_merged_spec_pr_once_a_code_pr_is_open(self):
        store, spec_item, uc, spec_url, worktrees, github = self._setup()
        uc.execute()

        code_url = "https://github.com/x/y/pull/202"
        plant_pr(store, spec_item, code_url, "code")

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual(store.get_node(spec_item).state, State.QUEUED)


_SAME_REPO_TWO_PHASE = (
    "entry: feature-writer\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  feature-writer       feature\n"
    "  feature-await-merge  feature\n"
    "  write-code           code\n"
    "  code-await-merge     code\n\n"
    "nodes:\n"
    "  write-code           coder\n"
    "  feature-await-merge  await-merge\n"
    "  code-await-merge     await-merge\n\n"
    "edges:\n"
    "  feature-await-merge  feature-merged  write-code\n"
    "  feature-await-merge  changes         feature-writer\n"
    "  write-code           done            code-await-merge\n"
    "  code-await-merge     merged          cleanup\n\n"
    "hooks:\n"
    "  pr_merge  feature-await-merge  feature-merged\n"
    "  pr_merge  code-await-merge     merged\n"
    "  pr_close  feature-await-merge  abandoned\n"
    "  pr_close  code-await-merge     abandoned\n"
)




class TestMonitorPrsPhaseBoundarySameRepo(unittest.TestCase):
    def test_crossing_a_phase_boundary_removes_the_worktree_even_within_one_repo(self):
        fs = FakeFs(
            metas={
                "coder": {"model": "sonnet"},
                "await-merge": {"step": "await-merge"},
            },
            workflow={"bdd": _SAME_REPO_TWO_PHASE},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        item = store.create_item("LC-7: login", "a description", workflow="bdd", project="app")
        store.add_artifact(item, "repo", "app")
        store.add_artifact(item, "branch", "feat/LC-7-feature-login", label="feature")
        url = "https://github.com/x/y/pull/7"
        plant_pr(store, item, url, "feature")
        store.create_step(stage="feature-await-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        complete = CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None)
        _gh = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, flow_service, complete, CheckContentPinUseCase(store, _gh, flow_service, trusted_authors=lambda: frozenset({"review-code"}))
        )

        uc.execute()

        self.assertEqual(worktrees.released, ["%s.p1.feature" % item])
        self.assertEqual(worktrees.removed, [])




class TestMonitorPrsSecondRound(unittest.TestCase):
    def _use_case(self, store, github):
        return ResolveMergedPrsUseCase(
            store, github, FakeWorktrees(), _FlowAdapter(_FLOW), None,
            CheckContentPinUseCase(store, github, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"})),
        )

    def _two_rounds(self, first, second):
        store = FakeStore()
        item = store.create_item("my feature", "a description")
        plant_pr(store, item, first, branch="feat/x-amend", state="merged")
        round_two = plant_pr(store, item, second, branch="feat/x-amend-r2")
        step = store.create_step(stage="ready-merge", role="human", item=item)
        return store, item, step, round_two

    def test_the_second_round_is_a_new_open_run_with_its_own_pr(self):
        first, second = "https://github.com/x/y/pull/1", "https://github.com/x/y/pull/2"

        store, item, step, round_two = self._two_rounds(first, second)

        self.assertTrue(store.get_run(round_two).is_open)
        self.assertTrue(round_two.endswith(".r2"))
        self.assertEqual(store.current_run(item, None).pr, second)

    def test_the_merged_first_round_pr_does_not_complete_the_second_round(self):
        first, second = "https://github.com/x/y/pull/1", "https://github.com/x/y/pull/2"
        store, item, step, _ = self._two_rounds(first, second)

        result = self._use_case(store, FakeGitHub(merged_prs={first})).execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_the_second_round_pr_alone_completes_the_stage(self):
        first, second = "https://github.com/x/y/pull/1", "https://github.com/x/y/pull/2"
        store, item, step, _ = self._two_rounds(first, second)

        result = self._use_case(store, FakeGitHub(merged_prs={second})).execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, "done")


class TestMonitorPrsMerged(unittest.TestCase):
    def _setup(self, pr_url, github, flow=None):
        store = FakeStore()
        item = store.create_item("my feature", "a description")
        plant_pr(store, item, pr_url)
        step = store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, _FlowAdapter(flow or _FLOW), None, CheckContentPinUseCase(store, github, _FlowAdapter(flow or _FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )
        return store, item, step, worktrees, uc

    def test_merged_pr_closes_story_and_children(self):
        url = "https://github.com/x/y/pull/1"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub(merged_prs={url}))

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, "done")
        self.assertEqual(store.get_node(item).disposition, "completed")
        self.assertEqual(store.get_node(step).state, "done")
        self.assertIn(item, worktrees.removed)

    def test_merged_story_closes_with_declared_merge_reason(self):
        url = "https://github.com/x/y/pull/2"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub(merged_prs={url}))

        uc.execute()

        self.assertEqual(store.get_node(item).outcome, "merged")
        self.assertEqual(store.get_node(item).disposition, "completed")

    def test_open_pr_does_not_close_story(self):
        url = "https://github.com/x/y/pull/3"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub())

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual(result.abandoned, [])
        self.assertEqual(store.get_node(item).state, State.WAITING)
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(worktrees.removed, [])

    def test_is_merged_failure_does_not_close_story(self):
        url = "https://github.com/x/y/pull/44"
        store, item, step, worktrees, uc = self._setup(
            url, FakeGitHub(merged_prs={url}, failing_calls={"is_merged"})
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual(store.get_node(item).state, State.WAITING)
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(worktrees.removed, [])

    def test_already_closed_story_is_skipped(self):
        url = "https://github.com/x/y/pull/4"
        store = FakeStore()
        item = store.create_item("done feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="ready-merge", role="human", item=item
        )
        store.complete_node(step, "merged")
        store.complete_node(item, "merged")
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, _FlowAdapter(_FLOW), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])

    def _route_rig(self, stage, url):
        store = FakeStore()
        item = store.create_item("live task feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage=stage, role="agent", item=item)
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(merged_prs={url})
        adapter = _FlowAdapter(_FLOW)
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, adapter,
            CompleteStepUseCase(store, adapter, worktrees=NoopWorktrees(), config=None),
            CheckContentPinUseCase(store, _gh, adapter, trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, step, uc

    def test_merged_pr_routes_a_live_task_upstream_of_ready_merge_to_the_merge_edge(self):
        store, item, step, uc = self._route_rig("build", "https://github.com/x/y/pull/40")

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(store.get_node(step).outcome, "merged")

    def test_merged_pr_routes_a_live_task_regressed_to_review_to_the_merge_edge(self):
        store, item, step, uc = self._route_rig("review", "https://github.com/x/y/pull/41")

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(store.get_node(step).outcome, "merged")

    def test_task_without_pr_artifact_is_skipped(self):
        store = FakeStore()
        item = store.create_item("no-pr feature", "a description")
        store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        github = FakeGitHub(merged_prs={"anything"})
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, _FlowAdapter(_FLOW), None, CheckContentPinUseCase(store, github, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])

    def test_task_without_parent_is_skipped(self):
        store = FakeStore()
        create_owned_step(store, "ready-merge: orphan", stage="ready-merge", role="human")
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(merged_prs={"x"})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, _FlowAdapter(_FLOW), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])

    def test_arbitrary_step_and_outcome_names_monitored_via_merge(self):
        arbitrary_flow = flow_from_metas(
            {
                "gatekeeper": {
                    "step": "await-ship",
                    "routes": {"shipped": "done-step"},
                    "on_pr_merge": "shipped",
                }
            },
            disposition={"shipped": "completed"},
        )
        url = "https://github.com/x/y/pull/99"
        store = FakeStore()
        item = store.create_item("ship it", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="await-ship", role="human", item=item)
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, _FlowAdapter(arbitrary_flow), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(arbitrary_flow), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).outcome, "shipped")
        self.assertEqual(store.get_node(item).disposition, "completed")
        self.assertIn(item, worktrees.removed)




class TestMonitorPrsClosedUnmerged(unittest.TestCase):
    def _setup(self, pr_url, github, flow=None):
        store = FakeStore()
        item = store.create_item("abandoned feature", "a description")
        plant_pr(store, item, pr_url)
        step = store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, _FlowAdapter(flow or _FLOW), None, CheckContentPinUseCase(store, github, _FlowAdapter(flow or _FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )
        return store, item, step, worktrees, uc

    def test_closed_unmerged_pr_closes_story(self):
        url = "https://github.com/x/y/pull/10"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub(closed_prs={url}))

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(result.merged, [])
        self.assertEqual(store.get_node(item).state, "done")
        self.assertEqual(store.get_node(item).disposition, "abandoned")
        self.assertEqual(store.get_node(step).state, "done")
        self.assertIn(item, worktrees.removed)

    def test_closed_unmerged_story_closes_with_declared_outcome(self):
        url = "https://github.com/x/y/pull/11"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub(closed_prs={url}))

        uc.execute()

        self.assertEqual(store.get_node(item).outcome, "abandoned")
        self.assertEqual(store.get_node(item).disposition, "abandoned")

    def test_open_pr_does_not_take_abandon_path(self):
        url = "https://github.com/x/y/pull/12"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub())

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(store.get_node(item).state, State.WAITING)
        self.assertEqual(worktrees.removed, [])

    def test_is_closed_unmerged_failure_does_not_close_story(self):
        url = "https://github.com/x/y/pull/45"
        store, item, step, worktrees, uc = self._setup(
            url, FakeGitHub(closed_prs={url}, failing_calls={"is_closed_unmerged"})
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(store.get_node(item).state, State.WAITING)
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(worktrees.removed, [])

    def test_merged_pr_does_not_take_abandon_path(self):
        url = "https://github.com/x/y/pull/13"
        store, item, step, worktrees, uc = self._setup(url, FakeGitHub(merged_prs={url}))

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(result.merged, [item])

    def test_arbitrary_close_outcome_name_is_used(self):
        arbitrary_flow = flow_from_metas(
            {
                "gatekeeper": {
                    "step": "await-ship",
                    "routes": {"shipped": "done-step", "cancelled": "done-step"},
                    "on_pr_merge": "shipped",
                    "on_pr_close": "cancelled",
                }
            },
            disposition={"shipped": "completed", "cancelled": "abandoned"},
        )
        url = "https://github.com/x/y/pull/20"
        store = FakeStore()
        item = store.create_item("cancelled work", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="await-ship", role="human", item=item
        )
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(closed_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, _FlowAdapter(arbitrary_flow), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(arbitrary_flow), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).outcome, "cancelled")
        self.assertEqual(store.get_node(item).disposition, "abandoned")
        self.assertIn(item, worktrees.removed)

    def test_step_without_on_pr_close_not_abandoned_on_close(self):
        url = "https://github.com/x/y/pull/21"
        store, item, step, worktrees, uc = self._setup(
            url, FakeGitHub(closed_prs={url}), flow=_MERGE_ONLY_FLOW
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(store.get_node(item).state, State.WAITING)

    def test_closed_unmerged_pr_advances_to_a_declared_gate_instead_of_closing(self):
        url = "https://github.com/x/y/pull/23"
        store = FakeStore()
        item = store.create_item("gated feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        flow_adapter = _FlowAdapter(_CLOSE_ROUTES_TO_HUMAN_GATE_FLOW)
        complete = CompleteStepUseCase(store, flow_adapter, worktrees=NoopWorktrees(), config=None)
        _gh = FakeGitHub(closed_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, flow_adapter, complete, CheckContentPinUseCase(store, _gh, flow_adapter, trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).state, State.WAITING)
        self.assertEqual(store.get_node(step).state, "done")
        live_steps = [s for s in store.children(item) if s.state != "done"]
        self.assertEqual([s.stage for s in live_steps], ["confirm-abandon"])
        self.assertEqual(worktrees.removed, [])

    def test_closed_unmerged_pr_closes_story_whose_live_task_is_at_watch_pr(self):
        url = "https://github.com/x/y/pull/22"
        store = FakeStore()
        item = store.create_item("watched feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="watch-pr", role="agent", item=item
        )
        worktrees = FakeWorktrees()
        _gh = FakeGitHub(closed_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, worktrees, _FlowAdapter(_FLOW), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).state, "done")
        self.assertEqual(store.get_node(step).state, "done")
        self.assertIn(item, worktrees.removed)




class TestUndeclaredDispositionParksTheMergeStage(unittest.TestCase):
    def test_a_merge_outcome_without_a_disposition_parks_the_merge_step_not_an_earlier_open_step(self):
        flow = flow_from_metas(
            {
                "spec-fb": {"step": "spec-feedback", "routes": {"done": "await-ship"}},
                "gatekeeper": {
                    "step": "await-ship",
                    "routes": {"shipped": "done-step"},
                    "on_pr_merge": "shipped",
                },
            },
        )
        url = "https://github.com/x/y/pull/98"
        store = FakeStore()
        item = store.create_item("ship it", "a description")
        plant_pr(store, item, url)
        other = store.create_step(stage="spec-feedback", role="agent", item=item)
        merge_step = store.create_step(stage="await-ship", role="human", item=item)
        _gh = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, _gh, FakeWorktrees(), _FlowAdapter(flow), None, CheckContentPinUseCase(store, _gh, _FlowAdapter(flow), trusted_authors=lambda: frozenset({"review-code"}))
        )

        uc.execute()

        self.assertIn("does not declare", store.get_node(merge_step).park.reason)
        self.assertIsNone(store.get_node(other).park.reason)


class TestLatestStepOrdering(unittest.TestCase):
    def test_mixed_utc_offsets_sort_chronologically_not_as_raw_strings(self):
        store = FakeStore()
        item = store.create_item("it", "a description")
        earliest = store.create_step(stage="build", role="agent", item=item)
        store._records[earliest]["created_at"] = "2026-01-01T10:00:00+00:00"
        true_latest = store.create_step(stage="build", role="agent", item=item)
        store._records[true_latest]["created_at"] = "2026-01-01T05:00:00-12:00"
        greatest_raw_string = store.create_step(stage="build", role="agent", item=item
        )
        store._records[greatest_raw_string]["created_at"] = "2026-01-01T15:00:00+00:00"

        result = latest_step(store, item)

        self.assertEqual(result.id, true_latest)


if __name__ == "__main__":
    unittest.main()




_TWO_GATES_ONE_PHASE = (
    "entry: spec-writer\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  spec-writer         spec\n"
    "  spec-await-merge    spec\n"
    "  nochange-await-merge spec\n"
    "  write-code          code\n\n"
    "nodes:\n"
    "  spec-await-merge     await-merge\n"
    "  nochange-await-merge await-merge\n"
    "  write-code           coder\n"
    "  spec-writer          coder\n\n"
    "edges:\n"
    "  spec-await-merge     spec-merged  write-code\n"
    "  nochange-await-merge no-change-merged  end\n"
    "  spec-await-merge     abandoned    spec-writer\n\n"
    "hooks:\n"
    "  pr_merge  nochange-await-merge  no-change-merged\n"
    "  pr_merge  spec-await-merge      spec-merged\n"
    "  pr_close  nochange-await-merge  no-change-abandoned\n"
    "  pr_close  spec-await-merge      abandoned\n\n"
    "disposition:\n"
    "  no-change-merged     completed\n"
    "  no-change-abandoned  abandoned\n"
)


_CODE_GATE_FLOW = (
    "entry: write-code\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  write-code        code\n"
    "  code-await-merge  code\n\n"
    "nodes:\n"
    "  code-await-merge  await-merge\n"
    "  write-code        coder\n\n"
    "edges:\n"
    "  write-code  done  code-await-merge\n\n"
    "hooks:\n"
    "  pr_merge  code-await-merge  merged\n"
    "  pr_close  code-await-merge  abandoned\n\n"
    "disposition:\n"
    "  merged     completed\n"
    "  abandoned  abandoned\n"
)


class TestSharedPhaseGatesResolveOnlyTheGateTheItemIsAt(unittest.TestCase):
    def _setup(self, at, github_kwargs, github=None, run_phase="spec", graph=_TWO_GATES_ONE_PHASE):
        from lightcycle.domain.flow import Flow
        from lightcycle.domain.flow.graph import parse_graph

        metas = {"await-merge": {"step": "await-merge"}, "coder": {"model": "sonnet"}}
        flow = Flow.from_graph(parse_graph(graph), metas)
        store = FakeStore()
        item = store.create_item("spec item", "a description")
        url = "https://github.com/x/y/pull/9"
        plant_pr(store, item, url, run_phase)
        step = store.create_step(stage=at, role="human", item=item)
        gh = github(url) if github else FakeGitHub(**github_kwargs(url))
        adapter = _FlowAdapter(flow)
        uc = ResolveMergedPrsUseCase(
            store, gh, FakeWorktrees(), adapter, CompleteStepUseCase(store, adapter, worktrees=NoopWorktrees(), config=None),
            CheckContentPinUseCase(store, gh, adapter, trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, step, uc

    def test_a_merge_read_once_is_not_lost_to_the_gate_checked_first(self):
        from lightcycle.adapters.simulate import ScriptedGitHub

        def scripted(url):
            gh = ScriptedGitHub()
            gh.script_merge(url)
            return gh

        store, item, step, uc = self._setup("spec-await-merge", None, github=scripted)

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).outcome, "spec-merged")

    def test_merge_at_the_edge_gate_advances_and_does_not_close_through_the_terminal_gate(self):
        store, item, step, uc = self._setup("spec-await-merge", lambda u: {"merged_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).outcome, "spec-merged")
        self.assertNotEqual(store.get_node(item).state, State.DONE)
        self.assertEqual(
            [s.stage for s in store.children(item) if s.state != "done"], ["write-code"]
        )

    def test_merge_at_the_terminal_gate_still_closes_the_item_with_its_disposition(self):
        store, item, step, uc = self._setup("nochange-await-merge", lambda u: {"merged_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, State.DONE)

    def test_close_at_the_edge_gate_does_not_close_through_the_terminal_gate(self):
        store, item, step, uc = self._setup("spec-await-merge", lambda u: {"closed_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(step).outcome, "abandoned")
        self.assertNotEqual(store.get_node(item).state, State.DONE)

    def test_close_at_the_terminal_gate_still_closes_the_item_with_its_disposition(self):
        store, item, step, uc = self._setup("nochange-await-merge", lambda u: {"closed_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).state, State.DONE)

    def test_merge_does_not_close_an_item_active_at_write_code(self):
        store, item, step, uc = self._setup("write-code", lambda u: {"merged_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(item).state, State.DONE)
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_close_of_a_spec_run_does_not_close_an_item_active_in_the_code_phase(self):
        store, item, step, uc = self._setup("write-code", lambda u: {"closed_prs": {u}})

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertNotEqual(store.get_node(item).state, State.DONE)
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_close_of_a_code_run_closes_an_item_active_at_write_code(self):
        store, item, step, uc = self._setup(
            "write-code", lambda u: {"closed_prs": {u}}, run_phase="code", graph=_CODE_GATE_FLOW
        )

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).state, State.DONE)


class _RefusingWorktrees(FakeWorktrees):
    def __init__(self):
        super().__init__()
        self.merged_prs_seen = []

    def teardown_refusals(self, item, merged_prs=frozenset()):
        self.merged_prs_seen.append(merged_prs)
        return ["worktree /w has uncommitted paths: a.py"]

    def pass_release_refusals(self, item, runs, merged_prs=frozenset()):
        return []

    def phase_release_refusals(self, run):
        return []


class TestTeardownRefusalSkipsTheItemForTheTick(unittest.TestCase):
    def test_two_ticks_leave_the_item_open_with_one_park_note(self):
        from lightcycle.domain.flow import Flow
        from lightcycle.domain.flow.graph import parse_graph

        metas = {"await-merge": {"step": "await-merge"}, "coder": {"model": "sonnet"}}
        flow = Flow.from_graph(parse_graph(_TWO_GATES_ONE_PHASE), metas)
        store = FakeStore()
        item = store.create_item("spec item", "a description")
        url = "https://github.com/x/y/pull/9"
        plant_pr(store, item, url, "spec")
        step = store.create_step(stage="nochange-await-merge", role="human", item=item)
        gh = FakeGitHub(merged_prs={url})
        adapter = _FlowAdapter(flow)
        worktrees = _RefusingWorktrees()
        uc = ResolveMergedPrsUseCase(
            store, gh, worktrees, adapter, CompleteStepUseCase(store, adapter, worktrees=NoopWorktrees(), config=None),
            CheckContentPinUseCase(store, gh, adapter, trusted_authors=lambda: frozenset({"review-code"})),
        )

        first = uc.execute()
        second = uc.execute()

        self.assertEqual(first.merged, [])
        self.assertEqual(second.merged, [])
        self.assertNotEqual(store.get_node(item).state, State.DONE)
        self.assertEqual((store.get_node(step).notes or "").count("BLOCKED:"), 1)
        self.assertEqual(worktrees.merged_prs_seen[0], frozenset({url}))


class _GuardCfg:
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


class TestPhaseReleaseGuard(unittest.TestCase):
    REPO = "/elsewhere/app"
    BRANCH = "feat/app-x"
    URL = "https://github.com/x/y/pull/21"

    def _setup(self, github, flow=None, **git_kwargs):
        from lightcycle.application.services.worktree import WorktreeService
        from tests.support.fake_git import FakeGit

        store = FakeStore()
        item = store.create_item("my feature", "a description")
        store.add_artifact(item, "repo", self.REPO)
        rid = plant_pr(store, item, self.URL, branch=self.BRANCH)
        step = store.create_step(stage="ready-merge", role="human", item=item)
        git = FakeGit(branches={(self.REPO, self.BRANCH)}, ref="origin/main", **git_kwargs)
        svc = WorktreeService(store, git, fs=None, config=_GuardCfg(), flow=NoFlow())
        adapter = _FlowAdapter(flow or _FLOW)
        uc = ResolveMergedPrsUseCase(
            store, github, svc, adapter, CompleteStepUseCase(store, adapter, worktrees=NoopWorktrees(), config=None),
            CheckContentPinUseCase(store, github, adapter, trusted_authors=lambda: frozenset({"review-code"})),
        )
        path = svc.path_for_run(store.get_run(rid))
        return store, item, step, rid, git, uc, path

    @staticmethod
    def _removed(git):
        return [c for c in git.calls if c[0] in ("remove_worktree", "delete_branch")]

    def test_dirty_merged_phase_worktree_parks_the_gate_and_releases_nothing(self):
        store, item, step, rid, git, uc, path = self._setup(FakeGitHub(merged_prs={self.URL}))
        git._registered = {path}
        git._uncommitted = {path: ["a.py", "b.py"]}

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertTrue(store.get_run(rid).is_open)
        self.assertEqual(self._removed(git), [])
        self.assertIn("a.py, b.py", store.get_node(step).park.reason)

    def test_two_ticks_over_a_dirty_tree_leave_one_park_note_then_a_clean_tick_completes(self):
        store, item, step, rid, git, uc, path = self._setup(FakeGitHub(merged_prs={self.URL}))
        git._registered = {path}
        git._uncommitted = {path: ["a.py"]}

        uc.execute()
        uc.execute()

        self.assertEqual((store.get_node(step).notes or "").count("BLOCKED:"), 1)

        git._uncommitted = {}
        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, "done")

    def test_refused_release_leaves_the_gate_in_the_escalation_bucket(self):
        from lightcycle.domain.work import row_bucket

        flow = _ROUTES_TO_STAGE_FLOW
        store, item, step, rid, git, uc, path = self._setup(
            FakeGitHub(merged_prs={self.URL}), flow=flow
        )
        git._registered = {path}
        git._uncommitted = {path: ["a.py"]}

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.classify_for_human(flow)[0], "blocked")
        self.assertEqual(row_bucket(node, flow, True), "escalation")
        self.assertIn("merged-phase release refused", node.park.reason)
        self.assertIn("a.py", node.park.reason)
        self.assertNotEqual(node.state, "done")
        self.assertNotIn("--state ready", node.park.needs)
        self.assertIn("commit, push or discard the work named", node.park.needs)

    def test_removing_the_named_path_lets_the_next_tick_release_and_clear_the_park(self):
        store, item, step, rid, git, uc, path = self._setup(
            FakeGitHub(merged_prs={self.URL}), flow=_ROUTES_TO_STAGE_FLOW
        )
        git._registered = {path}
        git._uncommitted = {path: ["a.py"]}
        uc.execute()
        self.assertTrue(store.get_node(step).park)

        git._uncommitted = {}
        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, "done")
        self.assertFalse(store.get_node(step).park)

    def test_clean_worktree_proceeds_even_with_commits_beyond_the_base(self):
        store, item, step, rid, git, uc, path = self._setup(
            FakeGitHub(merged_prs={self.URL}), beyond={(self.REPO, self.BRANCH): ["a1"]}
        )
        git._registered = {path}

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, "done")

    def test_abandoned_close_gets_the_same_dirty_only_check(self):
        flow_with_abandon = flow_from_metas(
            {
                "reviewer": {
                    "step": "ready-merge",
                    "routes": {"merged": "cleanup", "abandoned": "build"},
                    "on_pr_merge": "merged",
                    "on_pr_close": "abandoned",
                },
                "cleanup": {"step": "cleanup"},
                "build": {"step": "build"},
            }
        )
        url = self.URL
        store, item, step, rid, git, uc, path = self._setup(
            FakeGitHub(closed_prs={url}), flow=flow_with_abandon
        )
        git._registered = {path}
        git._uncommitted = {path: ["a.py"]}

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(self._removed(git), [])

        git._uncommitted = {}
        result = uc.execute()

        self.assertEqual(result.abandoned, [item])


class _StubComplete:
    def __init__(self, store, item, remove_label=False):
        self._store = store
        self._item = item
        self._remove_label = remove_label

    def execute(self, inp):
        self._store.complete_node(inp.step, inp.outcome)
        if self._remove_label:
            self._store.label_remove(self._item, RELEASE_PENDING_LABEL)
        return CompleteResponse(next_step=None)


class TestMonitorPrsMergePathReleasePendingMarker(unittest.TestCase):
    def _setup(self, release_failures=0, remove_label=False, held=False):
        store = FakeStore()
        item = store.create_item("deliver", "a description")
        url = "https://github.com/x/y/pull/81"
        plant_pr(store, item, url)
        step = store.create_step(stage="ready-merge", role="human", item=item)
        if held:
            store.label_add(item, RELEASE_PENDING_LABEL)
        worktrees = FakeWorktrees(release_failures=release_failures)
        github = FakeGitHub(merged_prs={url})
        flow = _FlowAdapter(_ROUTES_TO_STAGE_FLOW)
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow, _StubComplete(store, item, remove_label),
            CheckContentPinUseCase(store, github, flow, trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, step, worktrees, uc

    def test_marker_is_cleared_after_a_successful_merge_path_release(self):
        store, item, step, worktrees, uc = self._setup()

        uc.execute()

        self.assertEqual(len(worktrees.released), 1)
        self.assertNotIn(RELEASE_PENDING_LABEL, store.labels_of(item))

    def test_failed_release_keeps_the_marker_and_the_close_and_returns_normally(self):
        store, item, step, worktrees, uc = self._setup(release_failures=1)

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, "done")
        self.assertEqual(store.open_runs_of(item), [])
        self.assertIn(RELEASE_PENDING_LABEL, store.labels_of(item))

    def test_failed_release_does_not_stop_other_items_in_the_same_call(self):
        store, item, step, worktrees, uc = self._setup(release_failures=1)
        other = store.create_item("other", "a description")
        plant_pr(store, other, "https://github.com/x/y/pull/81")
        store.create_step(stage="ready-merge", role="human", item=other)

        result = uc.execute()

        self.assertEqual(sorted(result.merged), sorted([item, other]))

    def test_marker_already_on_the_item_survives_a_successful_release(self):
        store, item, step, worktrees, uc = self._setup(held=True)

        uc.execute()

        self.assertEqual(len(worktrees.released), 1)
        self.assertIn(RELEASE_PENDING_LABEL, store.labels_of(item))

    def test_an_inner_marker_removal_during_completion_does_not_clear_the_merge_marker(self):
        store, item, step, worktrees, uc = self._setup(release_failures=1, remove_label=True)

        uc.execute()

        self.assertIn(RELEASE_PENDING_LABEL, store.labels_of(item))


class _FlakyDeleteGit(FakeGit):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.delete_failures = 1

    def delete_branch(self, root, branch):
        if self.delete_failures > 0:
            self.delete_failures -= 1
            raise GitReadError("cannot check branch")
        super().delete_branch(root, branch)


class TestMergePathReleaseFinishedByALaterTick(unittest.TestCase):
    PROJECTS = "/projects"
    TARGET = "/projects/app"
    BRANCH = "feat/app-code-login"

    def _setup(self):
        fs = FakeFs(
            metas={
                "coder": {"model": "sonnet", "accepts": {"spec": "required"}},
                "await-merge": {"step": "await-merge"},
            },
            workflow={"spec-driven": _SPEC_DRIVEN},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        item = store.create_item("Login", "a description", workflow="spec-driven", project="lightcycle")
        store.add_project("acme/app", local_path=self.TARGET)
        store.add_artifact(item, "repo", "app")
        store.add_artifact(item, "spec", "app/LOGIN.md")
        url = "https://github.com/x/y/pull/301"
        rid = plant_pr(store, item, url, "spec", branch=self.BRANCH)
        store.create_step(stage="spec-await-merge", role="human", item=item)
        git = _FlakyDeleteGit(repos={self.TARGET}, base="origin/main")
        worktrees = WorktreeService(
            store, git, FakeFs(), _Cfg(self.PROJECTS), flow=_FakeFlow(), scaffold=_Scaffold())
        path = worktrees.path_for_run(store.get_run(rid))
        git._registered.add(path)
        git._branches.add((self.TARGET, self.BRANCH))
        github = FakeGitHub(merged_prs={url})
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow_service, CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None),
            CheckContentPinUseCase(store, github, flow_service, trusted_authors=lambda: frozenset({"review-code"})),
        )
        self.flow_service = flow_service
        return store, item, rid, git, worktrees, path, uc

    def _claim_next(self, store, role="agent"):
        flow = self.flow_service
        claim = ClaimStepUseCase(
            store, flow, FakeClaimWorktrees(), ClaimWorkers(), ClaimConfig(),
            _claim_budget(FakeGithubBudgetStatus(), flow), StackLayers(FakeGitHub()))
        return claim.execute(ClaimInput(role=role))

    def test_the_step_a_merge_enrols_is_not_claimed_until_the_failed_release_is_finished(self):
        store, item, rid, git, worktrees, path, uc = self._setup()
        gate = ReleaseInterruptedRunsUseCase(store, worktrees, NoHoldNotes())

        uc.execute()

        next_step = active_step_any(store, item)
        self.assertIsNone(self._claim_next(store, next_step.role))
        gate.execute()
        claimed = self._claim_next(store, next_step.role)
        self.assertEqual(claimed.view.step.id, next_step.id)

    def test_a_failed_release_is_finished_by_the_next_tick_before_the_next_step_uses_the_workspace(self):
        store, item, rid, git, worktrees, path, uc = self._setup()
        gate = ReleaseInterruptedRunsUseCase(store, worktrees, NoHoldNotes())

        uc.execute()

        self.assertIn((self.TARGET, self.BRANCH), git._branches)
        self.assertIn(RELEASE_PENDING_LABEL, store.labels_of(item))

        response = gate.execute()

        self.assertEqual(response.released, [rid])
        self.assertNotIn((self.TARGET, self.BRANCH), git._branches)
        self.assertNotIn(RELEASE_PENDING_LABEL, store.labels_of(item))
        next_step = active_step_any(store, item)
        worktrees.ensure(store.get_node(next_step.id))
        self.assertIn("add_worktree", [c[0] for c in git.calls])

    def test_a_failed_merge_path_release_warns_on_stderr_and_keeps_the_marker(self):
        store, item, rid, git, worktrees, path, uc = self._setup()
        err = io.StringIO()

        with contextlib.redirect_stderr(err):
            uc.execute()

        self.assertIn("warning: merge-path release failed for %s" % rid, err.getvalue())
        self.assertIn("release-pending marker kept", err.getvalue())
        self.assertIn(RELEASE_PENDING_LABEL, store.labels_of(item))


class TestResolveMergedPrsOverAStack(unittest.TestCase):
    def _rig(self, layers):
        from tests.support.stacked import STACK_URL

        store = FakeStore()
        item = store.create_item("stacked", "a description")
        rid = plant_pr(store, item, layers[-1].url)
        store.set_stack(rid, STACK_URL)
        step = store.create_step(stage="ready-merge", role="human", item=item)
        github = FakeGitHub(stacks={STACK_URL: layers})
        flow = _FlowAdapter(_FLOW)
        uc = ResolveMergedPrsUseCase(
            store, github, FakeWorktrees(), flow, None,
            CheckContentPinUseCase(
                store, github, flow, trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, step, github, uc

    def test_a_merged_top_layer_closes_the_run_and_names_every_merged_layer(self):
        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(
            build_stack(3, states={1: "merged", 2: "merged", 3: "merged"}))

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, "done")

    def test_a_cleared_stack_takes_the_unstacked_path(self):
        from lightcycle.application.work.link_artifact import LinkArtifactInput, LinkArtifactUseCase
        from tests.support.stacked import build_stack

        layers = build_stack(3, states={1: "merged", 3: "merged"})
        layers_top = layers[-1].url
        store, item, step, github, uc = self._rig(layers)
        LinkArtifactUseCase(store, github, flow=None).execute(
            LinkArtifactInput(item=item, atype="stack", value="", clear=True))
        github._merged.add(layers_top)
        github.calls.clear()

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, "done")
        self.assertNotIn("stack_view", [c[0] for c in github.calls])

    def test_all_three_layers_merged_still_closes_as_merged(self):
        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(
            build_stack(3, states={1: "merged", 2: "merged", 3: "merged"}))

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, "done")

    def test_a_merged_top_layer_with_lower_layers_open_does_not_close_the_run(self):
        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(build_stack(3, states={3: "merged"}))
        worktrees = FakeWorktrees()
        uc._worktrees = worktrees

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        (run,) = store.runs_of(item)
        self.assertEqual(run.state, RunState.OPEN)
        self.assertEqual(getattr(worktrees, "released", []), [])

    def test_a_dropped_layer_followed_by_the_new_top_merging_does_not_close_the_run(self):
        from tests.support.stacked import STACK_URL, build_stack, layer_url

        store = FakeStore()
        item = store.create_item("stacked", "a description")
        rid = plant_pr(store, item, layer_url(3))
        store.set_stack(rid, STACK_URL)
        store.create_step(stage="ready-merge", role="human", item=item)
        github = FakeGitHub(stacks={STACK_URL: build_stack(2, states={1: "merged", 2: "merged"})})
        flow = _FlowAdapter(_FLOW)
        worktrees = FakeWorktrees()
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow, None,
            CheckContentPinUseCase(
                store, github, flow, trusted_authors=lambda: frozenset({"review-code"})),
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(item).state, "done")
        self.assertEqual(getattr(worktrees, "released", []), [])

    def test_a_merged_stack_with_a_null_record_gets_the_final_record_before_the_run_closes(self):
        import json

        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(
            build_stack(3, states={1: "merged", 2: "merged", 3: "merged"}))
        (run,) = store.runs_of(item)
        self.assertIsNone(run.stack_seen)
        released = []

        class _Recording(FakeWorktrees):
            def release_run(self, run, delete_remote=True):
                released.append(run.stack_seen)

        uc._worktrees = _Recording()

        uc.execute()

        (stored,) = store.runs_of(item)
        heads = [e["head_ref"] for e in json.loads(stored.stack_seen)]
        self.assertEqual(heads, ["layer-1", "layer-2", "layer-3"])

    def test_an_equal_stored_record_is_not_rewritten(self):
        from lightcycle.domain.pool import stack_shape
        from tests.support.stacked import build_stack

        layers = build_stack(2, states={1: "merged", 2: "merged"})
        store, item, step, github, uc = self._rig(layers)
        (run,) = store.runs_of(item)
        record = stack_shape.encode(stack_shape.record_of(layers, {}, None))
        store.set_stack_seen(run.id, record)
        writes = []
        original = store.set_stack_seen
        store.set_stack_seen = lambda rid, value: (writes.append(value), original(rid, value))

        uc.execute()

        self.assertEqual(writes, [])

    def test_merged_prs_handed_to_the_close_name_every_merged_layer(self):
        from tests.support.stacked import build_stack, layer_url

        store, item, step, github, uc = self._rig(
            build_stack(2, states={1: "merged", 2: "merged"}))
        seen = []

        class _Recording(FakeWorktrees):
            def teardown_refusals(self, item, merged_prs=frozenset()):
                seen.append(merged_prs)
                return []

        uc._worktrees = _Recording()

        uc.execute()

        self.assertEqual(seen, [frozenset({layer_url(1), layer_url(2)})])

    def test_a_lower_merge_with_the_top_open_is_progress_not_a_merge(self):
        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(build_stack(2, states={1: "merged"}))

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_the_exact_hit_layer_two_merging_after_layer_one_closes_the_run(self):
        from tests.support.stacked import build_stack, with_state

        layers = build_stack(2, states={1: "merged"})
        store, item, step, github, uc = self._rig(layers)
        self.assertEqual(uc.execute().merged, [])

        github.script_stack(
            "https://github.com/acme/widget/stack/3", with_state(layers, 2, "merged"))

        self.assertEqual(uc.execute().merged, [item])

    def test_a_closed_unmerged_layer_never_fires_pr_close(self):
        from tests.support.stacked import build_stack, with_state

        layers = with_state(build_stack(2), 2, "closed")
        store, item, step, github, uc = self._rig(layers)

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_all_three_layers_closed_unmerged_abandons_the_item(self):
        store, item, step, github, uc = self._rig(
            self._all(["closed"] * 3))

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(result.merged, [])
        self.assertEqual(store.get_node(item).state, "done")
        self.assertEqual(store.get_node(item).disposition, "abandoned")

    def _all(self, states):
        from tests.support.stacked import build_stack, with_state

        layers = build_stack(3)
        for n, state in enumerate(states, start=1):
            layers = with_state(layers, n, state)
        return layers

    def test_one_layer_closed_and_another_open_does_not_abandon(self):
        store, item, step, github, uc = self._rig(self._all(["closed", "open", "closed"]))

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertNotEqual(store.get_node(item).state, "done")

    def test_merged_lower_layers_with_the_top_closed_abandon_the_item(self):
        store, item, step, github, uc = self._rig(self._all(["merged", "merged", "closed"]))

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(store.get_node(item).disposition, "abandoned")

    def test_a_merged_top_layer_over_a_closed_layer_does_not_abandon(self):
        store, item, step, github, uc = self._rig(self._all(["closed", "merged", "merged"]))

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertNotEqual(store.get_node(item).state, "done")

    def test_an_all_closed_stack_on_a_held_gate_does_not_abandon(self):
        from lightcycle.application.work.gate_hold import GateHold

        store, item, step, github, uc = self._rig(self._all(["closed"] * 3))
        GateHold(store).place(step, "waiting")

        result = uc.execute()

        self.assertEqual(result.abandoned, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertIn("PR closed without merging", store.get_node(step).notes or "")

    def test_an_abandoned_stack_records_the_merged_layers_so_teardown_exempts_them(self):
        import json

        store, item, step, github, uc = self._rig(self._all(["merged", "closed", "closed"]))
        uc.execute()

        (run,) = store.runs_of(item)
        states = [e["state"] for e in json.loads(run.stack_seen)]
        self.assertEqual(states, ["merged", "closed", "closed"])

    def test_an_unread_stack_does_nothing(self):
        from tests.support.stacked import build_stack

        store, item, step, github, uc = self._rig(build_stack(2, states={1: "merged", 2: "merged"}))
        github._failing_calls = {"stack_view"}

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_a_dissolved_stack_does_nothing(self):
        from tests.support.stacked import STACK_URL, build_stack

        store, item, step, github, uc = self._rig(build_stack(2))
        github._stacks.pop(STACK_URL)

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual(result.abandoned, [])


_CODE_PHASE = (
    "entry: write-code\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  write-code        code\n"
    "  poll-ci           code\n"
    "  watch-ci          code\n"
    "  review-code       code\n"
    "  code-await-merge  code\n"
    "  cleanup           code\n\n"
    "nodes:\n"
    "  write-code        coder\n"
    "  cleanup           coder\n"
    "  code-await-merge  await-merge\n\n"
    "edges:\n"
    "  write-code        done    poll-ci\n"
    "  code-await-merge  merged  cleanup\n\n"
    "hooks:\n"
    "  pr_merge  code-await-merge  merged\n"
    "  pr_close  code-await-merge  abandoned\n"
)

_CODE_PHASE_TERMINAL = _CODE_PHASE.replace(
    "  code-await-merge  merged  cleanup\n",
    "  code-await-merge  merged  end\n",
) + "\ndisposition:\n  merged     completed\n  abandoned  abandoned\n"


class TestMonitorPrsMergedAwayFromTheGate(unittest.TestCase):
    URL = "https://github.com/x/y/pull/301"

    def _rig(self, graph, stage, worktrees=None, phase="code", github=None):
        fs = FakeFs(
            metas={
                "coder": {"model": "sonnet"},
                "await-merge": {"step": "await-merge"},
            },
            workflow={"spec-driven": graph},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        item = store.create_item("LC-1: away", "a description", workflow="spec-driven", project="lightcycle")
        store.add_artifact(item, "repo", "lightcycle")
        plant_pr(store, item, self.URL, phase)
        gate = store.create_step(stage="code-await-merge", role="human", item=item)
        store.complete_step_atomic(gate, "head-moved", None, None)
        step = store.create_step(stage=stage, role="agent", item=item)
        worktrees = worktrees or FakeWorktrees()
        github = github or FakeGitHub(merged_prs={self.URL})
        complete = CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None)
        uc = ResolveMergedPrsUseCase(
            store, github, worktrees, flow_service, complete,
            CheckContentPinUseCase(store, github, flow_service, trusted_authors=lambda: frozenset({"review-code"})),
        )
        return store, item, step, uc

    def _active(self, store, item):
        return [s.stage for s in store.children(item) if s.state != State.DONE]

    def test_merge_routes_each_open_non_gate_step_to_the_merge_edge(self):
        for stage in ("write-code", "poll-ci", "watch-ci", "review-code"):
            with self.subTest(stage=stage):
                store, item, step, uc = self._rig(_CODE_PHASE, stage)
                self.assertEqual(self._active(store, item), [stage])

                result = uc.execute()

                self.assertEqual(result.merged, [item])
                node = store.get_node(step)
                self.assertEqual(node.state, State.DONE)
                self.assertEqual(node.outcome, "merged")
                self.assertEqual(self._active(store, item), ["cleanup"])
                self.assertEqual(store.get_run(store.runs_of(item)[0].id).state, RunState.MERGED)

    def test_a_parked_review_code_step_is_routed_and_its_park_cleared(self):
        store, item, step, uc = self._rig(_CODE_PHASE, "review-code")
        store.update_metadata(
            step, {"reason": "nothing to review", "needs": "close by hand", "tried": None}
        )

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.state, State.DONE)
        self.assertIsNone(node.park.reason)
        self.assertIsNone(node.park.needs)

    def test_merge_with_a_terminal_merge_edge_closes_the_item_from_a_non_gate_step(self):
        store, item, step, uc = self._rig(_CODE_PHASE_TERMINAL, "watch-ci")

        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(item).state, State.DONE)

    def test_merge_does_nothing_in_a_phase_with_two_merge_stages(self):
        fs = FakeFs(
            metas={"coder": {"model": "sonnet"}, "await-merge": {"step": "await-merge"}},
            workflow={"spec-driven": _TWO_GATES_ONE_PHASE},
        )
        store = FakeStore()
        flow_service = FlowService(fs, store)
        item = store.create_item("LC-2: spec", "a description", workflow="spec-driven", project="lightcycle")
        plant_pr(store, item, self.URL, "spec")
        step = store.create_step(stage="spec-writer", role="agent", item=item)
        github = FakeGitHub(merged_prs={self.URL})
        complete = CompleteStepUseCase(store, flow_service, worktrees=NoopWorktrees(), config=None)
        uc = ResolveMergedPrsUseCase(
            store, github, FakeWorktrees(), flow_service, complete,
            CheckContentPinUseCase(store, github, flow_service, trusted_authors=lambda: frozenset({"review-code"})),
        )

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_dirty_worktree_parks_the_routed_step_and_completes_nothing(self):
        class Dirty(FakeWorktrees):
            dirty = True

            def phase_release_refusals(self, run):
                return ["worktree /w has uncommitted paths: a.py"] if self.dirty else []

        worktrees = Dirty()
        store, item, step, uc = self._rig(_CODE_PHASE, "watch-ci", worktrees)

        result = uc.execute()

        self.assertEqual(result.merged, [])
        node = store.get_node(step)
        self.assertNotEqual(node.state, State.DONE)
        self.assertIn("merged-phase release refused", node.park.reason or node.park.needs or "")

        worktrees.dirty = False
        result = uc.execute()

        self.assertEqual(result.merged, [item])
        self.assertEqual(store.get_node(step).state, State.DONE)

    def test_running_twice_does_not_re_route(self):
        store, item, step, uc = self._rig(_CODE_PHASE, "poll-ci")
        uc.execute()
        before = {s.id for s in store.children(item)}

        result = uc.execute()

        self.assertEqual(result.merged, [])
        self.assertEqual({s.id for s in store.children(item)}, before)


_CODE_PHASE_CLOSE_ROUTED = _CODE_PHASE.replace(
    "  code-await-merge  merged  cleanup\n",
    "  code-await-merge  merged  cleanup\n  code-await-merge  abandoned  cleanup\n",
)


class TestMonitorPrsClosedAwayFromTheGate(unittest.TestCase):
    URL = TestMonitorPrsMergedAwayFromTheGate.URL

    def _rig(self, graph, stage, phase="code"):
        return TestMonitorPrsMergedAwayFromTheGate._rig(
            self, graph, stage, phase=phase, github=FakeGitHub(closed_prs={self.URL})
        )

    def _active(self, store, item):
        return [s.stage for s in store.children(item) if s.state != State.DONE]

    def test_close_routes_each_open_non_gate_step_to_the_close_edge(self):
        for stage in ("write-code", "poll-ci", "watch-ci", "review-code"):
            with self.subTest(stage=stage):
                store, item, step, uc = self._rig(_CODE_PHASE_CLOSE_ROUTED, stage)

                result = uc.execute()

                self.assertEqual(result.abandoned, [item])
                node = store.get_node(step)
                self.assertEqual(node.state, State.DONE)
                self.assertEqual(node.outcome, "abandoned")
                self.assertEqual(self._active(store, item), ["cleanup"])
                self.assertEqual(store.get_run(store.runs_of(item)[0].id).state, RunState.ABANDONED)
