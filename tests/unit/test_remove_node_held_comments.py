import unittest

from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.engine_steps import HELD_COMMENT_ORIGIN_LABEL
from lightcycle.application.work.remove_node import RemoveNodeInput, RemoveNodeUseCase
from tests.support.fake_git import FakeGit
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.null_collaborators import NoFlow, NoopWorktrees
from tests.support.sqlite_store_factory import make_sqlite_store


class TestRemoveNodeHeldComments(unittest.TestCase):
    def _assert_removing_rejects(self, stage, role):
        for make_store in (FakeStore, make_sqlite_store):
            with self.subTest(store=make_store.__name__):
                store = make_store()
                item = store.create_item("story", "a description", shortcode="APP")
                run = store.open_run(item, store.open_pass(item), "code")
                store.set_pr(run, "https://github.com/acme/app/pull/2")
                comment_item = store.create_item("comment", "d", shortcode="CMT")
                step = store.create_step(stage=stage, role=role, item=comment_item)
                store.file_hold(run, "mention:c1", "mallory", "body", None, None, 1.0)
                store.attach_hold(run, "mention:c1", comment_item, step)
                store.label_add(comment_item, HELD_COMMENT_ORIGIN_LABEL)
                complete = CompleteStepUseCase(store, NoFlow(), NoopWorktrees(), None)

                RemoveNodeUseCase(
                    store, FakeWorkers(), NoopWorktrees(), FakeGit(), complete
                ).execute(RemoveNodeInput(id=item, force=True))

                self.assertEqual(store.get_node(step).outcome, "reject")

    def test_rejects_a_comment_held_at_review(self):
        self._assert_removing_rejects("review-held-comment", "human")

    def test_rejects_a_comment_held_at_triage(self):
        self._assert_removing_rejects("triage-held-comment", "agent")


if __name__ == "__main__":
    unittest.main()
