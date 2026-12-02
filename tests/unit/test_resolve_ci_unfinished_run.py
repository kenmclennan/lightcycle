from lightcycle.domain.work import State
from lightcycle.ports.github import CheckRun, WorkflowRun
from tests.unit.test_resolve_ci import _unblock
from tests.unit.test_resolve_ci_empty_head import _BASE, _PR_CI, _SHA, _URL, _Case, _green


def _run(status="queued", name="check", workflow_file="check.yml", url="https://x/runs/1"):
    return WorkflowRun(name, workflow_file, status, url)


class TestUnfinishedRunHold(_Case):
    def _hold(self, *runs, **kw):
        kw.setdefault("checks", _green())
        self._setup(workflows=(_PR_CI,), runs=len(runs), pr_runs_by_sha={(_URL, _SHA): runs}, **kw)

    def _notes(self):
        return self._node().notes or ""

    def test_a_queued_run_holds_a_green_head(self):
        self._hold(_run())

        self._at(0)
        node = self._node()
        self.assertNotEqual(node.state, State.DONE)
        self.assertEqual(node.role, "engine")
        self.assertEqual(self._judged(), [])

        self.github._pr_runs_by_sha[(_URL, _SHA)] = (_run("completed"),)
        self._at(60)
        node = self._node()
        self.assertEqual(node.state, State.DONE)
        self.assertEqual(node.outcome, "succeeded")

    def test_only_unfinished_runs_hold_and_are_named(self):
        self._hold(_run("completed", name="app", workflow_file="app.yml"), _run("in_progress"))

        self._at(0)
        node = self._node()
        self.assertNotEqual(node.state, State.DONE)
        self.assertIn("check (check.yml, in_progress)", self._notes())
        self.assertNotIn("app (", self._notes())

        self._hold(_run("completed", name="app", workflow_file="app.yml"))
        self._at(0)
        self.assertEqual(self._node().outcome, "succeeded")

    def test_the_hold_parks_past_the_start_window(self):
        self._hold(_run())

        self._at(0)
        self._at(600)
        self.assertEqual(self._node().role, "engine")
        self._at(601)

        node = self._node()
        self.assertEqual((node.state, node.role), (State.WAITING, "human"))
        for text in (_SHA, "600s", "check (check.yml, queued)", "https://x/runs/1", "ci-start-window-seconds"):
            self.assertIn(text, node.park.reason)
        self.assertEqual(self._judged(), [])

    def test_the_window_counts_from_when_the_hold_began(self):
        running = (CheckRun(name="build", status="in_progress", conclusion=None),)
        self._hold(_run(), checks=running)

        self._at(0)
        self.assertEqual(self._node().role, "engine")
        self.github._check_runs_by_sha[(_URL, _SHA)] = _green()
        self._at(3000)
        self.assertEqual(self._node().role, "engine")
        self.assertNotEqual(self._node().state, State.DONE)
        self._at(3601)

        self.assertEqual(self._node().role, "human")

    def test_an_unreadable_run_list_never_succeeds(self):
        self._hold(_run(), failing_calls=("pr_workflow_runs",))

        self._at(0)
        node = self._node()
        self.assertNotEqual(node.state, State.DONE)
        self.assertEqual(node.role, "engine")

        response = self._at(61)
        self.assertNotEqual(self._node().state, State.DONE)
        self.assertEqual(
            [u.reason for u in response.ci_unread], ["workflow-run-list-read-failed"])

    def test_declared_required_checks_skip_the_run_read(self):
        self._hold(_run(), required_by_base={_BASE: frozenset({"build"})})

        self._at(0)

        self.assertEqual(self._node().outcome, "succeeded")
        self.assertEqual(self._count("pr_workflow_runs"), 0)

    def test_a_failing_check_is_not_held(self):
        failing = (CheckRun(name="build", status="completed", conclusion="failure"),)
        self._hold(_run(), checks=failing)

        self._at(0)

        self.assertEqual(self._node().outcome, "failed")
        self.assertEqual(self._count("pr_workflow_runs"), 0)

    def test_unblocking_restarts_the_window(self):
        self._hold(_run())
        self._at(0)
        self._at(601)
        self.assertEqual(self._node().role, "human")

        self.store.update_metadata(self.step, {"reason": None, "needs": None, "tried": None})
        _unblock(self.store, self.step)
        self._at(1200)
        node = self._node()
        self.assertEqual(node.role, "engine")
        self.assertNotEqual(node.state, State.DONE)
        self._at(1801)

        self.assertEqual(self._node().role, "human")

    def test_the_hold_is_noted_once(self):
        self._hold(_run())

        self._at(0)
        self._at(60)
        self._at(120)

        lines = [line for line in self._notes().splitlines() if line.startswith("poll-ci is holding CI for")]
        self.assertEqual(len(lines), 1)
        self.assertIn("(x1,", lines[0])
