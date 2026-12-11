import time
import unittest
from tests.support.null_collaborators import NoopWorktrees, NoFlow

from lightcycle.application.pool.pr_writes import InlinePrWrites
from lightcycle.application.flow.complete_step import CompleteStepUseCase
from lightcycle.application.pool import MonitorPrsUseCase, TickInput
from tests.support.fake_view_freshness import AlwaysConfirmed
from tests.support.fake_fs import flow_from_metas
from lightcycle.ports.github import CheckRun, Comment
from tests.support.fake_github import FakeGitHub
from tests.support.tick_factory import make_tick
from tests.support.fake_store import FakeStore

_BOT_LOGIN = "copilot-pull-request-reviewer[bot]"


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
        self.paths = {}

    def remove(self, item):
        self.removed.append(item)

    def worktree_path(self, node):
        return self.paths.get(node.item)


class FakeWorkers:
    def __init__(self):
        pass

    def workers_state(self):
        return []

    def begin_tick(self):
        return None

    def end_tick(self):
        return None

    def pid_alive(self, pid, started=None):
        return False

    def reap(self):
        pass

    def prune_workers(self):
        return 0

    def mark_checked(self, spawnid):
        pass

    def log_mtime(self, path):
        return None


class FakeSpawner:
    def __init__(self):
        self.spawned = []

    def spawn_worker(self, role):
        self.spawned.append(role)


class FakeConfig:
    def max_agents(self):
        return 4

    def max_boot_seconds(self):
        return 120

    def stall_seconds(self):
        return 1800

    def engine_root(self):
        return "/grid"

    def spin_cap(self):
        return 3



