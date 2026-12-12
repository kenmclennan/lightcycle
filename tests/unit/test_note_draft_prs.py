import unittest

from lightcycle.application.pool.note_draft_prs import NoteDraftPrsUseCase
from lightcycle.application.pool.pr_sync_reads import PrSyncReads
from tests.support.fake_fs import flow_from_metas
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.unit.test_dispatch_pr_feedback import _FlowAdapter, plant_pr

_FLOW = flow_from_metas({
    "watcher": {
        "model": "sonnet", "step": "watch-step",
        "routes": {"merged": "done-step"}, "on_pr_merge": "merged",
    },
})

_PR = "https://github.com/acme/widget/pull/9"


class _Failing(FakeGitHub):
    def __init__(self, failing=(), **kw):
        super().__init__(**kw)
        self.failing = set(failing)

    def pr_sync_state(self, pr):
        if pr in self.failing:
            from lightcycle.ports.github import ReadFailure
            return ReadFailure(1, "boom")
        return super().pr_sync_state(pr)


class _Rig:
    def __init__(self, drafts=()):
        self.github = _Failing(draft_prs=drafts)
        self.store = FakeStore()
        self.item = self.store.create_item("feature", "d")
        plant_pr(self.store, self.item, _PR)
        self.step = self.store.create_step(stage="watch-step", role="agent", item=self.item)
        self.uc = NoteDraftPrsUseCase(self.store, self.github, _FlowAdapter(_FLOW))

    def run(self):
        return self.uc.execute(PrSyncReads(self.github))

    def lines(self):
        notes = self.store.get_node(self.step).notes or ""
        return [l for l in notes.splitlines() if l.startswith("draft-pr:")]


class TestNoteDraftPrs(unittest.TestCase):
    def test_the_note_clears_when_the_pr_is_ready(self):
        rig = _Rig(drafts={_PR})
        rig.run()
        self.assertEqual(len(rig.lines()), 1)

        rig.github._draft_prs.clear()
        rig.run()

        self.assertEqual(rig.lines(), [])

    def test_a_draft_single_pr_is_noted(self):
        rig = _Rig(drafts={_PR})

        rig.run()

        (line,) = rig.lines()
        self.assertIn(_PR, line)

    def test_an_unread_pr_leaves_the_note_alone(self):
        rig = _Rig(drafts={_PR})
        rig.run()
        before = rig.lines()
        self.assertEqual(len(before), 1)
        rig.github.failing = {_PR}

        rig.run()

        self.assertEqual(rig.lines(), before)

    def test_the_same_draft_is_not_noted_twice(self):
        rig = _Rig(drafts={_PR})

        rig.run()
        rig.run()

        (line,) = rig.lines()
        self.assertNotIn("x2", line)

    def test_no_gate_hold_is_placed(self):
        rig = _Rig(drafts={_PR})

        rig.run()

        self.assertEqual(len(rig.lines()), 1)
        self.assertEqual(
            [a for a in rig.store.item_artifacts(rig.step) if a.type == "gate-hold"], [])
