import io
import unittest
from contextlib import redirect_stdout, redirect_stderr

from lightcycle import cli
from lightcycle.domain.pool.worker import Worker
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step


def call(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(list(args)) or 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class FakeWorkers:
    def __init__(self, state=(), alive=False):
        self._state = list(state)
        self._alive = alive

    def workers_state(self):
        return [Worker.from_state(d) for d in self._state]

    def pid_alive(self, pid, started=None):
        return self._alive

    def forget_step(self, step):
        for d in self._state:
            if d.get("step") == step:
                d["step"] = None


class FakeContainer:
    def __init__(self, store):
        self.store = store
        self.workers = FakeWorkers()
        self.git = None
        self.fs = None
        self.config = None
        self.workflow_source = None
        self.github = None
        self.workflow_bundle = None
        self.scaffold = None


class TestCmdRm(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))

    def test_force_flag_parses_and_delegates_to_the_use_case(self):
        step = create_owned_step(self.store, "orphan build", role="agent")
        rc, out, err = call(cli.cmd_rm, step, "--force")
        self.assertEqual(rc, 0)
        self.assertIn(step, out)
        with self.assertRaises(KeyError):
            self.store.get_node(step)

    def test_renders_the_refusal_and_leaves_the_node(self):
        item = self.store.create_item("feature", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        self.store.claim_ready("agent")
        container = FakeContainer(self.store)
        container.workers = FakeWorkers([{"step": step, "pid": 1}], alive=True)
        cli.set_container(container)
        rc, out, err = call(cli.cmd_rm, item)
        self.assertNotEqual(rc, 0)
        self.assertIn(item, err)
        self.assertEqual(self.store.get_node(item).id, item)

    def test_rm_forgets_the_removed_steps_worker_record_and_keeps_others(self):
        item = self.store.create_item("feature", "a description")
        child = self.store.create_step(stage="build", role="agent", item=item)
        other_item = self.store.create_item("other", "a description")
        other = self.store.create_step(stage="build", role="agent", item=other_item)
        container = FakeContainer(self.store)
        container.workers = FakeWorkers(
            [{"spawnid": "a", "step": child, "pid": 1}, {"spawnid": "b", "step": other, "pid": 2}]
        )
        cli.set_container(container)
        rc, out, err = call(cli.cmd_rm, item, "--force")
        self.assertEqual(rc, 0, err)
        self.assertEqual([w.step for w in container.workers.workers_state()], [None, other])


if __name__ == "__main__":
    unittest.main()
