import unittest

from lightcycle.application.flow.complete_step import RouteUnavailable
from lightcycle.domain.work import State
from lightcycle.domain.work.refused_route import REFUSED_ROUTE
from tests.unit.test_feedback_routed_close import close, world


class TestCompleteAfterTheWatchedGateIsDeleted(unittest.TestCase):
    def test_a_step_whose_watched_gate_was_replaced_can_close(self):
        store, item, gate, fb = world()
        store.add_artifact(fb, REFUSED_ROUTE, "rework", internal=True)
        store.delete(gate)
        store.set_watched_step(fb, gate)

        close(store, fb, "done", "nothing to change")

        self.assertEqual(store.get_node(fb).state, State.DONE)

    def test_routing_to_a_deleted_watched_step_raises_route_unavailable(self):
        store, item, gate, fb = world()
        store.delete(gate)
        store.set_watched_step(fb, gate)

        with self.assertRaises(RouteUnavailable):
            close(store, fb, "rework", "fix the thing")

        self.assertEqual(store.get_node(fb).state, State.RUNNING)
