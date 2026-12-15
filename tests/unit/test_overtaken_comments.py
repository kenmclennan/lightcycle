import unittest

from lightcycle.application.errors import UseCaseError
from lightcycle.application.feedback.review_yield import ReviewYieldUseCase
from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.services.flow import FlowService
from lightcycle.application.work.close_item import (
    CloseItemInput,
    CloseItemUseCase,
    TeardownRefused,
)
from lightcycle.application.work.inbox import InboxInput, InboxUseCase
from lightcycle.application.work.overtaken_comments import OvertakenComments
from lightcycle.domain.work import State
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.support.null_collaborators import NoopWorktrees

_PR = "https://github.com/o/r/pull/7"
_OTHER_PR = "https://github.com/o/r/pull/8"


class _RefusingWorktrees(NoopWorktrees):
    def teardown_refusals(self, item, merged_prs=frozenset()):
        return ["uncommitted work"]


class _NoWorkflow:
    def workflow_for(self, node):
        return None


def _item(store):
    return store.create_item("a no-change spec", "a description", shortcode="LC")


def _plant_run(store, item, url):
    run = store.open_run(item, store.open_pass(item), None)
    store.set_pr(run, url)


def _feedback(store, item, keys, pr=None):
    step = store.create_step(stage="handle-feedback", role="agent", item=item)
    store.add_artifact(step, "admitted-comments", "\n".join(keys), internal=True)
    if pr:
        store.add_artifact(step, "feedback-pr", pr, internal=True)
    return step


def _waiting(store, step, keys):
    store.add_artifact(step, "waiting-comments", "\n".join(keys), internal=True)


def _close(store, item, worktrees=None):
    CloseItemUseCase(store, worktrees or NoopWorktrees()).execute(
        CloseItemInput(item=item, reason="closed", disposition="completed"))


def _notices(store):
    return [s for s in store.all_steps() if s.stage == "review-overtaken-comments"]


def _item_count(store):
    return len(store.all_items_including_done())


