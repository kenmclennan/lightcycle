import time
import unittest
from tests.support.null_collaborators import NoopWorktrees

from lightcycle.application.flow.complete_step import CompleteInput, CompleteStepUseCase
from lightcycle.application.pool.pr_snapshot import PrSnapshot
from lightcycle.application.pool.resolve_ci import ResolveCiUseCase
from lightcycle.domain.work import State
from lightcycle.ports.github import CheckAnnotation, CheckRun, NotYetRead, ReadFailure
from tests.support.fake_view_freshness import AlwaysConfirmed, NeverConfirmed
from tests.support.fake_fs import flow_from_metas
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore


def plant_pr(store, item, url, phase=None, branch=None):
    current = store.current_pass(item) or store.get_pass(store.open_pass(item))
    rid = store.open_run(item, current.id, phase)
    store.set_branch(rid, branch)
    store.set_pr(rid, url)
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


_URL = "https://github.com/x/y/pull/90"
_BRANCH = "feat/thing"

_FLOW = flow_from_metas({
    "poller": {
        "engine": True,
        "step": "poll-ci",
        "routes": {"succeeded": "watch-ci", "failed": "watch-ci"},
        "on_ci_success": "succeeded",
        "on_ci_failure": "failed",
    },
    "watcher": {
        "model": "sonnet",
        "step": "watch-ci",
    },
})

_NO_HOOKS_FLOW = flow_from_metas({
    "poller": {
        "engine": True,
        "step": "poll-ci",
        "routes": {"succeeded": "watch-ci"},
    },
    "watcher": {
        "model": "sonnet",
        "step": "watch-ci",
    },
})


class TestResolveCiJudgedSha(unittest.TestCase):
    def _judged(self, conclusion, checks_sha="sha1"):
        store = FakeStore()
        item = store.create_item("building a thing", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)

        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status=conclusion[0], conclusion=conclusion[1]),)
        })
        flow = _FlowAdapter(_FLOW)
        ResolveCiUseCase(store, gh, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None), clock=time.monotonic, poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset()).execute()
        return [a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"]

    def test_success_writes_the_judged_sha(self):
        self.assertEqual(self._judged(("completed", "success")), ["sha1"])

    def test_failure_writes_the_judged_sha(self):
        self.assertEqual(self._judged(("completed", "failure")), ["sha1"])

    def test_pending_writes_nothing(self):
        self.assertEqual(self._judged(("in_progress", None)), [])


class _SequencedGitHub(FakeGitHub):
    def __init__(self, shas, **kw):
        super().__init__(**kw)
        self._sequence = list(shas)

    def head_sha(self, pr):
        return self._sequence.pop(0) if self._sequence else NotYetRead()


_FAIL_URL = "https://github.com/x/y/actions/runs/7/job/8"


def _failing(sha, url=_FAIL_URL):
    return {(_URL, sha): (CheckRun(name="build", status="completed", conclusion="failure", url=url),)}


class TestResolveCiConfirmsHeadBeforeFailed(unittest.TestCase):
    def _setup(self, github):
        store = FakeStore()
        item = store.create_item("building a thing", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)

        flow = _FlowAdapter(_FLOW)
        uc = ResolveCiUseCase(store, github, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None), clock=time.monotonic, poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        return store, item, step, uc

    def _judged(self, store, step):
        return [a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"]

    def test_unchanged_head_completes_failed_and_names_sha_check_url_and_pr(self):
        store, item, step, uc = self._setup(_SequencedGitHub(["sha1", "sha1"], check_runs_by_sha=_failing("sha1")))

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertEqual(self._judged(store, step), ["sha1"])
        self.assertEqual(node.report, "CI failed on sha1: check 'build' %s, PR %s." % (_FAIL_URL, _URL))

    def test_moved_head_routes_nothing_then_repoll_reaches_the_new_head(self):
        passing = {(_URL, "sha2"): (CheckRun(name="build", status="completed", conclusion="success"),)}
        store, item, step, uc = self._setup(_SequencedGitHub(
            ["sha1", "sha2", "sha2", "sha2"], check_runs_by_sha={**_failing("sha1"), **passing},
        ))

        first = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(first.ci_resolved, [])
        self.assertEqual(self._judged(store, step), [])
        self.assertEqual([c for c in store.children(item) if c.stage == "watch-ci"], [])

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_unreadable_confirm_read_routes_nothing(self):
        store, item, step, uc = self._setup(_SequencedGitHub(["sha1", None], check_runs_by_sha=_failing("sha1")))

        result = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(result.ci_resolved, [])
        self.assertEqual(self._judged(store, step), [])

    def test_moved_then_settled_head_fails_naming_the_new_sha(self):
        store, item, step, uc = self._setup(_SequencedGitHub(
            ["sha1", "sha2", "sha2", "sha2"],
            check_runs_by_sha={**_failing("sha1"), **_failing("sha2")},
        ))

        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("sha2", node.report)
        self.assertNotIn("sha1", node.report)

    def test_empty_url_leaves_no_stray_space(self):
        store, item, step, uc = self._setup(_SequencedGitHub(["sha1", "sha1"], check_runs_by_sha=_failing("sha1", url="")))

        uc.execute()

        self.assertEqual(store.get_node(step).report, "CI failed on sha1: check 'build', PR %s." % _URL)

    def test_success_on_a_moved_head_is_unchanged(self):
        gh = _SequencedGitHub(["sha1", "sha2"], check_runs_by_sha={(_URL, "sha1"): (CheckRun(name="build", status="completed", conclusion="success"),)})
        store, item, step, uc = self._setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")


class TestResolveCiUseCase(unittest.TestCase):
    def _setup(self, github, flow=_FLOW):
        store = FakeStore()
        item = store.create_item("building a thing", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)

        complete = CompleteStepUseCase(store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)
        uc = ResolveCiUseCase(store, github, _FlowAdapter(flow), complete, clock=time.monotonic, poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        return store, item, step, uc

    def test_ci_still_pending_does_not_complete(self):
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status="in_progress", conclusion=None),)
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(result.ci_resolved, [])

    def test_check_runs_read_failure_never_advances(self):
        gh = FakeGitHub(head_shas={_URL: "sha1"}, failing_calls={"check_runs"})
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(result.ci_resolved, [])

    def test_ci_succeeded_completes_with_the_declared_outcome(self):
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status="completed", conclusion="success"),)
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.state, State.DONE)
        self.assertEqual(node.outcome, "succeeded")
        self.assertEqual(result.ci_resolved, [item])

    def test_ci_failed_completes_with_the_declared_outcome_and_names_the_check(self):
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status="completed", conclusion="failure"),)
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.state, State.DONE)
        self.assertEqual(node.outcome, "failed")
        next_step = next(c for c in store.children(item) if c.stage == "watch-ci")
        self.assertIn("build", node.report or "")
        self.assertEqual(next_step.previous_step, step)
        self.assertEqual(result.ci_resolved, [item])

    def test_a_cancelled_check_parks_with_the_run_url_and_is_not_a_ci_failure(self):
        run_url = "https://github.com/x/y/actions/runs/9/job/3"
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (
                CheckRun(name="build", status="completed", conclusion="cancelled", url=run_url),
            )
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        node = store.get_node(step)
        self.assertEqual((node.state, node.role), (State.WAITING, "human"))
        self.assertIn(run_url, node.park.reason)
        self.assertIn("build", node.park.reason)
        self.assertIn("Rerun the cancelled job", node.park.needs)
        self.assertIn("records no job time limit", node.park.reason)
        self.assertIsNone(node.outcome)
        self.assertEqual(result.ci_resolved, [])
        self.assertFalse([c for c in store.children(item) if c.stage == "watch-ci"])
        self.assertEqual([a for a in store.item_artifacts(step) if a.type == "ci-judged-sha"], [])

    def _assert_failed_cancel_closes_naming(self, annotation, reason):
        run_url = "https://github.com/x/y/actions/runs/9/job/3"
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (
                CheckRun(
                    name="build", status="completed", conclusion="cancelled", url=run_url,
                    annotations=(annotation,)),
            )
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        node = store.get_node(step)
        self.assertEqual((node.state, node.outcome), (State.DONE, "failed"))
        self.assertTrue([c for c in store.children(item) if c.stage == "watch-ci"])
        judged = [a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"]
        self.assertEqual(judged, ["sha1"])
        self.assertTrue(node.report.startswith("CI failed on sha1:"), node.report)
        self.assertIn("check 'build' %s (%s)" % (run_url, reason), node.report)
        self.assertEqual(result.ci_resolved, [item])

    def test_a_cancel_at_the_job_time_limit_closes_failed_naming_why(self):
        self._assert_failed_cancel_closes_naming(
            CheckAnnotation(
                "failure", ".github", "The job has exceeded the maximum execution time of 30m0s"),
            "cancelled at its job time limit")

    def test_a_cancel_after_reported_failures_closes_failed_naming_why(self):
        self._assert_failed_cancel_closes_naming(
            CheckAnnotation("failure", "tests/app.test.ts", ""),
            "cancelled after reporting failures")

    def test_stage_with_no_ci_hooks_declared_is_skipped(self):
        gh = FakeGitHub(head_shas={_URL: "sha1"}, check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status="completed", conclusion="success"),)
        })
        store, item, step, uc = self._setup(gh, flow=_NO_HOOKS_FLOW)

        result = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(result.ci_resolved, [])

    def test_unreadable_head_never_advances(self):
        gh = FakeGitHub(check_runs_by_sha={
            (_URL, "sha1"): (CheckRun(name="build", status="completed", conclusion="success"),)
        })
        store, item, step, uc = self._setup(gh)

        result = uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual(result.ci_resolved, [])


