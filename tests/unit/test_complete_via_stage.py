import unittest

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.services.flow import FlowService
from lightcycle.domain.work import State
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.null_collaborators import NoopWorktrees

_GRAPH = (
    "entry: review-code\n\n"
    "requires: brief repo\n\n"
    "phase:\n"
    "  review-code       code\n"
    "  code-await-merge  code\n"
    "  cleanup           code\n\n"
    "nodes:\n"
    "  review-code       reviewer\n"
    "  cleanup           reviewer\n"
    "  code-await-merge  await-merge\n\n"
    "edges:\n"
    "  review-code       approve  code-await-merge\n"
    "  code-await-merge  merged   cleanup\n\n"
    "hooks:\n"
    "  pr_merge  code-await-merge  merged\n"
)


class TestViaStage(unittest.TestCase):
    def _rig(self, reviewer_meta=None):
        fs = FakeFs(
            metas={
                "reviewer": reviewer_meta or {"model": "sonnet"},
                "await-merge": {"step": "await-merge", "accepts": {"review": "required"}},
            },
            workflow={"wf": _GRAPH},
        )
        store = FakeStore()
        item = store.create_item("LC-3: via", "a description", workflow="wf", project="lightcycle")
        step = store.create_step(stage="review-code", role="agent", item=item)
        uc = CompleteStepUseCase(store, FlowService(fs, store), worktrees=NoopWorktrees(), config=None)
        return store, item, step, uc

    def test_via_stage_takes_the_edge_of_the_named_stage(self):
        store, item, step, uc = self._rig()

        uc.execute(CompleteInput(step=step, outcome="merged", via_stage="code-await-merge"))

        self.assertEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(
            [s.stage for s in store.children(item) if s.state != State.DONE], ["cleanup"]
        )

    def test_via_stage_skips_the_missing_outputs_refusal(self):
        store, item, step, uc = self._rig({"model": "sonnet", "produces": {"review": "required"}})

        with self.assertRaises(UseCaseError):
            uc.execute(CompleteInput(step=step, outcome="approve"))
        uc.execute(CompleteInput(step=step, outcome="merged", via_stage="code-await-merge"))

        self.assertEqual(store.get_node(step).state, State.DONE)

    def test_without_via_stage_an_undeclared_outcome_still_refuses(self):
        store, item, step, uc = self._rig()

        with self.assertRaises(UseCaseError) as caught:
            uc.execute(CompleteInput(step=step, outcome="merged"))

        self.assertIn("no transition for step=review-code outcome=merged", str(caught.exception))
        self.assertNotEqual(store.get_node(step).state, State.DONE)
