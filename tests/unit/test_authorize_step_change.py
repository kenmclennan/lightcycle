import unittest
from unittest import mock

from lightcycle import cli
from lightcycle.application.flow.refused_route import RefusedRoute
from lightcycle.application.work.authorize_step_change import (
    AuthorizeStepChangeInput, AuthorizeStepChangeUseCase)
from lightcycle.commands import flow as flow_cmds
from lightcycle.domain.work import State
from lightcycle.ports.workers import RegistryUnreadable
from tests.unit.test_authorize_attach import _WorkerConfig, _Workers
from tests.unit.test_cmd_done_ledger import _call, _ClockedContainer
from tests.unit.test_feedback_routed_close import flow_service, world

CLOSE_FOREIGN = "a worker may close only steps on its own item; '%s' is not on it\n"
CLOSE_ITEM = "a worker may close only steps on its own item; '%s' is an item\n"
PARK_FOREIGN = "a worker may park only steps on its own item; '%s' is not on it\n"
CLOSE_NO_STEP = "cannot tell which step this worker is running, so nothing was closed\n"
PARK_NO_STEP = "cannot tell which step this worker is running, so nothing was parked\n"
NEITHER = ("a worker may %s only the step it is running and the gate that step watches; "
           "'%s' is neither\n")
PARK = ("--state", "waiting", "--needs", "a decision", "--reason", "it stopped")


class _Spawned(_WorkerConfig):
    spawned = "sp-1"
    worker = True

    def spawn_id(self):
        return self.spawned

    def is_worker(self):
        return self.worker


class _UnreadableWorkers:
    def step_for(self, spawnid):
        raise RegistryUnreadable("registry is corrupt")


