import unittest

from lightcycle.adapters.tui.hub import NodeHubScreen
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import launch, make_test_container


class TestNodeHubMissingNode(unittest.TestCase):
    def _open_hub(self, store, node_id):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        screen = NodeHubScreen(session.app.container, node_id, session.app._now)
        session.run(lambda: session.app.push_screen(screen))
        session.pause()
        session.pause()
        return session

    def test_poll_after_viewed_step_is_deleted_switches_to_parent_item(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        session = self._open_hub(store, step)
        self.assertEqual(session.app.screen._node_id, step)

        store.delete(step)
        session.run(session.app.screen.poll_refresh)
        session.pause()
        session.pause()

        self.assertIsInstance(session.app.screen, NodeHubScreen)
        self.assertEqual(session.app.screen._node_id, item)
        notices = [n.message for n in session.app._notifications]
        self.assertEqual(len(notices), 1)
        self.assertIn(step, notices[0])
        self.assertIn("replaced", notices[0])

    def test_poll_after_viewed_item_is_deleted_closes_the_hub(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        session = self._open_hub(store, item)

        store.delete(item)
        session.run(session.app.screen.poll_refresh)
        session.pause()

        self.assertNotIsInstance(session.app.screen, NodeHubScreen)
