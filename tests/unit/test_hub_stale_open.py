import unittest
from unittest import mock

from lightcycle.adapters.tui.hub import NodeHubScreen
from lightcycle.application.flow.unblock_step import UnblockStepUseCase
from lightcycle.ports.store import NodeNotFoundError
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import launch, make_test_container


class TestStaleHubOpen(unittest.TestCase):
    def _session(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.pause()
        return session

    def _notices(self, session):
        return [n.message for n in session.app._notifications]

    def test_open_hub_from_stale_row_notifies_and_stays_on_the_list(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        session = self._session(store)
        store.delete(step)

        session.run(lambda: session.app._open_hub(step))
        session.pause()

        self.assertNotIsInstance(session.app.screen, NodeHubScreen)
        notices = self._notices(session)
        self.assertEqual(len(notices), 1)
        self.assertIn(step, notices[0])

    def test_open_hub_from_live_row_pushes_the_hub(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        session = self._session(store)

        session.run(lambda: session.app._open_hub(item))
        session.pause()

        self.assertIsInstance(session.app.screen, NodeHubScreen)
        self.assertEqual(session.app.screen._node_id, item)

    def test_jump_to_stale_node_from_open_hub_notifies_and_keeps_the_hub(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        session = self._session(store)
        session.run(lambda: session.app._open_hub(item))
        session.pause()
        store.delete(step)

        session.run(lambda: session.app.screen.switch_at(step))
        session.pause()

        self.assertIsInstance(session.app.screen, NodeHubScreen)
        self.assertEqual(session.app.screen._node_id, item)
        self.assertEqual(len(self._notices(session)), 1)

    def test_resume_on_replaced_step_leaves_to_the_parent_item(self):
        store = FakeStore()
        item = store.create_item("Item", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        session = self._session(store)
        session.run(lambda: session.app._open_hub(step))
        session.pause()
        screen = session.app.screen

        with mock.patch.object(screen, "_fetch_node", return_value=mock.Mock(type="step", park=True)), \
                mock.patch.object(UnblockStepUseCase, "execute", side_effect=NodeNotFoundError(step)):
            store.delete(step)
            session.run(screen.action_resume)
            session.pause()
            session.pause()

        self.assertIsInstance(session.app.screen, NodeHubScreen)
        self.assertEqual(session.app.screen._node_id, item)