if __name__ == "__main__":
    unittest.main()


class _ScriptedGitHub(FakeGitHub):
    def __init__(self, head, checks):
        super().__init__()
        self.head = head
        self.checks = checks

    def head_sha(self, pr):
        return self.head

    def check_runs(self, pr, sha):
        return self.checks


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


_GREEN = (CheckRun(name="build", status="completed", conclusion="success"),)


class TestCiUnreadDiagnostics(unittest.TestCase):
    def _setup(self, github):
        store = FakeStore()
        item = store.create_item("building a thing", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)
        flow = _FlowAdapter(_FLOW)
        clock = _Clock()
        uc = ResolveCiUseCase(
            store, github, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None),
            clock=clock, poll_seconds=lambda: 60,
            ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        return store, item, step, uc, clock

    def _run(self, uc, clock, at):
        clock.now = at
        return [(u.step, u.reason, u.detail) for u in uc.execute().ci_unread]

    def test_an_unpolled_snapshot_logs_head_not_yet_read_once_past_the_interval(self):
        snapshot = PrSnapshot(FakeGitHub())
        _, _, step, uc, clock = self._setup(snapshot)

        self.assertEqual(self._run(uc, clock, 0.0), [])
        self.assertEqual(self._run(uc, clock, 60.0), [])
        self.assertEqual(
            self._run(uc, clock, 65.0), [(step, "head-not-yet-read", "no snapshot yet")])
        self.assertEqual(self._run(uc, clock, 70.0), [])
        self.assertEqual(self._run(uc, clock, 600.0), [])

    def test_a_completed_check_with_no_conclusion_is_held_pending_and_noted_once(self):
        odd = (CheckRun(name="build", status="completed", conclusion=None),)
        github = _ScriptedGitHub("sha1", odd)
        store, _, step, uc, clock = self._setup(github)

        self._run(uc, clock, 0.0)
        self._run(uc, clock, 10.0)

        node = store.get_node(step)
        self.assertEqual((node.notes or "").count("completed with no conclusion"), 1)
        self.assertNotEqual(node.state, State.DONE)

    def test_a_published_view_without_checks_logs_checks_not_yet_read(self):
        github = _ScriptedGitHub("sha1", NotYetRead())
        _, _, step, uc, clock = self._setup(github)

        self._run(uc, clock, 0.0)

        self.assertEqual(
            self._run(uc, clock, 61.0), [(step, "checks-not-yet-read", "no snapshot yet")])

    def test_a_head_read_failure_logs_head_read_failed_with_the_stderr(self):
        github = _ScriptedGitHub(ReadFailure(1, "boom"), _GREEN)
        _, _, step, uc, clock = self._setup(github)

        self._run(uc, clock, 0.0)

        self.assertEqual(self._run(uc, clock, 61.0), [(step, "head-read-failed", "boom")])

    def test_a_checks_read_failure_logs_checks_read_failed_with_the_stderr(self):
        github = _ScriptedGitHub("sha1", ReadFailure(1, "boom"))
        _, _, step, uc, clock = self._setup(github)

        self._run(uc, clock, 0.0)

        self.assertEqual(self._run(uc, clock, 61.0), [(step, "checks-read-failed", "boom")])

    def test_each_change_of_reason_logs_one_line(self):
        github = _ScriptedGitHub("sha1", NotYetRead())
        _, _, step, uc, clock = self._setup(github)
        lines = []

        self._run(uc, clock, 0.0)
        lines += self._run(uc, clock, 61.0)
        github.checks = ReadFailure(1, "boom")
        lines += self._run(uc, clock, 66.0)
        lines += self._run(uc, clock, 71.0)
        github.checks = NotYetRead()
        lines += self._run(uc, clock, 76.0)

        self.assertEqual(
            [reason for _, reason, _ in lines],
            ["checks-not-yet-read", "checks-read-failed", "checks-not-yet-read"])

    def test_a_step_that_recovers_and_fails_again_starts_a_new_episode(self):
        github = _ScriptedGitHub("sha1", NotYetRead())
        _, _, step, uc, clock = self._setup(github)

        self._run(uc, clock, 0.0)
        self.assertEqual(len(self._run(uc, clock, 61.0)), 1)
        github.checks = (CheckRun(name="build", status="in_progress", conclusion=None),)
        self.assertEqual(self._run(uc, clock, 66.0), [])
        github.checks = NotYetRead()
        self.assertEqual(self._run(uc, clock, 71.0), [])
        self.assertEqual(self._run(uc, clock, 131.0), [])
        self.assertEqual(
            self._run(uc, clock, 132.0), [(step, "checks-not-yet-read", "no snapshot yet")])

    def test_only_the_unreadable_step_is_reported_and_the_readable_one_still_resolves(self):
        store = FakeStore()
        flow = _FlowAdapter(_FLOW)
        clock = _Clock()
        stuck_item = store.create_item("stuck", "a description")
        plant_pr(store, stuck_item, "https://github.com/acme/widget/pull/9", branch="feat/stuck")
        stuck = store.create_step(stage="poll-ci", role="engine", item=stuck_item)
        ok_item = store.create_item("fine", "a description")
        plant_pr(store, ok_item, _URL, branch=_BRANCH)
        fine = store.create_step(stage="poll-ci", role="engine", item=ok_item)

        class _Split(_ScriptedGitHub):
            def head_sha(self, pr):
                return NotYetRead() if pr.endswith("/9") else "sha1"

        split = _Split("sha1", _GREEN)
        uc = ResolveCiUseCase(
            store, split, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None),
            clock=clock, poll_seconds=lambda: 60,
            ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        clock.now = 0.0
        first = uc.execute()
        clock.now = 61.0
        second = uc.execute()

        self.assertEqual(first.ci_resolved, [ok_item])
        self.assertEqual(store.get_node(fine).state, State.DONE)
        self.assertEqual([u.step for u in second.ci_unread], [stuck])