class TestTickWithMonitor(unittest.TestCase):
    def test_tick_runs_monitor_and_returns_merged(self):
        url = "https://github.com/x/y/pull/5"
        store = FakeStore()
        item = store.create_item("merge me", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="ready-merge", role="human", item=item)
        worktrees = FakeWorktrees()
        monitor = MonitorPrsUseCase(
            store, FakeGitHub(merged_prs={url}), worktrees, _FlowAdapter(_FLOW),
            trusted_authors=lambda: frozenset({"reviewer"}), review_bots=lambda: frozenset({"reviewer"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0,
            writes=InlinePrWrites(FakeGitHub(), time.monotonic), ci_clock=time.monotonic, ci_poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, ci_wall_clock=lambda: 10000.0, ci_views=AlwaysConfirmed(), complete=None,
        )

        result = make_tick(
            store, FakeWorkers(), FakeSpawner(), FakeConfig(), monitor=monitor
        ).execute(TickInput(now=1000.0))

        self.assertEqual(result.monitor.merged, [item])
        self.assertEqual(result.monitor.abandoned, [])

    def test_tick_runs_monitor_and_returns_abandoned(self):
        url = "https://github.com/x/y/pull/6"
        store = FakeStore()
        item = store.create_item("abandoned me", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        monitor = MonitorPrsUseCase(
            store, FakeGitHub(closed_prs={url}), worktrees, _FlowAdapter(_FLOW),
            trusted_authors=lambda: frozenset({"reviewer"}), review_bots=lambda: frozenset({"reviewer"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0,
            writes=InlinePrWrites(FakeGitHub(), time.monotonic), ci_clock=time.monotonic, ci_poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, ci_wall_clock=lambda: 10000.0, ci_views=AlwaysConfirmed(), complete=None,
        )

        result = make_tick(
            store, FakeWorkers(), FakeSpawner(), FakeConfig(), monitor=monitor
        ).execute(TickInput(now=1000.0))

        self.assertEqual(result.monitor.abandoned, [item])
        self.assertEqual(result.monitor.merged, [])

    def test_tick_without_monitor_has_empty_merged_and_abandoned(self):
        store = FakeStore()
        result = make_tick(store, FakeWorkers(), FakeSpawner(), FakeConfig()).execute(
            TickInput(now=1000.0)
        )
        self.assertEqual(result.monitor.merged, [])
        self.assertEqual(result.monitor.abandoned, [])
        self.assertEqual(result.monitor.reworked, [])


class TestMonitorPrsUseCaseComposesAllThreeJobs(unittest.TestCase):
    def test_execute_reflects_a_merge_a_feedback_dispatch_and_a_ci_resolution_in_one_call(self):
        flow = flow_from_metas(
            {
                "reviewer": {
                    "step": "ready-merge",
                    "routes": {"merged": "cleanup"},
                    "on_pr_merge": "merged",
                },
                "handle-feedback": {
                    "model": "sonnet",
                    "step": "handle-feedback",
                },
                "watcher": {
                    "model": "sonnet",
                    "step": "watch-pr",
                    "routes": {"changes": "build"},
                    "on_pr_feedback": "handle-feedback",
                },
                "poller": {
                    "engine": True,
                    "step": "poll-ci",
                    "routes": {"succeeded": "watch-ci", "failed": "watch-ci"},
                    "on_ci_success": "succeeded",
                    "on_ci_failure": "failed",
                },
                "review-features": {
                    "model": "sonnet",
                    "step": "watch-ci",
                },
            },
            disposition={"merged": "completed"},
        )
        store = FakeStore()

        merge_item = store.create_item("merge me", "a description")
        merge_url = "https://github.com/x/y/pull/500"
        plant_pr(store, merge_item, merge_url)
        store.create_step(stage="ready-merge", role="human", item=merge_item
        )

        feedback_item = store.create_item("in review", "a description")
        feedback_url = "https://github.com/x/y/pull/501"
        plant_pr(store, feedback_item, feedback_url)
        store.create_step(stage="watch-pr", role="agent", item=feedback_item
        )

        ci_item = store.create_item("ci pending", "a description")
        ci_url = "https://github.com/x/y/pull/502"
        ci_branch = "feat/ci-item"
        ci_root = "/repo/ci-item"
        plant_pr(store, ci_item, ci_url, branch=ci_branch)
        store.create_step(stage="poll-ci", role="engine", item=ci_item)

        comment = Comment(
            author="reviewer", body="please rename this", is_top_level=False,
            id="c1", created_at=1500.0,
        )
        gh = FakeGitHub(
            merged_prs={merge_url},
            push_time=1000.0,
            timed_comments=[(1500.0, comment)],
            check_runs_by_sha={
                (ci_url, "sha1"): (CheckRun(name="build", status="completed", conclusion="success"),)
            },
            head_shas={ci_url: "sha1"},
        )
        worktrees = FakeWorktrees()
        worktrees.paths[ci_item] = ci_root
        complete = CompleteStepUseCase(store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)

        uc = MonitorPrsUseCase(
            store, gh, worktrees, _FlowAdapter(flow), complete,
            trusted_authors=lambda: frozenset({"reviewer"}), review_bots=lambda: frozenset({"reviewer"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0,
            writes=InlinePrWrites(gh, time.monotonic), ci_clock=time.monotonic, ci_poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, ci_wall_clock=lambda: 10000.0, ci_views=AlwaysConfirmed(),
        )

        result = uc.execute()

        self.assertEqual(result.merged, [merge_item])
        self.assertEqual(result.reworked, [feedback_item])
        self.assertEqual(result.ci_resolved, [ci_item])


class TestTeardownRefusalRunLog(unittest.TestCase):
    URL = "https://github.com/x/y/pull/9"

    def _world(self):
        from lightcycle.application.services.worktree import WorktreeService
        from tests.support.fake_fs import FakeFs
        from tests.support.fake_git import FakeGit
        from tests.unit.test_close_item_teardown_guard import BRANCH, REPO, _Cfg

        git = FakeGit(branches={(REPO, BRANCH)}, ref="origin/main")
        store = FakeStore()
        item = store.create_item("refused", "a description")
        store.add_artifact(item, "repo", REPO)
        plant_pr(store, item, self.URL, branch=BRANCH)
        store.create_step(stage="ready-merge", role="human", item=item)
        worktrees = WorktreeService(store, git, fs=None, config=_Cfg(), flow=NoFlow())
        path = worktrees.path_for_run(store.open_runs_of(item)[0])
        git._registered = {path}
        git._uncommitted = {path: ["x.py"]}
        github = FakeGitHub(merged_prs={self.URL})
        monitor = MonitorPrsUseCase(
            store, github, worktrees, _FlowAdapter(_FLOW),
            trusted_authors=lambda: frozenset({"reviewer"}), review_bots=lambda: frozenset({"reviewer"}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0,
            writes=InlinePrWrites(github, time.monotonic), ci_clock=time.monotonic,
            ci_poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3,
            ci_wall_clock=lambda: 10000.0, ci_views=AlwaysConfirmed(), complete=None,
        )
        return store, item, monitor, FakeFs(), git

    def _lines(self, fs):
        raw = fs._files.get("logs/run.log", b"").decode("utf-8")
        return [line for line in raw.splitlines() if line]

    def test_refusal_appends_one_line_naming_the_item_and_a_second_tick_appends_none(self):
        store, item, monitor, fs, _ = self._world()
        tick = make_tick(
            store, FakeWorkers(), FakeSpawner(), FakeConfig(), monitor=monitor, worker_log=fs
        )

        tick.execute(TickInput(now=1000.0))
        tick.execute(TickInput(now=1060.0))

        lines = self._lines(fs)
        self.assertEqual(len(lines), 1)
        self.assertIn(item, lines[0])
        self.assertIn("refused", lines[0])


class TestScriptStageRefusalRunLog(unittest.TestCase):
    def test_both_sources_share_one_dedupe_so_neither_relogs_the_other(self):
        from tests.support.fake_fs import FakeFs
        from lightcycle.application.pool.script_stages import ScriptStagesResponse
        from lightcycle.application.pool.monitor_prs import MonitorPrsResponse

        class Monitor:
            def execute(self, sleeps=()):
                return MonitorPrsResponse(merged=[], refused=[("APP-1", "APP-1 refused: dirty")])

            def reset(self):
                return None

        class Gate:
            def execute(self, now, sleeps=()):
                return ScriptStagesResponse(refused=[("APP-2", "APP-2 refused: unmerged")])

            def reset(self):
                return None

        fs = FakeFs()
        tick = make_tick(
            FakeStore(), FakeWorkers(), FakeSpawner(), FakeConfig(),
            monitor=Monitor(), script_gate=Gate(), worker_log=fs)

        tick.execute(TickInput(now=1000.0))
        tick.execute(TickInput(now=1060.0))

        raw = fs._files.get("logs/run.log", b"").decode("utf-8")
        lines = [line for line in raw.splitlines() if line]
        self.assertEqual(len(lines), 2)
        self.assertIn("APP-1", lines[0])
        self.assertIn("APP-2", lines[1])


class TestOutOfOrderStackMerge(unittest.TestCase):
    _FLOW = flow_from_metas(
        {
            "watcher": {
                "model": "sonnet",
                "step": "watch-step",
                "routes": {"merged": "done-step", "stack-changed": "review-stack"},
                "on_pr_merge": "merged",
                "on_pr_stack_shape": "stack-changed",
            },
            "review-stack": {"step": "review-stack"},
        },
        disposition={"merged": "completed"},
    )

    def _rig(self, flow=None):
        from lightcycle.domain.pool import stack_shape
        from tests.support.stacked import STACK_URL, base_keys_for, build_stack

        store = FakeStore()
        item = store.create_item("stacked", "a description")
        layers = build_stack(3, states={3: "merged"})
        rid = plant_pr(store, item, layers[-1].url)
        store.set_stack(rid, STACK_URL)
        store.set_stack_seen(rid, stack_shape.encode(
            stack_shape.record_of(build_stack(3), base_keys_for(build_stack(3)), None)))
        step = store.create_step(stage="watch-step", role="agent", item=item)
        gh = FakeGitHub(stacks={STACK_URL: layers}, base_keys=base_keys_for(layers))
        worktrees = FakeWorktrees()
        flow = _FlowAdapter(flow or self._FLOW)
        complete = CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None)
        uc = MonitorPrsUseCase(
            store, gh, worktrees, flow, complete,
            trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset(), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "HLD", held_triage_timeout=lambda: 0,
            writes=InlinePrWrites(gh, time.monotonic), ci_clock=time.monotonic,
            ci_poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600,
            ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60,
            ci_unconfirmed_note_polls=lambda: 3, ci_wall_clock=lambda: 10000.0,
            ci_views=AlwaysConfirmed(),
        )
        return store, item, step, worktrees, uc

    def test_an_out_of_order_stack_merge_fires_the_shape_route_and_closes_nothing(self):
        store, item, step, worktrees, uc = self._rig()

        result = uc.execute()

        self.assertEqual(result.shape_changed, [item])
        self.assertEqual(result.merged, [])
        node = store.get_node(step)
        self.assertEqual(node.state, "done")
        self.assertEqual(node.outcome, "stack-changed")
        self.assertEqual(getattr(worktrees, "released", []), [])
        parked = [
            n for n in store.children(item) if n.stage == "review-stack"
        ]
        self.assertIn(
            "merged while a layer below it is still open", parked[0].park.reason)

    def test_the_stack_shape_detector_runs_before_merge_resolution(self):
        store, item, step, worktrees, uc = self._rig()
        order = []
        uc._detect_stack_shape.execute = lambda: (
            order.append("shape"), type("R", (), {"shape_changed": []})())[1]
        uc._resolve.execute = lambda: (
            order.append("resolve"),
            type("R", (), {"merged": [], "abandoned": [], "refused": []})())[1]

        uc.execute()

        self.assertEqual(order[:2], ["shape", "resolve"])



    def test_closing_every_layer_between_ticks_abandons_the_item_and_fires_no_shape_route(self):
        from tests.support.stacked import STACK_URL, build_stack, layer_url

        abandoning = flow_from_metas(
            {
                "watcher": {
                    "model": "sonnet",
                    "step": "watch-step",
                    "routes": {"merged": "done-step", "stack-changed": "review-stack",
                               "abandoned": "done-step"},
                    "on_pr_merge": "merged",
                    "on_pr_close": "abandoned",
                    "on_pr_stack_shape": "stack-changed",
                },
                "review-stack": {"step": "review-stack"},
            },
            disposition={"merged": "completed", "abandoned": "abandoned"},
        )
        store, item, step, worktrees, uc = self._rig(flow=abandoning)
        uc._github.script_stack(
            STACK_URL, build_stack(3, states={1: "closed", 2: "closed", 3: "closed"}))
        uc._github._closed.add(layer_url(3))

        result = uc.execute()

        self.assertEqual(result.abandoned, [item])
        self.assertEqual(result.shape_changed, [])
        self.assertEqual(store.get_node(item).disposition, "abandoned")
