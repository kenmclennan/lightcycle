import unittest

from lightcycle.domain.work import State
from tests.support.fake_github import FakeGitHub
from tests.unit import test_detect_head_moved as head_moved
from tests.unit import test_dispatch_pr_feedback as feedback
from tests.unit.test_gate_hold_watchers import _held_lines, _hold, _release


class TestConflictHeld(unittest.TestCase):
    def test_a_conflict_on_a_held_gate_is_noted_once_and_not_routed(self):
        url = "https://github.com/x/y/pull/911"
        store, item, step, _, uc = feedback.TestMonitorPrsConflict()._setup(
            url, FakeGitHub(conflicted_prs={url}))
        _hold(store, step)

        first = uc.execute()
        notes = store.get_node(step).notes
        uc.execute()

        self.assertEqual(first.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, State.DONE)
        self.assertEqual(
            [l.split(" (x")[0] for l in _held_lines(store, step)],
            ["held: PR conflicts with the base branch (would route to fix-step)"])
        self.assertEqual(store.get_node(step).notes, notes)
        self.assertEqual(len(store.all_nodes()), 2)

    def test_release_lets_the_next_tick_route_the_conflict(self):
        url = "https://github.com/x/y/pull/912"
        store, item, step, _, uc = feedback.TestMonitorPrsConflict()._setup(
            url, FakeGitHub(conflicted_prs={url}))
        _hold(store, step)
        uc.execute()

        _release(store, step)
        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")
        self.assertEqual(_held_lines(store, step), [])


class TestFeedbackHeld(unittest.TestCase):
    def _case(self):
        url = "https://github.com/x/y/pull/921"
        case = feedback.TestMonitorPrsFeedback()
        gh = FakeGitHub(
            push_time=1000.0, timed_comments=[case._mention_comment(1500.0)])
        return case._setup(url, gh), case

    def test_feedback_on_a_held_gate_opens_nothing_and_notes_once(self):
        (store, item, step, _, uc), case = self._case()
        _hold(store, step)

        first = uc.execute()
        notes = store.get_node(step).notes
        uc.execute()

        self.assertEqual(first.reworked, [])
        self.assertEqual(case._spawned_feedback_steps(store, step), [])
        self.assertIsNone(store.current_run(item, None).comments_dispatched_through)
        self.assertEqual(
            [l.split(" (x")[0] for l in _held_lines(store, step)],
            ["held: PR has outstanding feedback (would open handle-feedback)"])
        self.assertEqual(store.get_node(step).notes, notes)

    def test_release_lets_the_next_tick_open_the_feedback_step(self):
        (store, item, step, _, uc), case = self._case()
        _hold(store, step)
        uc.execute()

        _release(store, step)
        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        self.assertEqual(len(case._spawned_feedback_steps(store, step)), 1)
        self.assertEqual(_held_lines(store, step), [])


class TestHeadMovedHeld(unittest.TestCase):
    def _moved(self):
        url = head_moved._pr(931)
        h = head_moved._Harness({url: "bbb"})
        item = h.item_with_pr(url)
        h.ci_round(item, "passed", "aaa")
        return h, item, h.gate(item)

    def test_a_moved_head_on_a_held_gate_is_noted_once_and_not_routed(self):
        h, item, gate = self._moved()
        _hold(h.store, gate)

        first = h.run()
        notes = h.store.get_node(gate).notes
        h.run()

        self.assertEqual(first.head_moved, [])
        self.assertNotEqual(h.state(gate), "done")
        self.assertEqual(
            [l.split(" (x")[0] for l in _held_lines(h.store, gate)],
            ["held: PR head moved (would route to ci-step)"])
        self.assertEqual(h.store.get_node(gate).notes, notes)

    def test_release_lets_the_next_tick_route_the_move(self):
        h, item, gate = self._moved()
        _hold(h.store, gate)
        h.run()

        _release(h.store, gate)
        result = h.run()

        self.assertEqual(result.head_moved, [item])
        self.assertEqual(_held_lines(h.store, gate), [])

    def test_a_held_gate_with_no_baseline_still_records_one(self):
        url = head_moved._pr(932)
        h = head_moved._Harness({url: "aaa"})
        item = h.item_with_pr(url)
        gate = h.store.create_step(stage="watch-step", role="human", item=item)
        _hold(h.store, gate)

        h.run()
        h.github._head_shas[url] = "bbb"
        h.run()

        self.assertEqual(head_moved._value(h.store, gate, head_moved.PR_HEAD_SHA), "aaa")
        _release(h.store, gate)
        self.assertEqual(h.run().head_moved, [item])