def _ci_setup(github):
    store = FakeStore()
    item = store.create_item("building a thing", "a description")
    plant_pr(store, item, _URL, branch=_BRANCH)
    step = store.create_step(stage="poll-ci", role="engine", item=item)
    flow = _FlowAdapter(_FLOW)
    uc = ResolveCiUseCase(
        store, github, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None),
        clock=time.monotonic, poll_seconds=lambda: 60,
        ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset(),
    )
    return store, item, step, uc


def _gh(runs, required=None, failing=(), **kw):
    by_base = {"acme/widget@main": required} if required is not None else None
    return FakeGitHub(
        head_shas={_URL: "sha1"}, check_runs_by_sha={(_URL, "sha1"): tuple(runs)},
        required_by_base=by_base, failing_calls=failing, **kw,
    )


def _ok(name):
    return CheckRun(name=name, status="completed", conclusion="success")


def _hung(name, started_at, url=""):
    return CheckRun(name=name, status="in_progress", conclusion=None, url=url, started_at=started_at)


class TestRequiredChecksAndCeiling(unittest.TestCase):
    def test_required_green_with_a_non_required_in_progress_succeeds(self):
        gh = _gh([_ok("build"), _ok("test"), _hung("codacy", 9900.0)], required={"build", "test"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "succeeded")
        self.assertEqual([a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"], ["sha1"])

    def test_required_in_progress_under_ceiling_keeps_waiting(self):
        gh = _gh([_hung("build", 9900.0), _ok("test")], required={"build", "test"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_check_exactly_at_the_ceiling_keeps_waiting(self):
        gh = _gh([_hung("build", 6400.0)], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_the_timeout_note_reports_awake_elapsed(self):
        gh = _gh([_hung("build", 1000.0, url="http://x/1")], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute(((1500.0, 5000.0),))

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("5500s", node.report)
        self.assertNotIn("9000s", node.report)

    def test_a_sleep_keeps_a_wall_clock_overdue_check_waiting(self):
        gh = _gh([_hung("build", 1000.0)], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute(((1000.0, 9000.0),))

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_check_past_the_ceiling_fails_naming_check_and_ceiling(self):
        gh = _gh([_hung("build", 6399.0, url="http://x/1")], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("check 'build' http://x/1", node.report)
        self.assertIn("3601s", node.report)
        self.assertIn("ceiling of 3600s", node.report)
        self.assertEqual([a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"], ["sha1"])

    def test_timeout_note_names_the_waiting_check_by_its_own_workflow(self):
        done = CheckRun(name="test (3.13)", status="completed", conclusion="success", workflow="scanner-python")
        hung = CheckRun(name="test (3.13)", status="waiting", conclusion=None, started_at=6399.0, workflow="scanner-kotlin")
        store, item, step, uc = _ci_setup(_gh([done, hung]))

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("check 'scanner-kotlin / test (3.13)'", node.report)
        self.assertNotIn("scanner-python", node.report)

    def test_a_failure_beside_a_running_required_check_keeps_waiting_then_names_both(self):
        failed = CheckRun(name="build", status="completed", conclusion="failure", url="http://x/1")
        gh = _gh([failed, _hung("test", 9900.0)], required={"build", "test"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual([a for a in store.item_artifacts(step) if a.type == "ci-judged-sha"], [])

        gh._check_runs_by_sha[(_URL, "sha1")] = (
            failed, CheckRun(name="test", status="completed", conclusion="failure", url="http://x/2"))
        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertEqual(
            node.report,
            "CI failed on sha1: check 'build' http://x/1, check 'test' http://x/2, "
            "PR https://github.com/x/y/pull/90.")

    def test_a_failure_beside_a_running_check_that_passes_names_only_the_failure(self):
        failed = CheckRun(name="build", status="completed", conclusion="failure", url="http://x/1")
        gh = _gh([failed, _hung("test", 9900.0)], required={"build", "test"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

        gh._check_runs_by_sha[(_URL, "sha1")] = (failed, _ok("test"))
        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertEqual(
            node.report, "CI failed on sha1: check 'build' http://x/1, PR https://github.com/x/y/pull/90.")

    def test_failure_note_names_the_failing_check_by_workflow(self):
        bad = CheckRun(name="test", status="completed", conclusion="failure", workflow="sensors")
        store, item, step, uc = _ci_setup(_gh([bad]))

        uc.execute()

        self.assertIn("check 'sensors / test'", store.get_node(step).report)

    def test_a_failed_check_beside_a_queued_one_fails_naming_the_failed_check(self):
        bad = CheckRun(name="lint", status="completed", conclusion="failure", workflow="ruff")
        queued = CheckRun(name="test", status="queued", conclusion=None, started_at=9999.0, workflow="macos")
        store, item, step, uc = _ci_setup(_gh([queued, bad]))

        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("check 'ruff / lint'", node.report)
        self.assertNotIn("macos", node.report)

    def test_cancelled_park_names_the_check_by_workflow(self):
        cancelled = CheckRun(name="test", status="completed", conclusion="cancelled", workflow="sensors")
        store, item, step, uc = _ci_setup(_gh([cancelled]))

        uc.execute()

        self.assertIn("sensors / test", store.get_node(step).park.reason)

    def test_completed_with_no_conclusion_condition_names_the_check_by_workflow(self):
        odd = CheckRun(name="test", status="completed", conclusion=None, workflow="sensors")
        store, item, step, uc = _ci_setup(_gh([odd]))

        uc.execute()

        self.assertIn("check 'sensors / test'", store.get_node(step).notes or "")

    def test_required_set_with_one_absent_keeps_waiting(self):
        gh = _gh([_ok("a")], required={"a", "b"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_required_set_all_reported_green_succeeds(self):
        gh = _gh([_ok("a"), _ok("b")], required={"a", "b"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_required_check_absent_past_the_ceiling_times_out_naming_it(self):
        gh = _gh([_ok("b")], required={"a", "b"})
        store, item, step, uc = _ci_setup(gh)
        clock = [10000.0]
        uc._wall_clock = lambda: clock[0]

        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        clock[0] = 13600.0
        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        clock[0] = 13601.0
        uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.outcome, "failed")
        self.assertIn("required check 'a' never appeared", node.report)
        self.assertIn("ceiling of 3600s", node.report)

    def test_no_required_set_keeps_today_rule_under_ceiling(self):
        gh = _gh([_hung("codacy", 9900.0)])
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_no_required_set_green_succeeds(self):
        store, item, step, uc = _ci_setup(_gh([_ok("build")]))

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_no_required_set_hung_over_ceiling_times_out(self):
        store, item, step, uc = _ci_setup(_gh([_hung("codacy", 1000.0)]))

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "failed")
        self.assertIn("codacy", store.get_node(step).report)

    def test_failing_non_required_check_is_not_named(self):
        gh = _gh([_ok("build"), CheckRun("codacy", "completed", "failure")], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_failed_required_check_is_named(self):
        gh = _gh([CheckRun("build", "completed", "failure"), _ok("codacy")], required={"build"})
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertIn("check 'build'", store.get_node(step).report)

    def test_timeout_skips_when_head_moved(self):
        class _Moving(FakeGitHub):
            def __init__(self, **kw):
                super().__init__(**kw)
                self._n = 0

            def head_sha(self, pr):
                self._n += 1
                return "sha1" if self._n == 1 else "sha2"

        gh = _Moving(
            head_shas={_URL: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (_hung("build", 1000.0),)},
        )
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_constructor_fails_naming_a_missing_ceiling(self):
        def _missing():
            raise ValueError("ci-check-ceiling-seconds")

        with self.assertRaises(ValueError):
            ResolveCiUseCase(
                FakeStore(), FakeGitHub(), None, None, clock=time.monotonic, poll_seconds=lambda: 60,
                ci_ceiling_seconds=_missing, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 0.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset(),
            )


class _ConfirmsOnly:
    def __init__(self, confirmed):
        self._confirmed = confirmed

    def poll_epoch(self):
        return 0

    def confirmed_after(self, pr, epoch):
        return pr in self._confirmed

    def hold_prs(self, prs):
        return None


class TestViewConfirmationHold(unittest.TestCase):
    def _uc(self, store, github, views, clock, note_polls=3):
        flow = _FlowAdapter(_FLOW)
        return ResolveCiUseCase(
            store, github, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None), clock=clock,
            poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: note_polls,
            wall_clock=lambda: 10000.0, views=views, trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())

    def test_an_unconfirmed_view_holds_the_step_and_judges_nothing(self):
        store, item, step, _ = _ci_setup(_gh([_ok("build")]))
        uc = self._uc(store, _gh([_ok("build")]), NeverConfirmed(), time.monotonic)

        response = uc.execute()

        self.assertEqual(response.ci_resolved, [])
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        self.assertEqual([a for a in store.item_artifacts(step) if a.type == "ci-judged-sha"], [])

    def test_a_confirmed_view_is_judged_as_before(self):
        store, item, step, _ = _ci_setup(_gh([_ok("build")]))
        uc = self._uc(store, _gh([_ok("build")]), AlwaysConfirmed(), time.monotonic)

        uc.execute()

        self.assertEqual(store.get_node(step).state, State.DONE)

    def test_a_step_unconfirmed_past_the_interval_logs_view_not_confirmed_once(self):
        clock = _Clock()
        store, item, step, _ = _ci_setup(_gh([_ok("build")]))
        uc = self._uc(store, _gh([_ok("build")]), NeverConfirmed(), clock)

        clock.now = 0.0
        first = uc.execute()
        clock.now = 61.0
        second = uc.execute()
        clock.now = 70.0
        third = uc.execute()

        self.assertEqual(first.ci_unread, [])
        self.assertEqual([(u.step, u.reason) for u in second.ci_unread], [(step, "view-not-confirmed")])
        self.assertEqual(third.ci_unread, [])
        self.assertEqual(store.get_node(step).state, State.QUEUED)

    def test_only_the_step_on_the_confirmed_pr_completes(self):
        other = "https://github.com/acme/widget/pull/9"
        store = FakeStore()
        item_a = store.create_item("a", "d")
        item_b = store.create_item("b", "d")
        plant_pr(store, item_a, _URL, branch=_BRANCH)
        plant_pr(store, item_b, other, branch="feat/other")
        step_a = store.create_step(stage="poll-ci", role="engine", item=item_a)
        step_b = store.create_step(stage="poll-ci", role="engine", item=item_b)
        github = FakeGitHub(
            head_shas={_URL: "sha1", other: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (_ok("build"),), (other, "sha1"): (_ok("build"),)})
        clock = _Clock()
        uc = self._uc(store, github, _ConfirmsOnly({_URL}), clock)

        clock.now = 0.0
        uc.execute()
        clock.now = 61.0
        response = uc.execute()

        self.assertEqual(store.get_node(step_a).state, State.DONE)
        self.assertEqual(store.get_node(step_b).state, State.QUEUED)
        self.assertEqual([(u.step, u.reason) for u in response.ci_unread], [(step_b, "view-not-confirmed")])


class _RecordingConfirmsOnly(_ConfirmsOnly):
    def __init__(self, confirmed):
        super().__init__(confirmed)
        self.held = []

    def hold_prs(self, prs):
        self.held.append(set(prs))


def _condition_notes(store, step):
    return [line for line in (store.get_node(step).notes or "").splitlines() if "ci-unconfirmed-note-polls" in line]


class TestUnconfirmedNote(unittest.TestCase):
    def _run(self, note_polls, times):
        clock = _Clock()
        store, item, step, _ = _ci_setup(_gh([_ok("build")]))
        uc = TestViewConfirmationHold()._uc(store, _gh([_ok("build")]), NeverConfirmed(), clock, note_polls)
        counts = []
        for t in times:
            clock.now = t
            uc.execute()
            counts.append(len(_condition_notes(store, step)))
        return store, step, counts

    def test_a_note_appears_past_three_poll_intervals_and_repeats_every_three(self):
        store, step, counts = self._run(3, [0.0, 179.0, 181.0, 200.0, 361.0, 362.0])

        self.assertEqual([0, 0, 1, 1, 1, 1], counts)
        self.assertIn("no poll has confirmed it for more than 3 poll intervals", store.get_node(step).notes)
        self.assertIn("x2", store.get_node(step).notes)

    def test_the_bound_is_read_from_the_callable(self):
        _, _, counts = self._run(1, [0.0, 59.0, 61.0])

        self.assertEqual([0, 0, 1], counts)

    def test_only_the_unconfirmed_step_is_noted_and_both_prs_are_held(self):
        other = "https://github.com/acme/widget/pull/9"
        store = FakeStore()
        item_a = store.create_item("a", "d")
        item_b = store.create_item("b", "d")
        plant_pr(store, item_a, _URL, branch=_BRANCH)
        plant_pr(store, item_b, other, branch="feat/other")
        step_a = store.create_step(stage="poll-ci", role="engine", item=item_a)
        step_b = store.create_step(stage="poll-ci", role="engine", item=item_b)
        github = FakeGitHub(
            head_shas={_URL: "sha1", other: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (_ok("build"),), (other, "sha1"): (_ok("build"),)})
        views = _RecordingConfirmsOnly({_URL})
        clock = _Clock()
        uc = TestViewConfirmationHold()._uc(store, github, views, clock)

        for t in (0.0, 181.0):
            clock.now = t
            uc.execute()

        self.assertEqual(_condition_notes(store, step_a), [])
        self.assertEqual(len(_condition_notes(store, step_b)), 1)
        self.assertEqual(views.held, [{_URL, other}, {other}])


class _Log:
    def append_run_log(self, text):
        pass


class TestHeldPrResolvesWithinOnePoll(unittest.TestCase):
    def test_a_step_whose_pr_no_reader_touches_resolves_after_one_poll(self):
        from lightcycle.application.pool.pr_poll import PrPoll
        from lightcycle.application.pool.pr_writes import PrWrites

        other = "https://github.com/acme/widget/pull/9"
        store = FakeStore()
        item_a = store.create_item("a", "d")
        item_b = store.create_item("b", "d")
        plant_pr(store, item_a, other, branch="feat/other")
        plant_pr(store, item_b, _URL, branch=_BRANCH)
        store.create_step(stage="poll-ci", role="engine", item=item_a)
        step_b = store.create_step(stage="poll-ci", role="engine", item=item_b)
        github = FakeGitHub(
            updated_ats={_URL: 1.0, other: 1.0},
            head_shas={_URL: "sha1", other: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (_ok("build"),), (other, "sha1"): (_ok("build"),)})
        snapshot = PrSnapshot(github)
        poll = PrPoll(github, snapshot, PrWrites(time.monotonic), _Log())
        uc = TestViewConfirmationHold()._uc(store, snapshot, snapshot, time.monotonic)

        for now in (0.0, 60.0, 120.0):
            uc.execute()
            poll.run(snapshot.take_wanted(), now, 10)
        uc.execute()

        self.assertEqual(store.get_node(step_b).state, State.DONE)


class _ClosesStepOnCheckRead(FakeGitHub):
    def __init__(self, close, **kw):
        super().__init__(**kw)
        self._close = close

    def check_runs(self, pr, sha):
        self._close()
        return super().check_runs(pr, sha)


class TestResolveCiSkipsAStepAnotherPathClosed(unittest.TestCase):
    def test_a_step_closed_during_the_checks_read_is_not_closed_again(self):
        store = FakeStore()
        item = store.create_item("building a thing", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)
        flow = _FlowAdapter(_FLOW)
        complete = CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None)
        real = complete.execute
        calls = []
        closes = []

        def close_elsewhere():
            if not closes:
                closes.append(real(CompleteInput(step=step, outcome="succeeded")))

        gh = _ClosesStepOnCheckRead(
            close_elsewhere, head_shas={_URL: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (
                CheckRun(name="build", status="completed", conclusion="success"),)})
        complete.execute = lambda i: calls.append(i) or real(i)
        uc = ResolveCiUseCase(
            store, gh, flow, complete, clock=time.monotonic, poll_seconds=lambda: 60,
            ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600,
            ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3,
            wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())

        result = uc.execute()

        self.assertEqual(calls, [])
        self.assertEqual(result.ci_resolved, [])
        successors = [c for c in store.children(item) if c.previous_step == step]
        self.assertEqual(len(successors), 1)


class TestResolveCiHeadLagsBranch(unittest.TestCase):
    OLD = "1e0f3f52"
    NEW = "df95de90"

    def _rig(self, window=lambda: 600, github=None):
        store = FakeStore()
        item = store.create_item("lagging", "a description")
        plant_pr(store, item, _URL, branch=_BRANCH)
        step = store.create_step(stage="poll-ci", role="engine", item=item)
        github = github or FakeGitHub(
            lagging_prs={_URL}, head_shas={_URL: self.OLD}, branch_shas={_URL: self.NEW},
            check_runs_by_sha={
                (_URL, self.OLD): (CheckRun(name="build", status="completed", conclusion="failure"),),
                (_URL, self.NEW): (),
            })
        flow = _FlowAdapter(_FLOW)
        clock = _Clock()
        uc = ResolveCiUseCase(
            store, github, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None),
            clock=clock, poll_seconds=lambda: 60, ci_ceiling_seconds=lambda: 3600,
            ci_start_window_seconds=window, ci_no_workflows_wait_seconds=lambda: 60,
            ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0,
            views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        return store, step, github, clock, uc

    def _judged(self, store, step):
        return [a.value for a in store.item_artifacts(step) if a.type == "ci-judged-sha"]

    def test_rec_480_sequence_waits_then_judges_the_new_commit(self):
        store, step, github, clock, uc = self._rig()
        self.assertTrue(any(
            c.conclusion == "failure" for c in github.check_runs(_URL, self.OLD)))

        first = uc.execute()

        self.assertEqual(first.ci_resolved, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(self._judged(store, step), [])
        self.assertEqual([n for n in store.all_nodes() if n.type == "step" and n.stage == "watch-ci"], [])

        github._check_runs_by_sha[(_URL, self.NEW)] = (
            CheckRun(name="build", status="completed", conclusion="success"),)
        github.end_lag(_URL, self.NEW)
        second = uc.execute()

        node = store.get_node(step)
        self.assertEqual(node.state, State.DONE)
        self.assertEqual(node.outcome, "succeeded")
        self.assertIn(self.NEW, node.report)
        self.assertEqual(second.ci_resolved, [node.item])

    def test_the_lag_is_noted_once_on_the_step(self):
        store, step, _, _, uc = self._rig()

        uc.execute()
        uc.execute()

        notes = store.get_node(step).notes or ""
        self.assertEqual(notes.count("holding CI"), 1)
        self.assertIn(self.OLD, notes)
        self.assertIn(self.NEW, notes)

    def test_a_lag_past_the_window_parks_once_naming_both_shas(self):
        store, step, _, clock, uc = self._rig()

        uc.execute()
        clock.now = 601
        uc.execute()

        node = store.get_node(step)
        self.assertEqual((node.state, node.role), (State.WAITING, "human"))
        self.assertIn(self.OLD, node.park.reason)
        self.assertIn(self.NEW, node.park.reason)
        reason = node.park.reason
        clock.now = 2000
        uc.execute()
        self.assertEqual(store.get_node(step).park.reason, reason)

    def test_a_disabled_window_waits_without_parking(self):
        store, step, _, clock, uc = self._rig(window=lambda: None)

        uc.execute()
        clock.now = 100000
        uc.execute()

        node = store.get_node(step)
        self.assertNotEqual(node.state, State.WAITING)
        self.assertEqual(node.role, "engine")

    def test_an_unreadable_lag_leaves_the_step_unclosed_and_reports_it(self):
        gh = FakeGitHub(
            head_shas={_URL: self.OLD}, failing_calls={"head_lags_branch"},
            check_runs_by_sha={(_URL, self.OLD): (
                CheckRun(name="build", status="completed", conclusion="failure"),)})
        store, step, _, clock, uc = self._rig(github=gh)

        uc.execute()
        clock.now = 61
        result = uc.execute()

        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertEqual([u.reason for u in result.ci_unread], ["head-lag-read-failed"])


class _RulesFailingGitHub(FakeGitHub):
    def __init__(self, *args, failing_bases=(), **kw):
        super().__init__(*args, **kw)
        self.failing_bases = set(failing_bases)

    def required_checks(self, base_key):
        if base_key in self.failing_bases:
            return ReadFailure(1, "boom")
        return super().required_checks(base_key)


class _NotYetRulesGitHub(_ScriptedGitHub):
    def required_checks(self, base_key):
        return NotYetRead()


class _PublishedRulesFailureGitHub(_ScriptedGitHub):
    def __init__(self, *args, stderr, **kw):
        super().__init__(*args, **kw)
        self._snapshot = PrSnapshot(self)
        self._snapshot.publish_required_failure("acme/widget@main", ReadFailure(1, stderr))

    def required_checks(self, base_key):
        return self._snapshot.required_checks(base_key)


class TestResolveCiRulesRead(unittest.TestCase):
    def test_a_published_rules_failure_reports_its_stderr(self):
        stderr = "HTTP 403: Resource not accessible by personal access token"
        gh = _PublishedRulesFailureGitHub("sha1", _GREEN, stderr=stderr)
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        self.assertEqual(TestCiUnreadDiagnostics._run(None, uc, clock, 0.0), [])
        self.assertEqual(
            TestCiUnreadDiagnostics._run(None, uc, clock, 61.0), [(step, "rules-read-failed", stderr)])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_a_rules_read_that_fails_once_holds_then_judges_against_required(self):
        gh = _gh([_ok("build"), _hung("codacy", 1000.0)], required={"build"}, failing={"required_checks"})
        store, item, step, uc = _ci_setup(gh)

        first = uc.execute()

        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(first.ci_resolved, [])

        gh._failing_calls = set()
        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_a_rules_read_that_keeps_failing_reports_one_ci_unread_line(self):
        gh = _gh([_ok("build")], required={"build"}, failing={"required_checks"})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        self.assertEqual(TestCiUnreadDiagnostics._run(None, uc, clock, 0.0), [])
        self.assertEqual(
            TestCiUnreadDiagnostics._run(None, uc, clock, 61.0), [(step, "rules-read-failed", "boom")])
        self.assertEqual(TestCiUnreadDiagnostics._run(None, uc, clock, 70.0), [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_a_snapshot_without_rules_reports_rules_not_yet_read(self):
        gh = _NotYetRulesGitHub("sha1", _GREEN)
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        TestCiUnreadDiagnostics._run(None, uc, clock, 0.0)

        self.assertEqual(
            TestCiUnreadDiagnostics._run(None, uc, clock, 61.0),
            [(step, "rules-not-yet-read", "no snapshot yet")])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_an_unreadable_sync_state_holds_the_pr_instead_of_judging_all_checks(self):
        gh = _gh([_ok("build"), _hung("codacy", 1000.0)], required={"build"}, failing={"pr_sync_state"})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        TestCiUnreadDiagnostics._run(None, uc, clock, 0.0)

        self.assertEqual(
            TestCiUnreadDiagnostics._run(None, uc, clock, 61.0),
            [(step, "sync-read-failed", "boom")])
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_only_the_step_whose_base_rules_fail_is_reported_and_the_other_resolves(self):
        store = FakeStore()
        flow = _FlowAdapter(_FLOW)
        stuck_url = "https://github.com/acme/widget/pull/9"
        stuck_item = store.create_item("stuck", "a description")
        plant_pr(store, stuck_item, stuck_url, branch="feat/stuck")
        stuck = store.create_step(stage="poll-ci", role="engine", item=stuck_item)
        ok_item = store.create_item("fine", "a description")
        plant_pr(store, ok_item, _URL, branch=_BRANCH)
        fine = store.create_step(stage="poll-ci", role="engine", item=ok_item)
        gh = _RulesFailingGitHub(
            head_shas={_URL: "sha1", stuck_url: "sha1"},
            check_runs_by_sha={(_URL, "sha1"): (_ok("build"),), (stuck_url, "sha1"): (_ok("build"),)},
            required_by_base={"acme/widget@main": {"build"}, "acme/widget@broken": {"build"}},
            failing_bases={"acme/widget@broken"},
        )
        gh._base_keys[stuck_url] = "acme/widget@broken"
        clock = _Clock()
        uc = ResolveCiUseCase(
            store, gh, flow, CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None),
            clock=clock, poll_seconds=lambda: 60,
            ci_ceiling_seconds=lambda: 3600, ci_start_window_seconds=lambda: 600, ci_no_workflows_wait_seconds=lambda: 60, ci_unconfirmed_note_polls=lambda: 3, wall_clock=lambda: 10000.0, views=AlwaysConfirmed(), trusted_authors=lambda: frozenset(), review_bots=lambda: frozenset())
        clock.now = 0.0
        first = uc.execute()
        clock.now = 61.0
        second = uc.execute()

        self.assertEqual(first.ci_resolved, [ok_item])
        self.assertEqual(store.get_node(fine).state, State.DONE)
        self.assertNotEqual(store.get_node(stuck).state, State.DONE)
        self.assertEqual([u.step for u in second.ci_unread], [stuck])
        self.assertEqual([u.reason for u in second.ci_unread], ["rules-read-failed"])

    def test_a_base_with_no_rules_still_resolves(self):
        gh = _gh([_ok("build")])
        store, item, step, uc = _ci_setup(gh)

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "succeeded")

def _stale_cancel(completed_at=5000.0, url="https://x/runs/1"):
    return CheckRun(
        name="build", status="completed", conclusion="cancelled", url=url, completed_at=completed_at)


def _unblock(store, step):
    from lightcycle.application.flow.route_step import RouteStepService

    RouteStepService(store).route(step, "engine")


class TestCancelledRerun(unittest.TestCase):
    def _rig(self, runs):
        gh = _gh(runs)
        store, item, step, uc = _ci_setup(gh)
        clock = [10000.0]
        uc._wall_clock = lambda: clock[0]
        return gh, store, step, uc, clock

    def test_an_unblocked_cancel_is_held_until_a_newer_result(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        self.assertEqual(store.get_node(step).state, State.WAITING)
        _unblock(store, step)
        result = uc.execute()

        node = store.get_node(step)
        self.assertEqual((node.state, node.role), (State.QUEUED, "engine"))
        self.assertEqual(result.ci_resolved, [])
        gh._check_runs_by_sha[(_URL, "sha1")] = (_hung("build", 10100.0),)
        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        gh._check_runs_by_sha[(_URL, "sha1")] = (_ok("build"),)
        uc.execute()
        self.assertEqual(store.get_node(step).outcome, "succeeded")

    def test_a_new_cancel_after_a_rerun_parks_again(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        _unblock(store, step)
        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        gh._check_runs_by_sha[(_URL, "sha1")] = (_stale_cancel(9000.0, "https://x/runs/2"),)
        uc.execute()

        self.assertEqual(store.get_node(step).state, State.WAITING)

    def test_the_hold_expires_at_the_ceiling(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        _unblock(store, step)
        uc.execute()
        clock[0] += 3600
        uc.execute()
        self.assertEqual(store.get_node(step).state, State.QUEUED)
        clock[0] += 1
        uc.execute()

        self.assertEqual(store.get_node(step).state, State.WAITING)

    def test_a_failure_beats_a_remembered_cancel(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        _unblock(store, step)
        gh._check_runs_by_sha[(_URL, "sha1")] = (
            _stale_cancel(), CheckRun(name="test", status="completed", conclusion="failure"))
        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "failed")

    def test_the_remembered_cancel_is_pruned(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        self.assertIn(step, uc._cancel_parked)
        _unblock(store, step)
        gh._head_shas[_URL] = "sha2"
        gh._check_runs_by_sha[(_URL, "sha2")] = (_hung("build", 10100.0),)
        uc.execute()
        self.assertNotIn(step, uc._cancel_parked)

        gh._head_shas[_URL] = "sha1"
        gh._check_runs_by_sha[(_URL, "sha1")] = (_stale_cancel(),)
        uc.execute()
        self.assertEqual(store.get_node(step).state, State.WAITING)
        self.assertIn(step, uc._cancel_parked)
        store.update_state(step, State.DONE)
        uc.execute()
        self.assertNotIn(step, uc._cancel_parked)

    def test_a_cancel_parked_key_for_a_deleted_step_is_dropped_on_the_next_tick(self):
        gh, store, step, uc, clock = self._rig([_stale_cancel()])

        uc.execute()
        self.assertIn(step, uc._cancel_parked)
        store.delete(step)
        uc.execute()

        self.assertNotIn(step, uc._cancel_parked)


class _AlternatingGitHub(FakeGitHub):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.reason_now = "required_checks"

    def required_checks(self, base_key):
        if self.reason_now == "required_checks":
            return ReadFailure(1, "boom")
        return super().required_checks(base_key)

    def pr_sync_state(self, pr):
        if self.reason_now == "pr_sync_state":
            return ReadFailure(1, "denied")
        return super().pr_sync_state(pr)


class TestUnreadPark(unittest.TestCase):
    def _poll(self, uc, clock, at):
        clock.now = at
        uc.execute()

    def _parked(self, store, step):
        return store.get_node(step).role != "engine"

    def test_a_rules_read_failing_past_the_ceiling_parks_the_step(self):
        gh = _gh([_ok("build")], required={"build"}, failing={"required_checks"})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        for at in (0.0, 61.0, 3600.0):
            self._poll(uc, clock, at)
            self.assertFalse(self._parked(store, step))
        self._poll(uc, clock, 3601.0)

        node = store.get_node(step)
        self.assertEqual(node.role, "human")
        for text in ("rules-read-failed", _URL, "boom", "3601s"):
            self.assertIn(text, node.park.reason)
        self.assertIn("gh auth status", node.park.needs)

    def test_a_read_that_recovers_before_the_ceiling_never_parks(self):
        gh = _gh([_hung("build", 9990.0)], required={"build"}, failing={"required_checks"})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        self._poll(uc, clock, 0.0)
        self._poll(uc, clock, 3000.0)
        gh._failing_calls = set()
        self._poll(uc, clock, 3100.0)
        self.assertEqual(uc._unread_run, {})
        gh._failing_calls = {"required_checks"}
        self._poll(uc, clock, 3200.0)
        self._poll(uc, clock, 6000.0)

        self.assertFalse(self._parked(store, step))

    def test_alternating_reasons_do_not_park(self):
        gh = _AlternatingGitHub(
            head_shas={_URL: "sha1"}, check_runs_by_sha={(_URL, "sha1"): (_ok("build"),)},
            required_by_base={"acme/widget@main": {"build"}})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        for i, at in enumerate(range(0, 9000, 1000)):
            gh.reason_now = "required_checks" if i % 2 == 0 else "pr_sync_state"
            self._poll(uc, clock, float(at))
            self.assertFalse(self._parked(store, step))

        gh.reason_now = "required_checks"
        self._poll(uc, clock, 9000.0)
        self._poll(uc, clock, 11600.0)
        self.assertFalse(self._parked(store, step))
        self._poll(uc, clock, 11601.0)
        self.assertTrue(self._parked(store, step))

    def test_unblocking_restarts_the_unread_count(self):
        gh = _gh([_ok("build")], required={"build"}, failing={"required_checks"})
        store, item, step, uc, clock = TestCiUnreadDiagnostics()._setup(gh)

        self._poll(uc, clock, 0.0)
        self._poll(uc, clock, 3601.0)
        self.assertTrue(self._parked(store, step))
        _unblock(store, step)
        self._poll(uc, clock, 4000.0)
        self._poll(uc, clock, 7000.0)
        self.assertFalse(self._parked(store, step))
        self._poll(uc, clock, 7601.0)

        node = store.get_node(step)
        self.assertEqual(node.role, "human")
        self.assertIn("3601s", node.park.reason)