class TestWorkerStepChange(unittest.TestCase):
    def setUp(self):
        self.store, self.item, self.gate, self.fb = world()
        self.container = _ClockedContainer(self.store)
        self.container.config = _Spawned()
        self.container.workers = _Workers()
        cli.set_container(self.container)
        self.addCleanup(cli.set_container, None)
        patch = mock.patch.object(flow_cmds, "_flow", return_value=flow_service(self.store))
        patch.start()
        self.addCleanup(patch.stop)
        self.container.workers.step = self.fb
        self.sibling = self._step(self.item)
        self.other = self.store.create_item("other", "d")
        self.other_step = self._step(self.other)

    def _step(self, item):
        return self.store.create_step(stage="rework-stage", role="agent", item=item)

    def _states(self, *steps):
        return [self.store.get_node(s).state for s in steps]

    def _park_of(self, step):
        return self.store.get_node(step).park

    def _refused(self, message, fn, *args):
        rc, _out, err = _call(fn, *args)
        self.assertEqual((rc, err), (1, message))

    def test_a_worker_closes_its_own_step_and_the_gate_it_watches(self):
        self.assertEqual(self._states(self.gate, self.fb), [State.WAITING, State.RUNNING])

        rc, _out, err = _call(cli.cmd_done, self.gate, "changes", "--note", "fix the thing")
        self.assertEqual(rc, 0, err)
        rc, _out, err = _call(cli.cmd_done, self.fb, "done")
        self.assertEqual(rc, 0, err)

        self.assertEqual(self._states(self.gate, self.fb), [State.DONE, State.DONE])

    def test_a_worker_parks_the_step_it_is_running(self):
        self.assertNotEqual(self._states(self.fb), [State.WAITING])

        rc, _out, err = _call(cli.cmd_set, self.fb, *PARK)

        self.assertEqual(rc, 0, err)
        self.assertEqual(self._states(self.fb), [State.WAITING])

    def test_a_worker_may_not_close_another_step_of_its_own_item(self):
        before = self._states(self.sibling)
        self.assertNotIn(State.DONE, before)

        self._refused(NEITHER % ("close", self.sibling), cli.cmd_done, self.sibling, "done")

        self.assertEqual(self._states(self.sibling), before)

    def test_a_worker_may_not_park_another_step_of_its_own_item(self):
        before = (self._states(self.sibling), self._park_of(self.sibling))
        self.assertNotEqual(before[0], [State.WAITING])

        self._refused(NEITHER % ("park", self.sibling), cli.cmd_set, self.sibling, *PARK)

        self.assertEqual((self._states(self.sibling), self._park_of(self.sibling)), before)

    def test_a_worker_may_not_close_a_human_gate_it_does_not_watch(self):
        second = self.store.create_step(stage="await-merge", role="human", item=self.item)
        self.store.update_state(second, State.WAITING)
        before = self._states(second)
        self.assertEqual(before, [State.WAITING])

        self._refused(NEITHER % ("close", second), cli.cmd_done, second, "merged")

        self.assertEqual(self._states(second), before)

    def test_a_worker_with_no_watched_step_may_close_only_itself(self):
        held = self._step(self.item)
        self.store.update_state(held, State.RUNNING)
        self.store.assign(held, "sp-1")
        self.container.workers.step = held
        self.assertIsNone(self.store.get_node(held).watched_step)
        self.assertEqual(self._states(self.gate), [State.WAITING])

        rc, _out, err = _call(cli.cmd_done, held, "done")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._states(held), [State.DONE])
        self._refused(NEITHER % ("close", self.gate), cli.cmd_done, self.gate, "changes",
                      "--note", "x")

        self.assertEqual(self._states(self.gate), [State.WAITING])

    def test_the_watched_gate_is_authorized_for_close_and_park(self):
        use_case = AuthorizeStepChangeUseCase(self.store, self.container.workers)

        for verb, done in (("close", "closed"), ("park", "parked")):
            use_case.execute(AuthorizeStepChangeInput(self.gate, verb, done, "sp-1"))

    def test_a_worker_may_not_close_another_items_step(self):
        self.container.workers.step = self.other_step
        before = [State.WAITING, State.RUNNING]
        self.assertEqual(self._states(self.gate, self.fb), before)
        self.assertIsNone(RefusedRoute(self.store).outcome_of(self.fb))

        self._refused(
            CLOSE_FOREIGN % self.fb, cli.cmd_done, self.fb, "rework",
            "--note", " ".join(["word"] * 60))
        self._refused(CLOSE_FOREIGN % self.gate, cli.cmd_done, self.gate, "changes")

        self.assertEqual(self._states(self.gate, self.fb), before)
        self.assertIsNone(RefusedRoute(self.store).outcome_of(self.fb))

    def test_a_worker_may_not_park_another_items_step(self):
        before = (self._states(self.other_step), self._park_of(self.other_step))
        self.assertNotEqual(before[0], [State.WAITING])

        self._refused(PARK_FOREIGN % self.other_step, cli.cmd_set, self.other_step, *PARK)

        self.assertEqual((self._states(self.other_step), self._park_of(self.other_step)), before)

    def test_a_worker_may_not_close_or_park_another_item(self):
        before = self._states(self.other_step)
        self.assertNotIn(State.DONE, before)

        self._refused(
            CLOSE_FOREIGN % self.other, cli.cmd_done, self.other, "x",
            "--disposition", "completed")
        self._refused(PARK_FOREIGN % self.other, cli.cmd_set, self.other, *PARK)

        self.assertEqual(self._states(self.other_step), before)

    def test_a_worker_may_not_close_its_own_item(self):
        before = self._states(self.gate, self.fb, self.sibling)
        self.assertNotIn(State.DONE, before)

        self._refused(
            CLOSE_ITEM % self.item, cli.cmd_done, self.item, "x", "--disposition", "completed")

        self.assertEqual(self._states(self.gate, self.fb, self.sibling), before)

    def test_a_worker_parking_its_own_item_gets_the_field_refusal(self):
        rc, _out, err = _call(cli.cmd_set, self.item, *PARK)

        self.assertEqual(rc, 2)
        self.assertIn("--needs, --reason belong to a step, not an item", err)

    def test_a_worker_with_no_known_step_is_refused(self):
        before = self._states(self.gate, self.fb, self.sibling)
        unknown = ((None, "sp-1", _Workers()), (self.item, "sp-1", _Workers()),
                   (None, "sp-1", _UnreadableWorkers()), (self.fb, None, _Workers()))
        for step, spawnid, workers in unknown:
            if isinstance(workers, _Workers):
                workers.step = step
            self.container.workers = workers
            self.container.config.spawned = spawnid
            self._refused(CLOSE_NO_STEP, cli.cmd_done, self.sibling, "done")
            self._refused(PARK_NO_STEP, cli.cmd_set, self.sibling, *PARK)
            self._refused("unknown node 'NOPE-9'\n", cli.cmd_done, "NOPE-9", "done")
            self._refused("unknown node 'NOPE-9'\n", cli.cmd_set, "NOPE-9", *PARK)

        self.assertEqual(self._states(self.gate, self.fb, self.sibling), before)

    def test_a_caller_that_is_not_a_worker_is_not_restricted(self):
        self.container.config.worker = False
        self.container.config.spawned = None
        parked = self._step(self.other)
        self.assertNotIn(State.DONE, self._states(self.other_step, parked))

        rc, _out, err = _call(cli.cmd_done, self.other_step, "done")
        self.assertEqual(rc, 0, err)
        rc, _out, err = _call(cli.cmd_set, parked, *PARK)
        self.assertEqual(rc, 0, err)

        self.assertEqual(self._states(self.other_step, parked), [State.DONE, State.WAITING])


if __name__ == "__main__":
    unittest.main()
