import unittest

from lightcycle.application.flow import CompleteInput, CompleteStepUseCase
from lightcycle.application.services.flow import FlowService
from lightcycle.domain.work import State
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.null_collaborators import NoopWorktrees

_GRAPH = (
    "entry: review\n\n"
    "nodes:\n"
    "  review  reviewer\n\n"
    "edges:\n"
    "  review  approved\n"
    "  review  rejected\n\n"
    "disposition:\n"
    "  rejected  abandoned\n"
)


class TestTerminalEdgeDisposition(unittest.TestCase):
    def _close_on(self, outcome):
        fs = FakeFs(metas={"reviewer": {"model": "sonnet"}}, workflow={"wf": _GRAPH})
        store = FakeStore()
        item = store.create_item("LC-1: ingest", "a description", workflow="wf", project="lightcycle")
        step = store.create_step(stage="review", role="agent", item=item)
        uc = CompleteStepUseCase(store, FlowService(fs, store), worktrees=NoopWorktrees(), config=None)

        uc.execute(CompleteInput(step=step, outcome=outcome))

        return store.get_node(item)

    def test_a_mapped_terminal_outcome_closes_the_item_with_that_disposition(self):
        closed = self._close_on("rejected")

        self.assertEqual(closed.state, State.DONE)
        self.assertEqual(closed.disposition, "abandoned")

    def test_an_unmapped_terminal_outcome_closes_the_item_completed(self):
        closed = self._close_on("approved")

        self.assertEqual(closed.state, State.DONE)
        self.assertEqual(closed.disposition, "completed")
