import unittest

from lightcycle import cli
from lightcycle.application.errors import UseCaseError
from lightcycle.application.work.link_artifact import LinkArtifactInput, LinkArtifactUseCase
from tests.support.fake_store import FakeStore
from tests.unit.test_cmd_source_links import _Container, call

_STACK = "https://github.com/acme/widget/stack/3"
_REFUSAL = "stacked PRs are no longer supported\n"


class TestAttachStackIsRefused(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(_Container(self.store))
        self.item = self.store.create_item("st", "a description")
        self.rid = self.store.open_run(self.item, self.store.open_pass(self.item), "code")
        self.before = self.store.get_run(self.rid).as_dict()

    def _assert_refused_and_nothing_stored(self, *args):
        rc, _out, err = call(cli.cmd_attach, self.item, "stack", *args)
        self.assertEqual(rc, 1)
        self.assertEqual(err, _REFUSAL)
        self.assertEqual(self.store.item_artifacts(self.item), [])
        self.assertEqual(self.store.get_run(self.rid).as_dict(), self.before)

    def test_a_url_is_refused_and_stores_nothing(self):
        self._assert_refused_and_nothing_stored(_STACK)

    def test_clear_is_refused_and_stores_nothing(self):
        self._assert_refused_and_nothing_stored("--clear")

    def test_clear_on_another_type_is_refused(self):
        rc, _out, err = call(cli.cmd_attach, self.item, "spec", "--clear")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "--clear is no longer supported\n")
        self.assertEqual(self.store.item_artifacts(self.item), [])

    def test_the_use_case_refuses_a_step_and_an_unknown_id(self):
        step = self.store.create_step(stage="code-open-pr", item=self.item)
        for node in (step, "LC-999"):
            with self.assertRaisesRegex(UseCaseError, "^stacked PRs are no longer supported$"):
                LinkArtifactUseCase(self.store, flow=None).execute(
                    LinkArtifactInput(item=node, atype="stack", value=_STACK)
                )
            self.assertEqual(self.store.item_artifacts(node), [])
