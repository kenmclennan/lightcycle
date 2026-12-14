import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lightcycle import cli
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


class TestUnknownIdIsRefusedNotRaised(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_set_on_an_unknown_id_refuses(self):
        rc, out, err = call(cli.cmd_set, "NOPE-1", "--title", "x")
        self.assertEqual(rc, 1)
        self.assertIn("NOPE-1", err)

    def test_done_on_an_unknown_id_refuses(self):
        rc, out, err = call(cli.cmd_done, "NOPE-1", "done")
        self.assertEqual(rc, 1)
        self.assertIn("NOPE-1", err)


class TestNoCommandExitsZeroHavingDoneNothing(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_set_with_no_flags_refuses_rather_than_succeeding_silently(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, item)
        self.assertEqual(rc, 2)
        self.assertIn("nothing to set", err)

    def test_clearing_a_note_is_a_real_change_not_an_empty_one(self):
        step = create_owned_step(self.store, "build: x", stage="build", role="agent")
        self.store.note(step, "something")
        rc, out, err = call(cli.cmd_set, step, "--unset", "notes")
        self.assertEqual(rc, 0, err)


class TestANoteHasSomewhereToGo(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))

    def test_new_step_takes_a_note(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        self.store.note(step, "the human decided X")
        self.assertIn("the human decided X", self.store.get_step(step).notes)

    def test_a_note_on_an_item_close_is_accepted_and_stored(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(
            cli.cmd_done, item, "done", "--note", "worth keeping", "--disposition", "completed"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).note, "worth keeping")

    def test_a_disposition_on_a_step_is_still_refused(self):
        step = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_done, step, "done", "--disposition", "completed")
        self.assertEqual(rc, 2)
        self.assertIn("--disposition", err)


if __name__ == "__main__":
    unittest.main()