class TestOvertakenComments(unittest.TestCase):
    def test_closing_by_hand_files_a_step_the_inbox_shows(self):
        store = FakeStore()
        item = _item(store)
        _feedback(store, item, ["inline:11"], _PR)

        _close(store, item)

        rows = InboxUseCase(store, _NoWorkflow()).execute(InboxInput()).rows
        (notice,) = _notices(store)
        self.assertEqual([r.step.id for r in rows], [notice.id])

    def test_only_open_feedback_steps_are_reported(self):
        store = FakeStore()
        item = _item(store)
        handled = _feedback(store, item, ["inline:1"], _PR)
        store.complete_node(handled, "done")
        _feedback(store, item, ["inline:2"], _PR)

        _close(store, item)

        (notice,) = _notices(store)
        description = store.get_item(notice.item).description
        self.assertNotIn("inline:1", description)
        self.assertIn("inline:2", description)

    def test_two_open_feedback_steps_share_one_notice(self):
        store = FakeStore()
        item = _item(store)
        first = _feedback(store, item, ["inline:11", "review:13"], _PR)
        second = _feedback(store, item, ["mention:12"], _OTHER_PR)
        before = _item_count(store)

        _close(store, item)

        self.assertEqual(_item_count(store), before + 1)
        (notice,) = _notices(store)
        filed = store.get_item(notice.item)
        self.assertEqual(filed.title, "PR comments to check: o/r#7, o/r#8")
        self.assertEqual(
            filed.description.splitlines()[0],
            "Comments: inline:11 review:13 mention:12 (%s)" % item)
        for line in (
            "- inline:11 %s#discussion_r11 (step %s)" % (_PR, first),
            "- review:13 %s#pullrequestreview-13 (step %s)" % (_PR, first),
            "- mention:12 %s#issuecomment-12 (step %s)" % (_OTHER_PR, second),
        ):
            self.assertIn(line, filed.description.splitlines())

    def test_a_waiting_comment_is_named(self):
        store = FakeStore()
        item = _item(store)
        step = _feedback(store, item, ["inline:1"], _PR)
        _waiting(store, step, ["mention:2"])

        _close(store, item)

        (notice,) = _notices(store)
        lines = store.get_item(notice.item).description.splitlines()
        self.assertEqual(lines[0], "Comments: inline:1 mention:2 (%s)" % item)
        self.assertIn("- inline:1 %s#discussion_r1 (step %s)" % (_PR, step), lines)
        self.assertIn(
            "- mention:2 %s#issuecomment-2 (step %s, arrived while it was open)" % (_PR, step),
            lines)

    def test_a_key_in_both_lists_is_listed_once(self):
        store = FakeStore()
        item = _item(store)
        step = _feedback(store, item, ["inline:1"], _PR)
        _waiting(store, step, ["inline:1"])

        _close(store, item)

        (notice,) = _notices(store)
        lines = store.get_item(notice.item).description.splitlines()
        self.assertEqual([l for l in lines if l.startswith("- inline:1")],
                         ["- inline:1 %s#discussion_r1 (step %s)" % (_PR, step)])

    def test_a_step_with_only_waiting_comments_is_reported(self):
        store = FakeStore()
        item = _item(store)
        step = _feedback(store, item, [], _PR)
        _waiting(store, step, ["mention:2"])

        _close(store, item)

        self.assertEqual(len(_notices(store)), 1)

    def test_a_waiting_comment_with_no_recorded_pr_has_no_link(self):
        store = FakeStore()
        item = _item(store)
        _plant_run(store, item, _PR)
        step = _feedback(store, item, [])
        _waiting(store, step, ["mention:2"])

        _close(store, item)

        (notice,) = _notices(store)
        self.assertIn(
            "- mention:2 (step %s, arrived while it was open)" % step,
            store.get_item(notice.item).description.splitlines())

    def test_a_step_with_no_recorded_pr_lists_the_items_prs(self):
        store = FakeStore()
        item = _item(store)
        _plant_run(store, item, _PR)
        step = _feedback(store, item, ["inline:11"])

        _close(store, item)

        (notice,) = _notices(store)
        filed = store.get_item(notice.item)
        self.assertEqual(filed.title, "PR comments to check: o/r#7")
        self.assertIn("PR: %s" % _PR, filed.description.splitlines())
        self.assertIn("- inline:11 (step %s)" % step, filed.description.splitlines())

    def test_an_item_with_no_open_feedback_step_files_nothing(self):
        store = FakeStore()
        item = _item(store)
        store.create_step(stage="build", role="agent", item=item)
        before = _item_count(store)

        _close(store, item)

        self.assertEqual(store.get_node(item).state, "done")
        self.assertEqual(_item_count(store), before)

    def test_a_refused_close_files_nothing(self):
        store = FakeStore()
        item = _item(store)
        step = _feedback(store, item, ["inline:11"], _PR)
        before = _item_count(store)

        with self.assertRaises(TeardownRefused):
            _close(store, item, _RefusingWorktrees())

        self.assertEqual(_item_count(store), before)
        self.assertNotEqual(store.get_node(step).state, State.DONE)

    def test_the_notice_closes_done_and_closes_its_item(self):
        store = FakeStore()
        item = _item(store)
        _feedback(store, item, ["inline:11"], _PR)
        _close(store, item)
        (notice,) = _notices(store)
        complete = CompleteStepUseCase(
            store, FlowService(FakeFs({}), store), worktrees=NoopWorktrees(), config=None)

        with self.assertRaises(UseCaseError):
            complete.execute(CompleteInput(step=notice.id, outcome="dealt"))
        complete.execute(CompleteInput(step=notice.id, outcome="done"))

        self.assertEqual(store.get_node(notice.id).state, "done")
        self.assertEqual(store.get_node(notice.item).state, "done")
        self.assertEqual(store.get_node(notice.item).disposition, "completed")

    def test_the_notice_step_is_left_out_of_review_yield(self):
        store = FakeStore()
        item = _item(store)
        _feedback(store, item, ["inline:11"], _PR)
        notice = OvertakenComments(store).file(item)
        store.complete_node(notice, "done")

        report = ReviewYieldUseCase(store, _NoWorkflow()).execute(None)

        self.assertEqual(report["unresolved_steps"], 0)
        self.assertEqual(report["undeclared_steps"], 0)


if __name__ == "__main__":
    unittest.main()
