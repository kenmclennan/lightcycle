import io
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

from lightcycle import cli
from lightcycle.commands import flow as flow_cmds
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.step_factory import create_owned_step


def call(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(list(args)) or 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class _FakeConfig:
    def max_title_length(self):
        return 200

    def is_worker(self):
        return False


class _Container:
    def __init__(self, store):
        self.store = store
        self.workers = FakeWorkers()
        self.config = _FakeConfig()
        self.git = None
        self.github = None
        self.fs = None
        self.workflow_source = None
        self.workflow_bundle = FakeFs()
        self.scaffold = None


class TestCmdCloseOnUnknownId(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_refuses_rather_than_raising(self):
        rc, out, err = call(cli.cmd_close, "NOPE-1")
        self.assertEqual(rc, 1)
        self.assertIn("NOPE-1", err)


class TestCmdCloseRefusesAStep(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_names_done_as_the_verb_for_a_step(self):
        step = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_close, step)
        self.assertEqual(rc, 2)
        self.assertIn("done", err)
        self.assertEqual(self.store.get_node(step).state, "queued")


class TestCmdCloseDefaults(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_no_flags_closes_completed_with_reason_closed(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_close, item)
        self.assertEqual(rc, 0, err)
        node = self.store.get_node(item)
        self.assertEqual(node.state, "done")
        self.assertEqual(node.outcome, "closed")
        self.assertEqual(node.disposition, "completed")

    def test_outcome_is_free_form_text_not_validated(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_close, item, "--outcome", "duplicate of LC-1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).outcome, "duplicate of LC-1")

    def test_disposition_can_be_overridden_to_abandoned(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_close, item, "--disposition", "abandoned")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).disposition, "abandoned")

    def test_note_is_recorded(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_close, item, "--note", "worth", "keeping")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).note, "worth keeping")


class _RefusingWorktrees:
    def teardown_refusals(self, item, merged_prs=frozenset()):
        return ["worktree /w has uncommitted paths: a.py"]

    def pass_release_refusals(self, item, runs, merged_prs=frozenset()):
        return []

    def phase_release_refusals(self, run):
        return []

    def remove(self, item):
        raise AssertionError("a refused close removed a worktree")


class _RunLog:
    def __init__(self):
        self.lines = []

    def append_run_log(self, text):
        self.lines.append(text)


class _RefusingContainer(_Container):
    def __init__(self, store):
        super().__init__(store)
        self.worker_log = _RunLog()


class TestCmdCloseRefusedByTheTeardownGuard(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.container = _RefusingContainer(self.store)
        cli.set_container(self.container)
        patcher = mock.patch.object(flow_cmds, "_worktrees", lambda: _RefusingWorktrees())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_close_exits_one_names_the_path_and_logs_to_run_log(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_close, item)
        self.assertEqual(rc, 1)
        self.assertIn("a.py", err)
        self.assertNotEqual(self.store.get_node(item).state, "done")
        self.assertEqual(len(self.container.worker_log.lines), 1)
        self.assertIn("a.py", self.container.worker_log.lines[0])

    def test_done_on_an_item_exits_one_and_logs(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_done, item, "done", "--disposition", "completed")
        self.assertEqual(rc, 1)
        self.assertIn("a.py", err)
        self.assertEqual(len(self.container.worker_log.lines), 1)


if __name__ == "__main__":
    unittest.main()
