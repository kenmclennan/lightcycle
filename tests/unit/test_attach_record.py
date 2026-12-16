import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lightcycle import cli
from lightcycle.domain.work.item_attach import ITEM_ATTACH, ItemAttach
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers


class _Config:
    def __init__(self, spawn_id=None, script_step=None):
        self._spawn_id = spawn_id
        self._script_step = script_step

    def spawn_id(self):
        return self._spawn_id

    def script_step(self):
        return self._script_step

    def is_worker(self):
        return False

    def max_title_length(self):
        return 200

    def context_artifact_types(self):
        return ()


class _Container:
    def __init__(self, store, config, workers):
        self.store = store
        self.config = config
        self.workers = workers
        self.git = None
        self.fs = None
        self.workflow_source = None
        self.workflow_bundle = None
        self.scaffold = None


class TestAttachRecord(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.item = self.store.create_item("an item", "a description")
        self.step = self.store.create_step(stage="write-code", role="agent", item=self.item)

    def attach(self, config, atype="digest", value="v", workers=None):
        cli.set_container(_Container(self.store, config, workers or FakeWorkers()))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            rc = cli.cmd_attach([self.item, atype, value]) or 0
        self.assertEqual(rc, 0, err.getvalue())

    def records(self):
        return [a for a in self.store.item_artifacts(self.step) if a.type == ITEM_ATTACH]

    def test_a_worker_attach_writes_one_record(self):
        workers = FakeWorkers()
        workers.seed([{"spawnid": "sp1", "pid": 1, "step": self.step, "role": "agent"}])

        self.attach(_Config(spawn_id="sp1"), workers=workers)

        (record,) = self.records()
        self.assertTrue(record.internal)
        self.assertEqual(ItemAttach.parse(record.value), ItemAttach.of("digest", None, "v"))

    def test_a_script_stage_attach_writes_one_record(self):
        self.attach(_Config(script_step=self.step))

        self.assertEqual(len(self.records()), 1)

    def test_a_persons_attach_writes_none(self):
        self.attach(_Config())

        self.assertEqual(self.records(), [])

    def test_a_pr_attach_writes_none(self):
        self.store.set_branch(
            self.store.open_run(self.item, self.store.open_pass(self.item), None), "b")

        self.attach(
            _Config(script_step=self.step), atype="pr",
            value="https://github.com/a/b/pull/1")

        self.assertEqual(self.records(), [])


if __name__ == "__main__":
    unittest.main()
