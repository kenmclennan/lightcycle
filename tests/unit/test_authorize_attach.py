import unittest

from lightcycle import cli
from lightcycle.application.work import AuthorizeAttachInput, AuthorizeAttachUseCase
from lightcycle.domain.work.outputs import BOOKKEEPING_TYPES
from tests.support.fake_store import FakeStore
from tests.unit.test_cmd_source_links import _Config, _Container, call


RECORD_TYPES = ("reflection", "feedback", "guidance-cited", "review-findings", "rework-decision")

BUNDLE_TYPES = (
    "deferred-findings", "pr-description", "checks-run", "builder-choices", "build-ledger",
    "audit", "plan", "spec", "metrics", "replay-set", "summary", "findings", "pr-outcome",
    "brief", "digest", "spec-amendment", "feature-amendment", "finding", "feedback-decision",
    "feedback-completed", "feedback-request", "scores", "source", "cold-read-report",
    "cold-read-notes", "plan-review", "pr-body",
)

FOREIGN = "a worker may attach only artifacts on its own item; '%s' is not on it\n"
NO_STEP = "cannot tell which step this worker is running, so nothing was attached\n"


class _WorkerConfig(_Config):
    def spawn_id(self):
        return "sp"

    def is_worker(self):
        return True


class _Workers:
    def __init__(self):
        self.step = None

    def step_for(self, spawnid):
        return self.step


class TestWorkerAttach(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.container = _Container(self.store)
        self.container.config = _WorkerConfig()
        self.container.workers = _Workers()
        cli.set_container(self.container)
        self.item = self.store.create_item("mine", "d")
        self.step = self._step(self.item)
        self.sibling = self._step(self.item)
        self.other = self.store.create_item("other", "d")
        self.other_step = self._step(self.other)
        self.container.workers.step = self.step

    def _step(self, item):
        return self.store.create_step(stage="build", role="agent", item=item)

    def _rows(self, node):
        return [(a.type, a.label, a.value, a.internal) for a in self.store.item_artifacts(node)]

    def _refused(self, message, *args):
        rc, _out, err = call(cli.cmd_attach, *args)
        self.assertEqual((rc, err), (1, message))

    def test_a_worker_attaches_on_its_own_item_and_steps(self):
        for node in (self.item, self.step, self.sibling):
            rc, _out, err = call(cli.cmd_attach, node, "design", "first")
            self.assertEqual(rc, 0, err)
            rc, _out, err = call(cli.cmd_attach, node, "design", "second", "--replace")
            self.assertEqual(rc, 0, err)
            self.assertEqual(self._rows(node), [("design", None, "second", False)])

    def test_a_worker_may_not_attach_to_another_item(self):
        for node in (self.other, self.other_step):
            self.store.add_artifact(node, "design", "theirs")
            seeded = [("design", None, "theirs", False)]
            self.assertEqual(self._rows(node), seeded)
            for args in (("design", "x", "--replace"), ("pr", "u"), ("reflection", "x")):
                self._refused(FOREIGN % node, node, *args)
                self.assertEqual(self._rows(node), seeded)

    def test_a_worker_with_no_known_step_is_refused(self):
        for step in (None, self.item):
            self.container.workers.step = step
            self._refused(NO_STEP, self.item, "design", "x")
        self._refused("unknown node 'NOPE-9'\n", "NOPE-9", "design", "x")
        self.assertEqual(self._rows(self.item), [])

    def test_a_worker_may_not_pass_internal(self):
        self._refused(
            "a worker may not attach with --internal\n", self.step, "design", "x", "--internal")
        self.assertEqual(self._rows(self.step), [])

    def test_a_worker_may_not_attach_bookkeeping(self):
        for atype in sorted(BOOKKEEPING_TYPES):
            self._refused(
                "'%s' is engine bookkeeping; a worker may not attach it\n" % atype,
                self.step, atype, "x")
        self.assertEqual(self._rows(self.step), [])

    def test_a_worker_may_not_write_over_an_internal_row(self):
        self.store.add_artifact(self.step, "conflict-base-tip", "abc", internal=True)
        seeded = [("conflict-base-tip", None, "abc", True)]
        self.assertEqual(self._rows(self.step), seeded)
        message = "'conflict-base-tip' is internal on %s; a worker may not attach it\n" % self.step
        for flags in (("--replace",), ("--label", "second")):
            self._refused(message, self.step, "conflict-base-tip", "x", *flags)
            self.assertEqual(self._rows(self.step), seeded)

    def test_record_types_pass_over_their_own_internal_rows(self):
        for atype in RECORD_TYPES:
            self.store.add_artifact(self.step, atype, "seed", internal=True)
            AuthorizeAttachUseCase(self.store).execute(
                AuthorizeAttachInput(node=self.step, atype=atype, internal=False, step=self.step))

    def test_every_type_the_bundles_attach_is_allowed(self):
        for atype in BUNDLE_TYPES:
            for node in (self.item, self.step):
                AuthorizeAttachUseCase(self.store).execute(
                    AuthorizeAttachInput(node=node, atype=atype, internal=False, step=self.step))

    def test_a_caller_that_is_not_a_worker_is_not_restricted(self):
        self.container.config = _Config()
        self.store.add_artifact(self.other_step, "conflict-base-tip", "abc", internal=True)
        rc, _out, err = call(cli.cmd_attach, self.other, "design", "x")
        self.assertEqual(rc, 0, err)
        rc, _out, err = call(
            cli.cmd_attach, self.other_step, "conflict-base-tip", "def", "--replace")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._rows(self.other), [("design", None, "x", False)])
        self.assertEqual(self._rows(self.other_step), [("conflict-base-tip", None, "def", False)])


if __name__ == "__main__":
    unittest.main()
