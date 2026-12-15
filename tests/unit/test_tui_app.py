from tests.support.store_seed import seed_day_summary_claim, seed_usage
import asyncio
import datetime
import os
import threading
import time
import unittest
from unittest.mock import patch

from textual.css.query import NoMatches
from textual.widgets import DataTable, Input, Markdown, Static

from lightcycle import __version__
from lightcycle.container import Container
from lightcycle.application.work.done import CATEGORY_ALL
from lightcycle.adapters.tui.app import (
    BACKLOG_COLUMNS,
    DATA_COLUMNS,
    POLL_INTERVAL_SECONDS,
    POOL_START_TIMEOUT_SECONDS,
    PRIORITY_CONTINUATION_INDENT,
    BacklogFilterInput,
    BacklogTable,
    BacklogView,
    DoneFilterInput,
    DoneTable,
    DoneView,
    LightcycleApp,
    PickerOption,
    PoolPromptScreen,
    PriorityTable,
    ProjectFilterPicker,
    DayFilterPicker,
    ShortcutBar,
    TabStrip,
    ReportView,
    StatusBar,
    _tui_metric_line,
)
from lightcycle.application.flow.engine_steps import RETRO_ORIGIN_LABEL, SUMMARY_ORIGIN_LABEL
from lightcycle.adapters.tui.design_system import (
    BACKLOG_EMPTY_SHORTCUTS,
    BACKLOG_FILTERED_EMPTY_SHORTCUTS,
    BACKLOG_SEARCH_EMPTY_SHORTCUTS,
    BACKLOG_SEARCH_SHORTCUTS,
    BACKLOG_SHORTCUTS,
    COLOURS,
    ACTIVE_GLYPH_FRAMES,
    CURSOR_GLYPH,
    DEPENDENCY_BLOCKED_EXTRA_GLYPH,
    DONE_EMPTY_SHORTCUTS,
    DONE_FILTERED_EMPTY_SHORTCUTS,
    DONE_SEARCH_EMPTY_SHORTCUTS,
    DONE_SEARCH_SHORTCUTS,
    DONE_SHORTCUTS,
    FOOTER_GLYPHS,
    GLOBAL_SHORTCUTS,
    STATE_GLYPHS,
    REPORT_SHORTCUTS,
    SEARCH_MIN_WIDTH,
)
from lightcycle.adapters.tui.row_grid import (
    FLEXIBLE_MINIMUM, atomic_column_width, scrollbar_reservation_width,
)
from lightcycle.application.inspect import DoctorReport
from lightcycle.application.setup import UpgradeResponse
from lightcycle.application.work.report import ReportInput, ReportUseCase
from lightcycle.domain.health import Problem
from lightcycle.domain.work import DayFilter, State
from tests.support.fake_machine import FakeMachine
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.filter_block import block_rows, block_text, last_text_row
from tests.support.tui_harness import (
    row_key, FakeBreakerPort, FakeLock, FakeSpawner, HermeticTuiConfig, launch,
    make_test_container,
)
from tests.support.step_factory import create_owned_step

HANG_GUARD_SECONDS = 60


def _cell_text(value):
    return value.plain if hasattr(value, "plain") else value


def _cell(session, row_id, column):
    table = session.app.query_one(DataTable)
    return _cell_text(table.get_cell(row_key(session, row_id), column))


def _row_order(session):
    table = session.app.query_one(DataTable)
    return [row.key.value for row in table.ordered_rows]


def _rendered_segment(session, widget_id):
    widget = session.app.query_one(widget_id, Static)
    strip = widget.render_line(0)
    text = "".join(segment.text for segment in strip)
    style = None
    for segment in strip:
        if segment.text.strip():
            style = segment.style
            break
    return widget, text, style


def _colour_of(style):
    return style.color.get_truecolor().hex.lower()


def _painted_row(session, y):
    return session.app.screen._compositor.render_strips()[y]


def _painted_spans(strip):
    x = 0
    spans = []
    for segment in strip:
        text = segment.text
        if text.strip():
            style = segment.style
            colour = _colour_of(style) if style is not None and style.color is not None else None
            spans.append((x, x + len(text) - 1, colour))
        x += len(text)
    return spans


class TestPollInterval(unittest.TestCase):
    def test_is_ten_seconds(self):
        self.assertEqual(POLL_INTERVAL_SECONDS, 10)


class TestDashboardScaffold(unittest.TestCase):
    def _launch(self, **kwargs):
        session = launch(make_test_container(**kwargs))
        self.addCleanup(session.close)
        return session

    def test_status_bar_populates_same_frame_as_priority_list(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")

        session = self._launch(store=store)

        table = session.app.query_one(DataTable)
        self.assertGreater(table.row_count, 0)

        session.app.query_one(StatusBar)
        _, version_text, _ = _rendered_segment(session, "#status-version")
        self.assertNotEqual(version_text.strip(), "")

    def test_priority_list_is_not_truncated_to_ten(self):
        store = FakeStore()
        ids = [create_owned_step(store, "t%d" % i, stage="build", role="agent") for i in range(12)]

        session = self._launch(store=store)

        table = session.app.query_one(DataTable)
        self.assertEqual(table.row_count, 12)
        for tid in ids:
            self.assertIn(row_key(session, tid), table.rows)

    def test_header_row_is_not_shown(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")

        session = self._launch(store=store)

        table = session.app.query_one(DataTable)
        self.assertFalse(table.show_header)

    def test_column_render_widths_account_for_cell_padding_and_fit_the_frame(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")

        session = self._launch(store=store)

        table = session.app.query_one(DataTable)
        total_render_width = sum(
            column.get_render_width(table) for column in table.columns.values()
        )
        self.assertLessEqual(total_render_width, table.size.width)

    def test_pre_refresh_frame_hides_the_priority_list_and_the_empty_state(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")

        with patch.object(LightcycleApp, "_refresh") as refresh:
            session = launch(make_test_container(store=store))
        self.addCleanup(session.close)

        refresh.assert_called_once_with()
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertFalse(session.app.query_one("#empty-state", Static).display)
        self.assertFalse(session.app.query_one("#priority-list-floor", Static).display)
        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(DoneView).display)


class TestNeedsAttentionGroup(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store), size=(120, 24))
        self.addCleanup(session.close)
        return session

    def test_inbox_row_renders_above_active_and_queued(self):
        store = FakeStore()
        inbox = create_owned_step(store, "inbox item", stage="triage", role="human")
        active = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(active, "worker-1")

        session = self._launch(store)

        order = _row_order(session)
        self.assertLess(order.index(row_key(session, inbox)), order.index(row_key(session, active)))

    def test_parked_human_gate_renders_the_escalation_glyph_not_the_gate_glyph(self):
        store = FakeStore()
        gate = create_owned_step(store, "gate item", stage="code-await-merge", role="human")
        store.update_metadata(
            gate, {"reason": "merged-phase release refused: worktree /w has uncommitted paths: a.py",
                   "needs": "commit, push or discard the work named; the release is retried on the next tick and clears this on success"}
        )

        session = self._launch(store)

        icon = session.app.query_one(DataTable).get_cell(row_key(session, gate), "icon")
        self.assertEqual(icon.plain, STATE_GLYPHS["escalation"].glyph)
        self.assertEqual(icon.style, COLOURS["red"])

    def test_inbox_row_shows_single_icon_and_current_step_styled_amber(self):
        store = FakeStore()
        inbox = create_owned_step(store, "inbox item", stage="code-await-merge", role="human")

        session = self._launch(store)

        self.assertEqual(_cell(session, inbox, "step"), "code-await-merge")
        table = session.app.query_one(DataTable)
        icon = table.get_cell(row_key(session, inbox), "icon")
        self.assertEqual(icon.plain, STATE_GLYPHS["gate"].glyph)
        self.assertEqual(icon.style, COLOURS["amber"])
        step_cell = table.get_cell(row_key(session, inbox), "step")
        self.assertEqual(step_cell.style, COLOURS["amber"])

    def test_needs_attention_row_with_long_title_wraps(self):
        store = FakeStore()
        step = create_owned_step(store, "word " * 60, stage="triage", role="human")

        session = self._launch(store)

        table = session.app.query_one(DataTable)
        key = row_key(session, step)
        row = next(r for r in table.ordered_rows if r.key.value == key)
        self.assertGreater(row.height, 1)


class TestActiveGroup(unittest.TestCase):
    def _launch(self, store, now=None):
        session = launch(make_test_container(store=store), now=now)
        self.addCleanup(session.close)
        return session

    def test_active_row_shows_step_colour_and_elapsed_time(self):
        claimed_at = datetime.datetime(2026, 1, 1, 12, 0, 0)
        rendered_at = datetime.datetime(2026, 1, 1, 12, 14, 0)
        store = FakeStore(now=lambda: claimed_at.isoformat())
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)
        store.accrue_active_seconds([tid], 840)

        session = self._launch(store, now=lambda: rendered_at)

        self.assertEqual(_cell(session, tid, "step"), "build")
        self.assertEqual(_cell(session, tid, "time"), "14m")
        table = session.app.query_one(DataTable)
        icon = table.get_cell(row_key(session, tid), "icon")
        self.assertIn(icon.plain, ACTIVE_GLYPH_FRAMES)
        self.assertEqual(icon.style, COLOURS["cyan"])

    def test_second_poll_updates_only_time_cell_without_full_rebuild(self):
        clock = {"now": datetime.datetime(2026, 1, 1, 12, 0, 0)}
        store = FakeStore(now=lambda: clock["now"].isoformat())
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        clock["now"] = datetime.datetime(2026, 1, 1, 12, 1, 0)
        session = self._launch(store, now=lambda: clock["now"])
        table = session.app.query_one(DataTable)
        row_count_before = table.row_count
        order_before = _row_order(session)
        time_before = _cell(session, tid, "time")

        clock["now"] = datetime.datetime(2026, 1, 1, 12, 2, 0)
        store.accrue_active_seconds([tid], 60)
        session.poll_tick()

        self.assertEqual(table.row_count, row_count_before)
        self.assertEqual(_row_order(session), order_before)
        self.assertNotEqual(_cell(session, tid, "time"), time_before)

    def test_poll_widens_time_column_when_elapsed_outgrows_built_width(self):
        claimed_at = datetime.datetime(2026, 1, 1, 12, 0, 0)
        clock = {"now": claimed_at + datetime.timedelta(minutes=9)}
        store = FakeStore(now=lambda: claimed_at.isoformat())
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)
        store.accrue_active_seconds([tid], 9 * 60)

        session = self._launch(store, now=lambda: clock["now"])
        table = session.app.query_one(DataTable)
        self.assertEqual(_cell(session, tid, "time"), "9m")
        self.assertEqual(table.columns.get("time").width, 2)

        store.accrue_active_seconds([tid], 2 * 60)
        clock["now"] = claimed_at + datetime.timedelta(minutes=11)
        session.poll_tick()

        self.assertEqual(_cell(session, tid, "time"), "11m")
        self.assertEqual(table.columns.get("time").width, 3)
        rendered = "".join(segment.text for segment in table.render_line(0))
        self.assertIn("11m", rendered)

    def test_poll_widens_cost_column_when_rollup_outgrows_built_width(self):
        claimed_at = datetime.datetime(2026, 1, 1, 12, 0, 0)
        clock = {"now": claimed_at + datetime.timedelta(minutes=9)}
        store = FakeStore(now=lambda: claimed_at.isoformat())
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)
        seed_usage(store, tid, 0, 0, 0, 0, 1.0, "list", None)

        session = self._launch(store, now=lambda: clock["now"])
        table = session.app.query_one(DataTable)
        self.assertEqual(_cell(session, tid, "cost"), "$1.00")
        self.assertEqual(table.columns.get("cost").width, 5)

        seed_usage(store, tid, 0, 0, 0, 0, 11.0, "list", None)
        clock["now"] = claimed_at + datetime.timedelta(minutes=11)
        session.poll_tick()

        self.assertEqual(_cell(session, tid, "cost"), "$12.00")
        self.assertEqual(table.columns.get("cost").width, 6)
        rendered = "".join(segment.text for segment in table.render_line(0))
        self.assertIn("$12.00", rendered)

    def test_resize_after_poll_measures_the_widened_time_column(self):
        claimed_at = datetime.datetime(2026, 1, 1, 12, 0, 0)
        clock = {"now": claimed_at + datetime.timedelta(minutes=9)}
        store = FakeStore(now=lambda: claimed_at.isoformat())
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)
        store.accrue_active_seconds([tid], 9 * 60)

        session = self._launch(store, now=lambda: clock["now"])
        table = session.app.query_one(DataTable)

        store.accrue_active_seconds([tid], 2 * 60)
        clock["now"] = claimed_at + datetime.timedelta(minutes=11)
        session.poll_tick()
        session.resize(100, 24)

        self.assertEqual(table.columns.get("time").width, 3)
        rendered = "".join(segment.text for segment in table.render_line(0))
        self.assertIn("11m", rendered)

    def test_active_row_rests_on_the_black_diamond(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)

        icon = session.app.query_one(DataTable).get_cell(row_key(session, tid), "icon")
        self.assertEqual(icon.plain, "◆")

    def test_active_glyph_pulses_through_four_frames_and_returns_to_rest(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        table = session.app.query_one(DataTable)

        timer = session.app._active_glyph_timer
        timer.pause()
        frames = []
        for _ in range(4):
            session.run(session.app._tick_active_glyph)
            frames.append(table.get_cell(row_key(session, tid), "icon").plain)
        timer.resume()

        self.assertEqual(frames, ["◈", "◇", "◈", "◆"])

    def test_active_glyph_animation_does_not_run_without_an_active_row(self):
        store = FakeStore()
        create_owned_step(store, "queued item", stage="build", role="agent")

        session = self._launch(store)

        self.assertIsNone(session.app._active_glyph_timer)

    def test_active_glyph_animation_stops_and_resumes_with_view_toggle(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        for _ in range(3):
            session.press("]")
            self.assertIsNone(session.app._active_glyph_timer)

        session.press("]")
        self.assertIsNotNone(session.app._active_glyph_timer)

    def test_poll_does_not_revert_an_in_flight_pulse(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        table = session.app.query_one(DataTable)

        session.run(session.app._tick_active_glyph)
        ticked = table.get_cell(row_key(session, tid), "icon").plain
        self.assertNotEqual(ticked, "◆")

        session.poll_tick()

        self.assertEqual(table.get_cell(row_key(session, tid), "icon").plain, ticked)

    def test_tick_active_glyph_is_a_no_op_when_the_table_is_not_mounted(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        with patch.object(LightcycleApp, "query_one", side_effect=NoMatches("PriorityTable")):
            session.run(session.app._tick_active_glyph)

    def test_active_glyph_animation_does_not_run_at_the_floor(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        session.app._priority_floor = True
        session.run(session.app._sync_active_glyph_animation)

        self.assertIsNone(session.app._active_glyph_timer)

    def test_active_glyph_animation_does_not_run_pending_a_deferred_rebuild(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        session.app._priority_needs_rebuild = True
        session.run(session.app._sync_active_glyph_animation)

        self.assertIsNone(session.app._active_glyph_timer)

    def test_active_glyph_animation_restarts_after_floor_recovers_on_width_refresh(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        session.app._priority_floor = True
        session.app._active_glyph_timer.stop()
        session.app._active_glyph_timer = None

        session.run(session.app.refresh_priority_layout)

        self.assertIsNotNone(session.app._active_glyph_timer)

    def test_active_glyph_animation_stops_when_hub_screen_is_pushed(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        item = store.create_item("active item", "a description")
        tid = store.create_step(stage="build", role="agent", item=item)
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        session.run(
            lambda: session.app.push_screen(
                NodeHubScreen(session.app.container, item, session.app._now)
            )
        )
        session.pause()

        self.assertIsNone(session.app._active_glyph_timer)

    def test_active_glyph_animation_resumes_when_hub_screen_is_popped(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        item = store.create_item("active item", "a description")
        tid = store.create_step(stage="build", role="agent", item=item)
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        self.assertIsNotNone(session.app._active_glyph_timer)

        session.run(
            lambda: session.app.push_screen(
                NodeHubScreen(session.app.container, item, session.app._now)
            )
        )
        session.pause()
        self.assertIsNone(session.app._active_glyph_timer)

        session.run(session.app.pop_screen)
        session.pause()

        self.assertIsNotNone(session.app._active_glyph_timer)

    def test_bracket_forward_cycles_the_hub_tab_instead_of_leaving_the_screen(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        item = store.create_item("an item", "a description")

        session = self._launch(store)
        session.run(
            lambda: session.app.push_screen(
                NodeHubScreen(session.app.container, item, session.app._now)
            )
        )
        session.pause()

        hub = session.app.screen
        self.assertIsInstance(hub, NodeHubScreen)
        self.assertEqual(hub._active_tab, "description")

        session.press("]")

        self.assertIs(session.app.screen, hub)
        self.assertEqual(hub._active_tab, "outputs")

        session.press("[")

        self.assertIs(session.app.screen, hub)
        self.assertEqual(hub._active_tab, "description")

    def test_tab_leaves_the_hub_without_changing_the_view(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        item = store.create_item("an item", "a description")

        session = self._launch(store)
        session.run(
            lambda: session.app.push_screen(
                NodeHubScreen(session.app.container, item, session.app._now)
            )
        )
        session.pause()

        hub = session.app.screen
        self.assertIsInstance(hub, NodeHubScreen)

        session.press("tab")

        self.assertIsNot(session.app.screen, hub)
        self.assertEqual(session.app._view, "priority")


class TestQueuedGroup(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store), size=(120, 24))
        self.addCleanup(session.close)
        return session

    def test_queued_row_renders_below_active_with_own_icon_and_next_step(self):
        store = FakeStore()
        active = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(active, "worker-1")
        queued = create_owned_step(store, "queued item", stage="build", role="agent")

        session = self._launch(store)

        order = _row_order(session)
        self.assertLess(order.index(row_key(session, active)), order.index(row_key(session, queued)))
        self.assertEqual(_cell(session, queued, "step"), "build")
        table = session.app.query_one(DataTable)
        icon = table.get_cell(row_key(session, queued), "icon")
        self.assertEqual(icon.plain, STATE_GLYPHS["queued"].glyph)

    def test_queued_step_transitioning_to_active_moves_group(self):
        store = FakeStore()
        queued = create_owned_step(store, "queued item", stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        icon_before = table.get_cell(row_key(session, queued), "icon").plain
        self.assertEqual(icon_before, STATE_GLYPHS["queued"].glyph)

        store.assign(queued, "worker-1")
        store.update_state(queued, State.RUNNING)
        session.poll_tick()

        icon_after = table.get_cell(row_key(session, queued), "icon").plain
        self.assertIn(icon_after, ACTIVE_GLYPH_FRAMES)

    def test_dependency_held_step_appears_in_queued_group_with_dim_chain_glyph(self):
        store = FakeStore()
        blocker = create_owned_step(store, "blocker", stage="build", role="agent")
        blocked = create_owned_step(store, "blocked item", stage="build", role="agent", deps=[blocker])

        session = self._launch(store)

        self.assertEqual(_cell(session, blocked, "step"), "blocked ·\n%s\n " % blocker)
        table = session.app.query_one(DataTable)
        icon = table.get_cell(row_key(session, blocked), "icon")
        self.assertIn(STATE_GLYPHS["queued"].glyph, icon.plain)
        self.assertIn("⊣", icon.plain)
        self.assertNotIn(STATE_GLYPHS["gate"].glyph, icon.plain)
        self.assertNotIn(STATE_GLYPHS["escalation"].glyph, icon.plain)
        step_cell = table.get_cell(row_key(session, blocked), "step")
        self.assertEqual(step_cell.style, COLOURS["dim"])


class TestProjectColumn(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_step_with_registered_project_renders_it_in_cyan(self):
        store = FakeStore()
        item = store.create_item("story", "a description", project="lightcycle")
        store.create_step(stage="build", role="agent", item=item)

        session = self._launch(store)

        table = session.app.query_one(DataTable)
        cell = table.get_cell(row_key(session, item), "project")
        self.assertEqual(cell.plain, "lightcycle")
        self.assertEqual(cell.style, COLOURS["cyan"])

    def test_step_with_no_registered_project_renders_blank(self):
        store = FakeStore()
        step = create_owned_step(store, "build", stage="build", role="agent")

        session = self._launch(store)

        self.assertEqual(_cell(session, step, "project"), "")

    def test_step_with_slash_qualified_project_renders_the_short_label(self):
        store = FakeStore()
        item = store.create_item("story", "a description", project="kenmclennan/lightcycle")
        store.create_step(stage="build", role="agent", item=item)

        session = self._launch(store)

        table = session.app.query_one(DataTable)
        cell = table.get_cell(row_key(session, item), "project")
        self.assertEqual(cell.plain, "lightcycle")
        self.assertEqual(cell.style, COLOURS["cyan"])


class TestCursorColumn(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_selected_row_shows_leading_cursor_glyph(self):
        store = FakeStore()
        first = create_owned_step(store, "first", stage="build", role="agent")
        create_owned_step(store, "second", stage="build", role="agent")

        session = self._launch(store)

        table = session.app.query_one(DataTable)
        first_cursor = table.get_cell(row_key(session, first), "cursor")
        self.assertEqual(first_cursor.plain, CURSOR_GLYPH.glyph)
        self.assertEqual(first_cursor.style, COLOURS[CURSOR_GLYPH.colour])

    def test_cursor_glyph_follows_the_selection(self):
        store = FakeStore()
        first = create_owned_step(store, "first", stage="build", role="agent")
        second = create_owned_step(store, "second", stage="build", role="agent")

        session = self._launch(store)
        session.press("down")

        table = session.app.query_one(DataTable)
        self.assertEqual(_cell_text(table.get_cell(row_key(session, first), "cursor")), "")
        self.assertEqual(table.get_cell(row_key(session, second), "cursor").plain, CURSOR_GLYPH.glyph)


class TestCursorColumnSurvivesCheapPaths(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_cheap_poll_leaves_the_cursor_column_unchanged(self):
        store = FakeStore()
        first = create_owned_step(store, "first", stage="build", role="agent")
        create_owned_step(store, "second", stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        self.assertEqual(table.get_cell(row_key(session, first), "cursor").plain, CURSOR_GLYPH.glyph)

        session.poll_tick()

        self.assertEqual(table.get_cell(row_key(session, first), "cursor").plain, CURSOR_GLYPH.glyph)

    def test_tick_active_glyph_leaves_the_cursor_column_unchanged(self):
        store = FakeStore()
        tid = create_owned_step(store, "active item", stage="build", role="agent")
        store.assign(tid, "worker-1")
        store.update_state(tid, State.RUNNING)

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        self.assertEqual(table.get_cell(row_key(session, tid), "cursor").plain, CURSOR_GLYPH.glyph)

        session.run(session.app._tick_active_glyph)

        self.assertEqual(table.get_cell(row_key(session, tid), "cursor").plain, CURSOR_GLYPH.glyph)


class TestScroll(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_down_moves_cursor_row_by_row(self):
        store = FakeStore()
        for i in range(30):
            create_owned_step(store, "q%d" % i, stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        self.assertEqual(table.cursor_row, 0)
        session.press("down")
        self.assertEqual(table.cursor_row, 1)

    def test_up_does_not_wrap_past_first_row(self):
        store = FakeStore()
        for i in range(5):
            create_owned_step(store, "q%d" % i, stage="build", role="agent")

        session = self._launch(store)
        session.press("up")
        table = session.app.query_one(DataTable)
        self.assertEqual(table.cursor_row, 0)

    def test_ctrl_d_then_ctrl_u_moves_by_page_and_back(self):
        store = FakeStore()
        for i in range(60):
            create_owned_step(store, "q%d" % i, stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        session.press("ctrl+d")
        self.assertGreater(table.cursor_row, 0)
        session.press("ctrl+u")
        self.assertEqual(table.cursor_row, 0)

    def test_ctrl_d_moves_the_same_amount_as_page_down(self):
        def build_store():
            store = FakeStore()
            for i in range(60):
                create_owned_step(store, "q%d" % i, stage="build", role="agent")
            return store

        ctrl_session = launch(make_test_container(store=build_store()))
        self.addCleanup(ctrl_session.close)
        ctrl_session.press("ctrl+d")
        ctrl_row = ctrl_session.app.query_one(DataTable).cursor_row

        page_session = launch(make_test_container(store=build_store()))
        self.addCleanup(page_session.close)
        page_session.press("pagedown")
        page_row = page_session.app.query_one(DataTable).cursor_row

        self.assertEqual(ctrl_row, page_row)
        self.assertGreater(ctrl_row, 0)


class TestSelectionFollow(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_selection_follows_item_that_changes_group(self):
        store = FakeStore()
        create_owned_step(store, "other", stage="build", role="agent")
        target = create_owned_step(store, "target", stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        table.move_cursor(row=table.get_row_index(row_key(session, target)))
        session.pause()

        store.assign(target, "worker-1")
        store.update_state(target, State.RUNNING)
        session.poll_tick()

        cell_key = table.coordinate_to_cell_key(table.cursor_coordinate)
        self.assertEqual(cell_key.row_key.value, row_key(session, target))

    def test_selection_falls_to_a_real_row_when_selected_item_is_removed(self):
        store = FakeStore()
        first = create_owned_step(store, "first", stage="build", role="agent")
        target = create_owned_step(store, "target", stage="build", role="agent")
        last = create_owned_step(store, "last", stage="build", role="agent")

        session = self._launch(store)
        table = session.app.query_one(DataTable)
        table.move_cursor(row=table.get_row_index(row_key(session, target)))
        session.pause()

        store.complete_node(target, "done")
        session.poll_tick()

        cell_key = table.coordinate_to_cell_key(table.cursor_coordinate)
        remaining_id = cell_key.row_key.value
        self.assertIn(
            remaining_id, (row_key(session, first), row_key(session, last))
        )


class TestEmptyState(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_empty_store_shows_calm_message_and_no_rows(self):
        session = self._launch(FakeStore())

        self.assertTrue(session.app.query_one("#empty-state").display)
        table = session.app.query_one(DataTable)
        self.assertFalse(table.display)
        self.assertEqual(table.row_count, 0)

    def test_message_is_replaced_once_a_row_appears(self):
        store = FakeStore()
        session = self._launch(store)

        create_owned_step(store, "new", stage="build", role="agent")
        session.poll_tick()

        self.assertFalse(session.app.query_one("#empty-state").display)
        table = session.app.query_one(DataTable)
        self.assertTrue(table.display)
        self.assertEqual(table.row_count, 1)


class TestBell(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def _spy(self, session):
        calls = {"count": 0}
        original = session.app.bell

        def spy():
            calls["count"] += 1
            original()

        session.app.bell = spy
        return calls

    def test_rings_once_on_fresh_transition_into_needs_attention(self):
        store = FakeStore()
        session = self._launch(store)
        calls = self._spy(session)

        create_owned_step(store, "escalated", stage="triage", role="human")
        session.poll_tick()

        self.assertEqual(calls["count"], 1)

    def test_does_not_refire_while_item_stays_in_needs_attention(self):
        store = FakeStore()
        session = self._launch(store)
        create_owned_step(store, "escalated", stage="triage", role="human")
        session.poll_tick()
        calls = self._spy(session)

        session.poll_tick()

        self.assertEqual(calls["count"], 0)

    def test_does_not_fire_for_transition_into_active_or_queued(self):
        store = FakeStore()
        session = self._launch(store)
        calls = self._spy(session)

        create_owned_step(store, "queued", stage="build", role="agent")
        session.poll_tick()

        self.assertEqual(calls["count"], 0)

    def test_does_not_fire_for_transition_into_dependency_held_queue(self):
        store = FakeStore()
        session = self._launch(store)
        calls = self._spy(session)

        blocker = create_owned_step(store, "blocker", stage="build", role="agent")
        create_owned_step(store, "blocked", stage="build", role="agent", deps=[blocker])
        session.poll_tick()

        self.assertEqual(calls["count"], 0)

    def test_does_not_fire_on_initial_render_for_item_already_present(self):
        store = FakeStore()
        create_owned_step(store, "escalated", stage="triage", role="human")

        calls = {"count": 0}
        original_bell = LightcycleApp.bell

        def spy(self):
            calls["count"] += 1
            original_bell(self)

        with patch.object(LightcycleApp, "bell", spy):
            self._launch(store)

        self.assertEqual(calls["count"], 0)

    def test_rings_for_fresh_attention_while_backlog_is_active(self):
        store = FakeStore()
        session = self._launch(store)
        session.press("]")
        self.assertEqual(session.app._view, "backlog")
        calls = self._spy(session)

        create_owned_step(store, "escalated", stage="triage", role="human")
        session.poll_tick()

        self.assertEqual(calls["count"], 1)


class TestFooterVersionSegment(unittest.TestCase):
    def _launch(self, **kwargs):
        session = launch(make_test_container(**kwargs))
        self.addCleanup(session.close)
        return session

    def test_always_renders_installed_version_in_dim(self):
        session = self._launch(
            lock=FakeLock(running=True), breaker=FakeBreakerPort(is_open=True, reset_at=500.0)
        )

        _, text, style = _rendered_segment(session, "#status-version")

        self.assertEqual(text, "v%s" % __version__)
        self.assertEqual(_colour_of(style), COLOURS["dim"].lower())


class TestFooterUpgradeSegment(unittest.TestCase):
    def _launch(self, upgrade_check, size=None):
        session = launch(make_test_container(), upgrade_check=upgrade_check, size=size)
        self.addCleanup(session.close)
        return session

    def test_upgrade_segment_is_right_aligned_against_the_frame_edge(self):
        def upgrade_check():
            return UpgradeResponse(current=__version__, remote="9.9.9", available=True, applied=False)

        for width in (80, 120):
            session = self._launch(upgrade_check, size=(width, 24))

            status_bar = session.app.query_one(StatusBar)
            spans = _painted_spans(_painted_row(session, status_bar.region.y))

            border_start, border_end, border_colour = spans[-1]
            self.assertEqual(border_colour, COLOURS["border"].lower())
            self.assertEqual(border_start, width - 1)
            self.assertEqual(border_end, width - 1)

            amber_spans = [span for span in spans if span[2] == COLOURS["amber"].lower()]
            dim_spans = [span for span in spans if span[2] == COLOURS["dim"].lower()]
            self.assertTrue(amber_spans)
            self.assertTrue(dim_spans)

            upgrade_start, upgrade_end, _ = amber_spans[-1]
            version_end = dim_spans[-1][1]

            self.assertEqual(upgrade_end, border_start - 1)
            self.assertLess(version_end, upgrade_start)

    def test_upgrade_available_renders_glyph_and_version(self):
        session = self._launch(
            lambda: UpgradeResponse(current=__version__, remote="9.9.9", available=True, applied=False)
        )

        widget, text, style = _rendered_segment(session, "#status-upgrade")

        self.assertTrue(widget.display)
        self.assertEqual(text, "%s 9.9.9" % FOOTER_GLYPHS["upgrade-available"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_no_newer_version_renders_no_upgrade_segment(self):
        session = self._launch(
            lambda: UpgradeResponse(
                current=__version__, remote=__version__, available=False, applied=False
            )
        )

        widget, text, _ = _rendered_segment(session, "#status-upgrade")

        self.assertFalse(widget.display)
        self.assertEqual(text.strip(), "")

    def test_failed_upgrade_check_renders_a_dim_reason_and_rest_of_footer_still_renders(self):
        def _raising_check():
            raise ConnectionError("network down")

        session = self._launch(_raising_check)

        widget, text, style = _rendered_segment(session, "#status-upgrade")
        self.assertTrue(widget.display)
        self.assertEqual(text.strip(), "upgrade check failed: network down")
        self.assertEqual(_colour_of(style), COLOURS["dim"].lower())

        _, pool_text, _ = _rendered_segment(session, "#status-pool")
        _, claude_text, _ = _rendered_segment(session, "#status-claude")
        _, version_text, _ = _rendered_segment(session, "#status-version")
        self.assertNotEqual(pool_text.strip(), "")
        self.assertNotEqual(claude_text.strip(), "")
        self.assertNotEqual(version_text.strip(), "")

        _, pool_text, _ = _rendered_segment(session, "#status-pool")
        _, claude_text, _ = _rendered_segment(session, "#status-claude")
        _, version_text, _ = _rendered_segment(session, "#status-version")
        self.assertNotEqual(pool_text.strip(), "")
        self.assertNotEqual(claude_text.strip(), "")
        self.assertNotEqual(version_text.strip(), "")


class TestConfigChangedHint(unittest.TestCase):
    def _launch(self):
        session = launch(make_test_container())
        self.addCleanup(session.close)
        return session

    def _touch_config(self, session):
        path = session.app._container.config.config_path()
        st = os.stat(path).st_mtime_ns + 1_000_000_000
        os.utime(path, ns=(st, st))
        session.app._refresh_status_bar()
        session.pause()

    def test_hint_is_hidden_while_the_config_is_untouched(self):
        session = self._launch()

        widget, text, _ = _rendered_segment(session, "#status-config")

        self.assertFalse(widget.display)
        self.assertEqual(text.strip(), "")

    def test_editing_the_config_after_launch_shows_a_restart_hint(self):
        session = self._launch()

        self._touch_config(session)

        widget, text, style = _rendered_segment(session, "#status-config")
        self.assertTrue(widget.display)
        self.assertEqual(
            text, "%s config changed" % FOOTER_GLYPHS["config-changed"].glyph
        )
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_hint_leaves_the_version_segment_rendered(self):
        session = self._launch()

        self._touch_config(session)

        _, version_text, _ = _rendered_segment(session, "#status-version")
        self.assertNotEqual(version_text.strip(), "")


class TestPeriodicUpgradeCheck(unittest.TestCase):
    def _launch(self, upgrade_check=None, upgrade_check_seconds=3600):
        session = launch(
            make_test_container(upgrade_check_seconds=upgrade_check_seconds),
            upgrade_check=upgrade_check,
        )
        self.addCleanup(session.close)
        return session

    def test_periodic_timer_is_scheduled_by_default(self):
        session = self._launch()
        self.assertIsNotNone(session.app._upgrade_check_timer)

    def test_periodic_timer_is_not_scheduled_when_disabled(self):
        session = self._launch(upgrade_check_seconds=0)
        self.assertIsNone(session.app._upgrade_check_timer)

    def test_startup_check_still_runs_when_periodic_is_disabled(self):
        session = self._launch(
            upgrade_check=lambda: UpgradeResponse(
                current=__version__, remote="9.9.9", available=True, applied=False
            ),
            upgrade_check_seconds=0,
        )
        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text, "%s 9.9.9" % FOOTER_GLYPHS["upgrade-available"].glyph)

    def test_periodic_recheck_updates_the_footer_from_empty_to_available(self):
        results = iter([
            UpgradeResponse(
                current=__version__, remote=__version__, available=False, applied=False
            ),
            UpgradeResponse(current=__version__, remote="9.9.9", available=True, applied=False),
        ])
        session = self._launch(upgrade_check=lambda: next(results))

        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text.strip(), "")

        session.check_upgrade_tick()

        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text, "%s 9.9.9" % FOOTER_GLYPHS["upgrade-available"].glyph)

    def test_a_failed_periodic_recheck_leaves_a_standing_upgrade_notice_in_place(self):
        results = iter([
            UpgradeResponse(current=__version__, remote="9.9.9", available=True, applied=False),
        ])

        def _check():
            try:
                return next(results)
            except StopIteration:
                raise ConnectionError("network down")

        session = self._launch(upgrade_check=_check)

        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text, "%s 9.9.9" % FOOTER_GLYPHS["upgrade-available"].glyph)

        session.check_upgrade_tick()

        _, text, style = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text, "%s 9.9.9" % FOOTER_GLYPHS["upgrade-available"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_a_failed_periodic_recheck_is_shown_when_no_upgrade_is_currently_known(self):
        results = iter([
            UpgradeResponse(
                current=__version__, remote=__version__, available=False, applied=False
            ),
        ])

        def _check():
            try:
                return next(results)
            except StopIteration:
                raise ConnectionError("network down")

        session = self._launch(upgrade_check=_check)

        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text.strip(), "")

        session.check_upgrade_tick()

        _, text, _ = _rendered_segment(session, "#status-upgrade")
        self.assertEqual(text.strip(), "upgrade check failed: network down")


def _doctor_report(*categories, healthy=("orphans", "config", "store", "github"), kind=None):
    problems = {c: [] for c in healthy}
    for c in categories:
        problems[c] = [Problem(category=c, message="%s is off" % c, kind=kind, fix="fix %s" % c)]
    return DoctorReport(problems=problems)


def _behind_report(count):
    return DoctorReport(problems={"workflows": [
        Problem(category="workflows", message="origin%d: behind main" % i, kind=None,
                fix="lc workflow upgrade origin%d" % i)
        for i in range(count)
    ]})


def _updates_report(count):
    return DoctorReport(
        problems={c: [] for c in ("orphans", "config", "store", "github")},
        updates=[
            Problem(category="workflows", message="origin%d: behind main" % i, kind="origin-behind",
                    fix="lc workflow upgrade origin%d" % i)
            for i in range(count)
        ],
    )


class TestFooterWorkflowUpdatesSegment(unittest.TestCase):
    def _launch(self, doctor_check):
        session = launch(make_test_container(doctor_check_seconds=3600), doctor_check=doctor_check)
        self.addCleanup(session.close)
        return session

    def test_origins_behind_their_ref_show_an_amber_segment_not_a_doctor_problem(self):
        session = self._launch(lambda: _updates_report(2))

        widget, text, style = _rendered_segment(session, "#status-workflows")
        doctor, doctor_text, _ = _rendered_segment(session, "#status-doctor")

        self.assertTrue(widget.display)
        self.assertEqual(text.strip(), "%s 2 workflow updates" % FOOTER_GLYPHS["upgrade-available"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())
        self.assertFalse(doctor.display)
        self.assertEqual(doctor_text.strip(), "")

    def test_one_update_is_singular(self):
        session = self._launch(lambda: _updates_report(1))

        _, text, _ = _rendered_segment(session, "#status-workflows")

        self.assertEqual(text.strip(), "%s 1 workflow update" % FOOTER_GLYPHS["upgrade-available"].glyph)

    def test_is_hidden_with_no_updates(self):
        session = self._launch(lambda: _doctor_report())

        widget, text, _ = _rendered_segment(session, "#status-workflows")

        self.assertFalse(widget.display)
        self.assertEqual(text.strip(), "")


class TestFooterDoctorSegment(unittest.TestCase):
    def _launch(self, doctor_check, doctor_check_seconds=3600, now=None):
        fixed = datetime.datetime(2026, 11, 4, 12, 0, tzinfo=datetime.timezone.utc)
        session = launch(
            make_test_container(doctor_check_seconds=doctor_check_seconds),
            doctor_check=doctor_check,
            now=now or (lambda: fixed),
        )
        self.addCleanup(session.close)
        return session

    def _segment(self, session):
        widget, text, style = _rendered_segment(session, "#status-doctor")
        return widget, text.strip(), style

    def test_is_hidden_when_doctor_is_healthy(self):
        session = self._launch(lambda: _doctor_report())
        widget, text, _ = self._segment(session)
        self.assertFalse(widget.display)
        self.assertEqual(text, "")

    def test_says_how_many_workflows_are_out_of_date(self):
        glyph = FOOTER_GLYPHS["doctor-problems"].glyph
        two = self._launch(lambda: _behind_report(2))
        self.assertEqual(self._segment(two)[1], "%s doctor 0s ago · 2 workflow problems" % glyph)
        one = self._launch(lambda: _behind_report(1))
        self.assertEqual(self._segment(one)[1], "%s doctor 0s ago · 1 workflow problem" % glyph)

    def test_says_what_is_wrong_in_a_single_problem_category(self):
        session = self._launch(lambda: _doctor_report("orphans"))
        widget, text, style = self._segment(session)
        self.assertTrue(widget.display)
        self.assertEqual(text, "%s doctor 0s ago · 1 worktree with stray processes" % FOOTER_GLYPHS["doctor-problems"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_says_what_is_wrong_in_two_categories_in_report_order(self):
        session = self._launch(lambda: _doctor_report("config", "orphans"))
        _, text, _ = self._segment(session)
        self.assertEqual(text, "%s doctor 0s ago · 1 worktree with stray processes, 1 config problem" % FOOTER_GLYPHS["doctor-problems"].glyph)

    def test_counts_three_or_more_problem_categories_as_problems_and_skips_github(self):
        session = self._launch(lambda: _doctor_report("orphans", "config", "github", "store"))
        _, text, _ = self._segment(session)
        self.assertEqual(text, "%s doctor 0s ago · 3 problems" % FOOTER_GLYPHS["doctor-store"].glyph)

    def test_github_only_problems_leave_it_hidden(self):
        session = self._launch(lambda: _doctor_report("github"))
        widget, text, _ = self._segment(session)
        self.assertFalse(widget.display)
        self.assertEqual(text, "")

    def test_a_store_problem_turns_it_red(self):
        session = self._launch(lambda: _doctor_report("store"))
        _, text, style = self._segment(session)
        self.assertEqual(text, "%s doctor 0s ago · 1 store problem" % FOOTER_GLYPHS["doctor-store"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["red"].lower())

    def test_a_raising_doctor_shows_a_dim_failure(self):
        def _boom():
            raise RuntimeError("store locked")

        session = self._launch(_boom)
        widget, text, style = self._segment(session)
        self.assertTrue(widget.display)
        self.assertEqual(text, "doctor check failed")
        self.assertEqual(_colour_of(style), COLOURS["dim"].lower())

    def test_sits_after_gh_and_before_config_changed(self):
        session = self._launch(lambda: _doctor_report())
        ids = [w.id for w in session.app.query_one("#status-bar").children]
        self.assertLess(ids.index("status-github"), ids.index("status-doctor"))
        self.assertLess(ids.index("status-doctor"), ids.index("status-config"))

    def test_the_check_runs_in_a_worker_thread_not_on_the_poll_refresh(self):
        threads = []
        main = threading.get_ident()

        def _check():
            threads.append(threading.get_ident())
            return _doctor_report()

        session = self._launch(_check)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], main)

        session.poll_tick()
        self.assertEqual(len(threads), 1)

        session.check_doctor_tick()
        self.assertEqual(len(threads), 2)
        self.assertNotEqual(threads[1], main)

    def test_the_default_check_runs_from_a_thread_against_a_store_used_on_the_main_thread(self):
        container = Container(config=HermeticTuiConfig())
        container.store.all_nodes()
        app = LightcycleApp(container)
        outcome = []

        def _run():
            try:
                outcome.append(app._doctor_check())
            except Exception as e:
                outcome.append(e)

        worker = threading.Thread(target=_run)
        worker.start()
        worker.join()

        self.assertIsInstance(outcome[0], DoctorReport)

    def test_periodic_timer_is_scheduled_unless_disabled(self):
        enabled = self._launch(lambda: _doctor_report())
        self.assertIsNotNone(enabled.app._doctor_check_timer)
        disabled = self._launch(lambda: _doctor_report(), doctor_check_seconds=0)
        self.assertIsNone(disabled.app._doctor_check_timer)

    def test_a_recheck_updates_the_footer(self):
        results = iter([_doctor_report(), _doctor_report("orphans")])
        session = self._launch(lambda: next(results))
        self.assertEqual(self._segment(session)[1], "")
        session.check_doctor_tick()
        self.assertEqual(
            self._segment(session)[1], "%s doctor 0s ago · 1 worktree with stray processes" % FOOTER_GLYPHS["doctor-problems"].glyph
        )

    def test_shows_the_age_of_the_cached_result_in_minutes(self):
        clock = {"now": datetime.datetime(2026, 11, 4, 12, 0, tzinfo=datetime.timezone.utc)}
        session = self._launch(lambda: _doctor_report("orphans"), now=lambda: clock["now"])
        clock["now"] += datetime.timedelta(minutes=42)
        session.app._refresh_status_bar()
        session.pause()
        self.assertEqual(
            self._segment(session)[1],
            "%s doctor 42m ago · 1 worktree with stray processes" % FOOTER_GLYPHS["doctor-problems"].glyph,
        )

    def test_the_age_advances_on_a_poll_refresh_without_a_new_doctor_run(self):
        clock = {"now": datetime.datetime(2026, 11, 4, 12, 0, tzinfo=datetime.timezone.utc)}
        calls = []

        def check():
            calls.append(1)
            return _doctor_report("orphans")

        session = self._launch(check, now=lambda: clock["now"])
        glyph = FOOTER_GLYPHS["doctor-problems"].glyph
        clock["now"] += datetime.timedelta(seconds=30)
        session.app._refresh_status_bar()
        session.pause()
        self.assertEqual(self._segment(session)[1], "%s doctor 30s ago · 1 worktree with stray processes" % glyph)
        clock["now"] += datetime.timedelta(minutes=5)
        session.app._refresh_status_bar()
        session.pause()
        self.assertEqual(self._segment(session)[1], "%s doctor 5m ago · 1 worktree with stray processes" % glyph)
        self.assertEqual(len(calls), 1)


class TestFooterPoolSegment(unittest.TestCase):
    def _launch(self, now=None, **kwargs):
        session = launch(make_test_container(**kwargs), now=now)
        self.addCleanup(session.close)
        return session

    def test_pool_running_renders_cyan_dot(self):
        session = self._launch(lock=FakeLock(running=True))

        _, text, style = _rendered_segment(session, "#status-pool")

        self.assertEqual(text, "%s pool running (p)" % FOOTER_GLYPHS["pool-running"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["cyan"].lower())

    def test_pool_not_running_renders_dim_circle_never_blank(self):
        session = self._launch()

        _, text, style = _rendered_segment(session, "#status-pool")

        self.assertEqual(text, "%s pool not running (p)" % FOOTER_GLYPHS["pool-stopped"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["dim"].lower())

    def test_pool_state_change_reflects_without_restart(self):
        lock = FakeLock(running=False)
        session = self._launch(lock=lock)

        lock.set_running(True)
        session.poll_tick()

        _, text, _ = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool running (p)" % FOOTER_GLYPHS["pool-running"].glyph)

    def test_pressing_p_shows_starting_immediately_before_any_poll(self):
        session = self._launch(lock=FakeLock(running=False))

        session.press("p")

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool starting (p)" % FOOTER_GLYPHS["pool-starting"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_confirming_stop_shows_stopping_immediately(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session = self._launch(lock=FakeLock(running=True), workers=workers)

        session.press("p")
        session.press("enter")

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool stopping (p)" % FOOTER_GLYPHS["pool-stopping"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_transition_resolves_on_next_fast_poll_and_stops_the_timer(self):
        lock = FakeLock(running=False)
        session = self._launch(lock=lock)

        session.press("p")
        session.run(session.app._tick_pool_transition)
        session.pause()

        _, text, _ = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool starting (p)" % FOOTER_GLYPHS["pool-starting"].glyph)

        lock.set_running(True)
        session.run(session.app._tick_pool_transition)
        session.pause()

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool running (p)" % FOOTER_GLYPHS["pool-running"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["cyan"].lower())
        self.assertIsNone(session.app._pool_transition_timer)

    def test_start_transition_times_out_and_stops_the_timer(self):
        clock = {"now": datetime.datetime(2026, 1, 1, 12, 0, 0)}
        session = self._launch(lock=FakeLock(running=False), now=lambda: clock["now"])

        session.press("p")
        clock["now"] += datetime.timedelta(seconds=POOL_START_TIMEOUT_SECONDS)
        session.run(session.app._tick_pool_transition)
        session.pause()

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(
            text, "%s pool start timed out (p)" % FOOTER_GLYPHS["pool-start-timed-out"].glyph
        )
        self.assertEqual(_colour_of(style), COLOURS["red"].lower())
        self.assertIsNone(session.app._pool_transition_timer)

    def test_stop_transition_times_out_and_stops_the_timer(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        clock = {"now": datetime.datetime(2026, 1, 1, 12, 0, 0)}
        session = self._launch(lock=FakeLock(running=True), workers=workers, now=lambda: clock["now"])

        session.press("p")
        session.press("enter")
        clock["now"] += datetime.timedelta(seconds=10)
        session.run(session.app._tick_pool_transition)
        session.pause()

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(
            text, "%s pool stop timed out (p)" % FOOTER_GLYPHS["pool-stop-timed-out"].glyph
        )
        self.assertEqual(_colour_of(style), COLOURS["red"].lower())
        self.assertIsNone(session.app._pool_transition_timer)

    def test_late_resolution_after_timeout_still_clears_on_next_full_poll(self):
        clock = {"now": datetime.datetime(2026, 1, 1, 12, 0, 0)}
        lock = FakeLock(running=False)
        session = self._launch(lock=lock, now=lambda: clock["now"])

        session.press("p")
        clock["now"] += datetime.timedelta(seconds=POOL_START_TIMEOUT_SECONDS)
        session.run(session.app._tick_pool_transition)
        session.pause()
        self.assertIsNone(session.app._pool_transition_timer)

        lock.set_running(True)
        session.poll_tick()

        _, text, style = _rendered_segment(session, "#status-pool")
        self.assertEqual(text, "%s pool running (p)" % FOOTER_GLYPHS["pool-running"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["cyan"].lower())


class TestFooterClaudeSegment(unittest.TestCase):
    def _launch(self, **kwargs):
        session = launch(make_test_container(**kwargs))
        self.addCleanup(session.close)
        return session

    def test_closed_breaker_renders_claude_available(self):
        session = self._launch(breaker=FakeBreakerPort(is_open=False))

        _, text, style = _rendered_segment(session, "#status-claude")

        self.assertEqual(text, "%s claude available" % FOOTER_GLYPHS["claude-available"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["cyan"].lower())

    def test_open_breaker_renders_claude_unavailable_with_resume_time(self):
        reset_at = time.time() + 3600
        session = self._launch(breaker=FakeBreakerPort(is_open=True, reset_at=reset_at))

        _, text, style = _rendered_segment(session, "#status-claude")

        expected_ts = time.strftime("%H:%M:%S", time.localtime(reset_at))
        self.assertEqual(
            text,
            "%s claude unavailable · resumes %s"
            % (FOOTER_GLYPHS["claude-unavailable"].glyph, expected_ts),
        )
        self.assertEqual(_colour_of(style), COLOURS["red"].lower())

    def test_breaker_closing_returns_to_claude_available_without_restart(self):
        breaker = FakeBreakerPort(is_open=True, reset_at=time.time() + 3600)
        session = self._launch(breaker=breaker)

        breaker.save({"open": False, "reset_at": None})
        session.poll_tick()

        _, text, style = _rendered_segment(session, "#status-claude")
        self.assertEqual(text, "%s claude available" % FOOTER_GLYPHS["claude-available"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["cyan"].lower())

    def test_probing_breaker_renders_distinctly_from_unavailable(self):
        reset_at = time.time() - 1
        session = self._launch(breaker=FakeBreakerPort(is_open=True, reset_at=reset_at))

        _, text, style = _rendered_segment(session, "#status-claude")

        self.assertNotIn("resumes", text)
        self.assertEqual(text.split(" ", 1)[0], FOOTER_GLYPHS["claude-probing"].glyph)
        self.assertEqual(_colour_of(style), COLOURS["amber"].lower())

    def test_open_not_yet_probing_breaker_still_shows_resume_time(self):
        reset_at = time.time() + 3600
        session = self._launch(breaker=FakeBreakerPort(is_open=True, reset_at=reset_at))

        _, text, style = _rendered_segment(session, "#status-claude")

        expected_ts = time.strftime("%H:%M:%S", time.localtime(reset_at))
        self.assertEqual(
            text,
            "%s claude unavailable · resumes %s"
            % (FOOTER_GLYPHS["claude-unavailable"].glyph, expected_ts),
        )
        self.assertEqual(_colour_of(style), COLOURS["red"].lower())


class TestQuit(unittest.TestCase):
    def _launch(self):
        session = launch(make_test_container())
        self.addCleanup(session.close)
        return session

    def test_q_exits_the_dashboard(self):
        session = self._launch()
        session.press("q")
        self.assertFalse(session.app.is_running)

    def test_ctrl_c_exits_the_dashboard(self):
        session = self._launch()
        session.press("ctrl+c")
        self.assertFalse(session.app.is_running)


def _painted_box_width(session, prefix):
    top = block_rows(session.app, prefix)[0]
    return top.rindex("╮") - top.index("╭") + 1


def _block_height(session, prefix):
    return session.app.query_one("#%s-filter-block" % prefix).region.height


APP_FRAME_COLUMNS = 2


def _launch_sized(width, tabs, store=None):
    session = launch(
        make_test_container(store=store or FakeStore()), size=(width + APP_FRAME_COLUMNS, 30)
    )
    for _ in range(tabs):
        session.press("]")
    return session


def _launch_backlog(store, **kwargs):
    session = launch(make_test_container(store=store, **kwargs))
    session.press("]")
    return session


def _backlog_cell(session, row_id, column):
    table = session.app.query_one(BacklogTable)
    return _cell_text(table.get_cell(row_key(session, row_id), column))


def _rendered_text(widget):
    strip = widget.render_line(0)
    return "".join(segment.text for segment in strip)


def _picker_option_by_label(screen, label):
    for option in screen.query(PickerOption):
        text = _rendered_text(option.query_one("#picker-option-label", Static))
        if text.replace(CURSOR_GLYPH.glyph, "").strip() == label:
            return option
    raise AssertionError("no picker option labelled %r" % label)


class TestBacklogRows(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_todo_items_render_as_rows_once_backlog_is_current(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description")

        session = self._launch(store)

        table = session.app.query_one(BacklogTable)
        self.assertIn(item, table.rows)
        self.assertEqual(_backlog_cell(session, item, "id"), item)
        self.assertEqual(_backlog_cell(session, item, "title"), "todo item")

    def test_item_activated_disappears_from_backlog_without_restart(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description")
        session = self._launch(store)
        self.assertIn(item, session.app.query_one(BacklogTable).rows)

        store.create_step(stage="build", role="agent", item=item)
        session.poll_tick()

        self.assertNotIn(item, session.app.query_one(BacklogTable).rows)

    def test_ctrl_u_and_ctrl_d_page_a_long_backlog(self):
        store = FakeStore()
        for i in range(60):
            store.create_item("todo %d" % i, "a description")

        session = self._launch(store)
        table = session.app.query_one(BacklogTable)
        session.press("ctrl+d")
        self.assertGreater(table.cursor_row, 0)
        session.press("ctrl+u")
        self.assertEqual(table.cursor_row, 0)

    def test_blocked_item_shows_the_dependency_glyph_in_its_title(self):
        store = FakeStore()
        blocker = store.create_item("blocker", "a description")
        blocked = store.create_item("blocked item", "a description")
        store.dep_add(blocked, blocker)

        session = self._launch(store)

        title_cell = _backlog_cell(session, blocked, "title")
        self.assertIn(DEPENDENCY_BLOCKED_EXTRA_GLYPH.glyph, title_cell)

    def test_unblocked_item_shows_no_dependency_glyph_in_its_title(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description")

        session = self._launch(store)

        title_cell = _backlog_cell(session, item, "title")
        self.assertNotIn(DEPENDENCY_BLOCKED_EXTRA_GLYPH.glyph, title_cell)


class TestBacklogTableColumnWidth(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_title_column_is_not_clamped_to_one_char_right_after_tab(self):
        store = FakeStore()
        store.create_item("a reasonably long backlog title", "a description")

        session = self._launch(store)

        table = session.app.query_one(BacklogTable)
        rendered = "".join(segment.text for segment in table.render_line(0))
        self.assertIn("a reasonably long backlog title", rendered)

    def test_title_width_builds_from_the_real_screen_width_immediately(self):
        store = FakeStore()
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)

        view = session.app.query_one(BacklogView)
        table = session.app.query_one(BacklogTable)

        self.assertEqual(table.size.width, 0)
        self.assertEqual(len(table.columns), len(BACKLOG_COLUMNS))
        layout = view._layout(table, view._rows)
        self.assertEqual(table.columns.get("title").width, layout.flexible_width)


class TestBacklogProjectColumn(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_unscoped_item_shows_blank_project(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description")

        session = self._launch(store)

        self.assertEqual(_backlog_cell(session, item, "project"), "")

    def test_slash_qualified_project_shows_shortened_label_in_cyan(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description", project="kenmclennan/lightcycle")

        session = self._launch(store)

        table = session.app.query_one(BacklogTable)
        cell = table.get_cell(row_key(session, item), "project")
        self.assertEqual(cell.plain, "lightcycle")
        self.assertEqual(cell.style, COLOURS["cyan"])


class TestBacklogTabSwitch(unittest.TestCase):
    def _launch(self, store=None):
        session = launch(make_test_container(store=store or FakeStore()))
        self.addCleanup(session.close)
        return session

    def test_tab_shows_backlog_in_place_of_priority_list(self):
        session = self._launch()

        session.press("]")

        self.assertTrue(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-backlog").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-current-work").classes)

    def test_bracket_forward_shows_backlog_in_place_of_priority_list(self):
        session = self._launch()

        session.press("]")

        self.assertTrue(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-backlog").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-current-work").classes)

    def test_bracket_backward_from_the_landing_view_wraps_to_report(self):
        session = self._launch()

        session.press("[")

        self.assertTrue(session.app.query_one(ReportView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-report").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-current-work").classes)

    def test_bracket_forward_from_report_wraps_to_the_landing_view(self):
        session = self._launch()

        for _ in range(3):
            session.press("]")
        self.assertTrue(session.app.query_one(ReportView).display)
        session.press("]")

        self.assertFalse(session.app.query_one(ReportView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-current-work").classes)

    def test_bracket_forward_then_backward_returns_to_priority_list(self):
        session = self._launch()

        session.press("]")
        session.press("[")

        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-current-work").classes)

    def test_tab_again_moves_to_done(self):
        session = self._launch()

        session.press("]")
        session.press("]")

        self.assertTrue(session.app.query_one(DoneView).display)
        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-done").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-backlog").classes)

    def test_tab_a_third_time_shows_report(self):
        session = self._launch()

        session.press("]")
        session.press("]")
        session.press("]")

        self.assertTrue(session.app.query_one(ReportView).display)
        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-report").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-done").classes)

    def test_tab_a_fourth_time_returns_to_priority_list(self):
        session = self._launch()

        for _ in range(4):
            session.press("]")

        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertFalse(session.app.query_one(ReportView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-current-work").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-backlog").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-done").classes)
        self.assertIn("tab-dim", session.app.query_one("#tab-report").classes)


class TestBacklogPicker(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def _store_with_two_projects(self):
        store = FakeStore()
        store.add_project("org-a/proj-a")
        store.add_project("org-b/proj-b")
        store.create_item("a item", "a description", project="org-a/proj-a")
        store.create_item("b item", "a description", project="org-b/proj-b")
        return store

    def test_f_opens_a_picker_listing_all_and_every_project_with_its_own_count(self):
        session = self._launch(self._store_with_two_projects())

        session.press("f")

        screen = session.app.screen
        self.assertIsInstance(screen, ProjectFilterPicker)
        head = _rendered_text(screen.query_one("#picker-head", Static)).strip()
        self.assertEqual(head, "Filter by project")
        all_option = _picker_option_by_label(screen, "All")
        self.assertEqual(
            _rendered_text(all_option.query_one(".picker-option-count", Static)).strip(), "2"
        )
        proj_a = _picker_option_by_label(screen, "proj-a")
        self.assertEqual(
            _rendered_text(proj_a.query_one(".picker-option-count", Static)).strip(), "1"
        )

    def test_zero_count_project_is_included(self):
        store = FakeStore()
        store.add_project("org-c/proj-c")

        session = self._launch(store)
        session.press("f")

        option = _picker_option_by_label(session.app.screen, "proj-c")
        self.assertEqual(
            _rendered_text(option.query_one(".picker-option-count", Static)).strip(), "0"
        )

    def test_down_and_up_move_the_highlighted_option(self):
        store = FakeStore()
        store.add_project("org-a/proj-a")

        session = self._launch(store)
        session.press("f")
        session.press("down")

        option = _picker_option_by_label(session.app.screen, "proj-a")
        self.assertIn("picker-option-selected", option.classes)

        session.press("up")

        all_option = _picker_option_by_label(session.app.screen, "All")
        self.assertIn("picker-option-selected", all_option.classes)

    def test_enter_applies_the_highlighted_project_and_closes_the_picker_immediately(self):
        session = self._launch(self._store_with_two_projects())

        session.press("f")
        session.press("down")
        session.press("enter")

        self.assertNotIsInstance(session.app.screen, ProjectFilterPicker)
        self.assertIn("PROJECT proj-a", block_text(session.app, "backlog"))
        self.assertEqual(session.app.query_one(BacklogTable).row_count, 1)

    def test_esc_closes_the_picker_without_changing_the_filter(self):
        store = FakeStore()
        store.add_project("org-a/proj-a")

        session = self._launch(store)
        session.press("f")
        session.press("escape")

        self.assertNotIsInstance(session.app.screen, ProjectFilterPicker)
        self.assertIn("PROJECT All", block_text(session.app, "backlog"))

    def test_filter_bar_shows_only_the_active_filters_own_count(self):
        session = self._launch(self._store_with_two_projects())

        session.press("f")
        session.press("down")
        session.press("enter")

        self.assertTrue(last_text_row(session.app, "backlog").rstrip().endswith("1 items"))


class TestBacklogFilterBar(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_shows_all_and_the_total_count_while_unfiltered(self):
        store = FakeStore()
        for i in range(3):
            store.create_item("todo %d" % i, "a description")

        session = self._launch(store)

        self.assertIn("PROJECT All", block_text(session.app, "backlog"))
        self.assertTrue(last_text_row(session.app, "backlog").rstrip().endswith("3 items"))

    def test_count_is_plural_even_when_zero(self):
        session = self._launch(FakeStore())

        self.assertTrue(last_text_row(session.app, "backlog").rstrip().endswith("0 items"))


class TestBacklogFilterRowFlow(unittest.TestCase):
    def _flowed(self, width, value="All", count=149, store=None):
        session = _launch_sized(width, 1, store)
        self.addCleanup(session.close)
        session.app.query_one(BacklogView)._render_filter_bar(None if value == "All" else value, count)
        session.pause()
        return session

    def test_wide_row_is_one_line_with_the_count_last(self):
        session = self._flowed(80)

        self.assertEqual(_block_height(session, "backlog"), 4)
        row = block_rows(session.app, "backlog")[1]
        self.assertLess(row.index("SEARCH"), row.index("PROJECT All"))
        self.assertTrue(row.rstrip().endswith("149 items"))
        self.assertEqual(_painted_box_width(session, "backlog"), 46)

    def test_box_is_exactly_the_minimum_where_the_count_just_still_fits(self):
        session = self._flowed(50)

        self.assertEqual(_block_height(session, "backlog"), 4)
        self.assertTrue(block_rows(session.app, "backlog")[1].rstrip().endswith("149 items"))
        self.assertEqual(_painted_box_width(session, "backlog"), SEARCH_MIN_WIDTH)

    def test_count_moves_to_a_second_line_one_column_narrower(self):
        session = self._flowed(49)

        self.assertEqual(_block_height(session, "backlog"), 5)
        rows = block_rows(session.app, "backlog")
        self.assertNotIn("149 items", rows[1])
        self.assertTrue(rows[3].rstrip().endswith("149 items"))
        self.assertEqual(_painted_box_width(session, "backlog"), 26)

    def test_box_is_one_column_wider_one_column_past_the_boundary(self):
        session = self._flowed(51)

        self.assertEqual(_painted_box_width(session, "backlog"), SEARCH_MIN_WIDTH + 1)

    def test_box_grows_when_the_filter_value_shortens_at_constant_width(self):
        session = self._flowed(80, value="lightcycle-workflows")
        long_box = _painted_box_width(session, "backlog")
        long_height = _block_height(session, "backlog")

        session.app.query_one(BacklogView)._render_filter_bar(None, 149)
        session.pause()

        self.assertGreater(_painted_box_width(session, "backlog"), long_box)
        self.assertEqual(_block_height(session, "backlog"), long_height)

    def test_table_starts_directly_below_the_block_at_both_heights(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        for width in (80, 49):
            session = self._flowed(width, store=store)
            block = session.app.query_one("#backlog-filter-block")
            table = session.app.query_one(BacklogTable)
            self.assertEqual(table.region.y, block.region.y + block.region.height)

    def test_resize_alone_reflows_the_row_in_both_directions(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = _launch_sized(100, 1, store)
        self.addCleanup(session.close)
        self.assertEqual(_block_height(session, "backlog"), 4)

        session.resize(40, 30)
        self.assertEqual(_block_height(session, "backlog"), 5)
        self.assertTrue(last_text_row(session.app, "backlog").rstrip().endswith("1 items"))

        session.resize(100, 30)
        self.assertEqual(_block_height(session, "backlog"), 4)

    def test_overlong_value_is_truncated_with_an_ellipsis_not_dropped(self):
        session = self._flowed(40, value="x" * 60)

        text = block_text(session.app, "backlog")
        self.assertIn("PROJECT xxx", text)
        self.assertIn("…", text)
        self.assertTrue(last_text_row(session.app, "backlog").rstrip().endswith("149 items"))


class TestBacklogEmptyStates(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def _filter_to_lightcycle(self, session):
        session.app._backlog_project_filter = "lightcycle"
        session.run(session.app._refresh)
        session.pause()

    def test_overall_empty_shows_a_calm_message_instead_of_a_blank_area(self):
        session = self._launch(FakeStore())

        table = session.app.query_one(BacklogTable)
        self.assertFalse(table.display)
        widget = session.app.query_one("#backlog-empty-overall", Static)
        self.assertTrue(widget.display)
        self.assertEqual(_rendered_text(widget).strip(), "Nothing in the backlog.")

    def test_filtered_empty_names_the_project_with_a_colour_split_and_a_hint(self):
        store = FakeStore()
        store.add_project("lightcycle")
        other = store.create_item("other project item", "a description")
        store.add_artifact(other, "repo", "other")
        session = self._launch(store)

        self._filter_to_lightcycle(session)

        message_widget = session.app.query_one("#backlog-empty-filtered-message", Static)
        self.assertTrue(message_widget.display)
        strip = message_widget.render_line(0)
        rendered = "".join(segment.text for segment in strip)
        self.assertEqual(rendered.strip(), "No backlog items for lightcycle.")
        project_style = next(s.style for s in strip if "lightcycle" in s.text)
        rest_style = next(s.style for s in strip if s.text.strip() and "lightcycle" not in s.text)
        self.assertEqual(_colour_of(project_style), COLOURS["text"].lower())
        self.assertEqual(_colour_of(rest_style), COLOURS["dim"].lower())

        hint_widget = session.app.query_one("#backlog-empty-filtered-hint", Static)
        self.assertTrue(hint_widget.display)
        self.assertEqual(_rendered_text(hint_widget).strip(), "Press f to check All.")

    def test_item_becoming_available_replaces_the_filtered_empty_message_with_the_list(self):
        store = FakeStore()
        store.add_project("lightcycle")
        other = store.create_item("other project item", "a description")
        store.add_artifact(other, "repo", "other")
        session = self._launch(store)
        self._filter_to_lightcycle(session)

        new_item = store.create_item("new item", "a description", project="lightcycle")
        session.poll_tick()

        table = session.app.query_one(BacklogTable)
        self.assertTrue(table.display)
        self.assertIn(new_item, table.rows)
        self.assertFalse(session.app.query_one("#backlog-empty-filtered-message", Static).display)


class TestBacklogFooter(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_rows_present_shows_the_backlog_shortcuts(self):
        store = FakeStore()
        store.create_item("todo item", "a description")

        session = self._launch(store)

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, BACKLOG_SHORTCUTS)

    def test_overall_empty_shows_the_trimmed_shortcuts(self):
        session = self._launch(FakeStore())

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, BACKLOG_EMPTY_SHORTCUTS)

    def test_filtered_empty_shows_the_filter_reachable_shortcuts(self):
        store = FakeStore()
        store.add_project("lightcycle")
        other = store.create_item("other project item", "a description")
        store.add_artifact(other, "repo", "other")
        session = self._launch(store)

        session.app._backlog_project_filter = "lightcycle"
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(
            session.app.query_one(ShortcutBar).shortcuts, BACKLOG_FILTERED_EMPTY_SHORTCUTS
        )

    def test_returning_to_priority_list_restores_the_global_shortcuts(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)

        for _ in range(3):
            session.press("]")

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, GLOBAL_SHORTCUTS)

    def test_focusing_the_search_box_with_rows_present_shows_the_search_shortcuts(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)

        session.press("/")

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, BACKLOG_SEARCH_SHORTCUTS)

    def test_focusing_the_search_box_with_zero_filtered_rows_shows_the_search_empty_shortcuts(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        app.query_one(BacklogFilterInput).value = "nonexistent"
        session.settle_backlog_filter()

        self.assertEqual(app.query_one(ShortcutBar).shortcuts, BACKLOG_SEARCH_EMPTY_SHORTCUTS)

    def test_leaving_the_search_box_restores_the_shortcuts_the_row_state_calls_for(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        session.press("escape")

        self.assertEqual(app.query_one(ShortcutBar).shortcuts, BACKLOG_SHORTCUTS)


class TestBacklogSearchInput(unittest.TestCase):
    def _launch(self, store):
        session = _launch_backlog(store)
        self.addCleanup(session.close)
        return session

    def test_typing_f_while_focused_types_a_character_instead_of_opening_the_picker(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        session.press("f")

        self.assertNotIsInstance(app.screen, ProjectFilterPicker)
        self.assertEqual(app.query_one(BacklogFilterInput).value, "f")

    def test_typing_q_while_focused_types_a_character_instead_of_quitting(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        session.press("q")

        self.assertEqual(app.query_one(BacklogFilterInput).value, "q")

    def test_typing_bracket_while_focused_types_a_character_instead_of_switching_view(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        session.press("[")

        self.assertEqual(app.query_one(BacklogFilterInput).value, "[")
        self.assertEqual(app._view, "backlog")

    def test_on_input_changed_ignores_events_from_other_widgets(self):
        session = self._launch(FakeStore())
        app = session.app

        class _OtherInput:
            id = "some-other-widget"

        class _OtherChanged:
            input = _OtherInput()
            value = "term"

        app.on_input_changed(_OtherChanged())

        self.assertIsNone(app._backlog_text_filter)

    def test_escape_returns_focus_to_the_table_without_clearing_the_term(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "term"
        session.pause()
        self.assertEqual(app._backlog_text_filter, "term")

        session.press("escape")

        self.assertIs(app.focused, app.query_one(BacklogTable))
        self.assertEqual(app._backlog_text_filter, "term")
        self.assertEqual(search.value, "term")

    def test_down_moves_focus_to_the_table_leaving_the_term_and_rows_unchanged(self):
        store = FakeStore()
        store.create_item("widget one", "a description")
        store.create_item("gadget two", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "widget"
        session.settle_backlog_filter()

        session.press("down")

        self.assertIs(app.focused, app.query_one(BacklogTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(BacklogTable).row_count, 1)

    def test_up_moves_focus_to_the_table_leaving_the_term_and_rows_unchanged(self):
        store = FakeStore()
        store.create_item("widget one", "a description")
        store.create_item("gadget two", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "widget"
        session.settle_backlog_filter()

        session.press("up")

        self.assertIs(app.focused, app.query_one(BacklogTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(BacklogTable).row_count, 1)

    def test_enter_leaves_the_search_box_with_the_term_and_results_unchanged_then_a_second_enter_opens_the_hub(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        item = store.create_item("widget one", "a description")
        store.create_item("gadget two", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "widget"
        session.settle_backlog_filter()

        session.press("enter")

        self.assertIs(app.focused, app.query_one(BacklogTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(BacklogTable).row_count, 1)

        session.press("enter")

        self.assertIsInstance(app.screen, NodeHubScreen)
        self.assertEqual(app.screen._node_id, item)

    def test_enter_with_zero_filtered_rows_leaves_the_search_box(self):
        store = FakeStore()
        store.create_item("widget one", "a description")
        session = self._launch(store)
        app = session.app
        default_screen = app.screen

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "nonexistent"
        session.settle_backlog_filter()

        session.press("enter")

        self.assertIs(app.screen, default_screen)
        self.assertIs(app.focused, app.query_one(BacklogTable))

    def test_tab_leaves_the_search_input_without_discarding_the_term_or_changing_the_view(self):
        store = FakeStore()
        store.create_item("widget one", "a description")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(BacklogFilterInput)
        search.value = "widget"
        session.pause()

        session.press("tab")

        self.assertEqual(app._view, "backlog")
        self.assertEqual(search.value, "widget")
        self.assertIs(app.focused, app.query_one(BacklogTable))

    def test_typing_rapidly_produces_exactly_one_scoped_refresh_after_settling(self):
        session = self._launch(FakeStore())

        session.press("/")
        search = session.app.query_one(BacklogFilterInput)
        with patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh:
            def _type_without_yielding_to_the_debounce_timer():
                for char in "widget":
                    search.value += char
                    session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_without_yielding_to_the_debounce_timer)
            backlog_refresh.assert_not_called()

            session.settle_backlog_filter()

            backlog_refresh.assert_called_once()

    def test_typing_rapidly_cancels_the_previous_pending_timer(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        search = session.app.query_one(BacklogFilterInput)
        with patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh:
            def _type_first_char():
                search.value = "w"
                session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_first_char)
            first_timer = app._backlog_filter_timer

            def _type_second_char():
                search.value = "wi"
                session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_second_char)
            self.assertIsNot(app._backlog_filter_timer, first_timer)

            session.settle_backlog_filter()

            backlog_refresh.assert_called_once()

    def test_a_settled_backlog_filter_refreshes_the_backlog_view_only(self):
        session = self._launch(FakeStore())

        with patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh, \
                patch.object(LightcycleApp, "_refresh_done_view") as done_refresh, \
                patch.object(LightcycleApp, "_apply_view_visibility") as apply_visibility, \
                patch("lightcycle.adapters.tui.app.StatusUseCase") as status_uc, \
                patch("lightcycle.adapters.tui.app.PoolRunningUseCase") as pool_uc, \
                patch("lightcycle.adapters.tui.app.BreakerStatusUseCase") as breaker_uc:
            session.press("/")
            session.press("w")
            session.settle_backlog_filter()

            backlog_refresh.assert_called_once()
            done_refresh.assert_not_called()
            apply_visibility.assert_not_called()
            status_uc.assert_not_called()
            pool_uc.assert_not_called()
            breaker_uc.assert_not_called()

    def test_escape_cancels_a_pending_debounced_refresh(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        session.press("w")
        with patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh:
            session.press("escape")

            self.assertIsNone(app._backlog_filter_timer)
            backlog_refresh.assert_not_called()

    def test_switching_tabs_cancels_a_pending_debounced_backlog_refresh(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        session.press("w")
        with patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh:
            session.press("tab")
            session.press("]")

            self.assertIsNone(app._backlog_filter_timer)
            backlog_refresh.assert_not_called()


class TestPriorityListShapeGuardUnaffectedByBacklogChanges(unittest.TestCase):
    def _launch(self, store):
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        return session

    def test_unchanged_priority_shape_still_takes_the_cheap_path_after_a_poll(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")
        session = self._launch(store)

        with patch.object(LightcycleApp, "_rebuild_table") as rebuild, \
                patch.object(LightcycleApp, "_update_cells") as update:
            session.run(session.app._refresh)
            session.pause()
            rebuild.assert_not_called()
            update.assert_called_once()

    def test_stacked_mismatch_forces_rebuild_even_with_unchanged_shape(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")
        session = self._launch(store)
        self.assertFalse(session.app._priority_stacked)

        session.app._priority_stacked = True
        with patch.object(LightcycleApp, "_rebuild_table") as rebuild, \
                patch.object(LightcycleApp, "_update_cells") as update:
            session.run(session.app._refresh)
            session.pause()
            rebuild.assert_called_once()
            update.assert_not_called()


    def test_row_keys_that_differ_from_the_table_force_rebuild_even_with_unchanged_shape(self):
        store = FakeStore()
        create_owned_step(store, "queued", stage="build", role="agent")
        session = self._launch(store)
        table = session.app.query_one(PriorityTable)
        session.run(lambda: table.add_row("x", key="LC-999.7"))

        with patch.object(LightcycleApp, "_update_cells") as update:
            session.run(session.app._refresh)
            session.pause()
            update.assert_not_called()

        self.assertNotIn("LC-999.7", {key.value for key in table.rows})


class TestPriorityRebuildGapAtFloorWidth(unittest.TestCase):
    _ITEM = "LC-500"
    _ID = "LC-500.1"
    _PROJECT = "lightcycle"
    _STEP = "code-review-rounds"

    def _floor_terminal_width(self):
        glyph_total = PRIORITY_CONTINUATION_INDENT
        atomic_values = {
            "id": [self._ITEM],
            "project": [self._PROJECT],
            "step": [self._STEP],
            "time": [""],
        }
        atomic_total = sum(max(1, atomic_column_width(v)) for v in atomic_values.values())
        first_line_width = glyph_total + atomic_total
        floor_width = max(first_line_width, PRIORITY_CONTINUATION_INDENT + FLEXIBLE_MINIMUM)
        row_budget = floor_width - 1
        return row_budget + 2 + 2 * len(DATA_COLUMNS) + scrollbar_reservation_width(PriorityTable)

    def _launch(self):
        store = FakeStore()
        store.create_item("queued item", "a description", id=self._ITEM)
        store.create_step(stage=self._STEP, role="agent",
                          item=self._ITEM, id=self._ID)
        store.edit_node(self._ITEM, project=self._PROJECT)
        width = self._floor_terminal_width()
        session = launch(make_test_container(store=store), size=(width, 24))
        self.addCleanup(session.close)
        return session

    def test_first_poll_enters_floor_state_without_populating_the_table(self):
        session = self._launch()
        table = session.app.query_one(PriorityTable)

        self.assertTrue(session.app._priority_floor)
        self.assertTrue(session.app._priority_needs_rebuild)
        self.assertEqual(table.row_count, 0)

    def test_second_poll_with_unchanged_shape_does_not_raise_and_stays_at_floor(self):
        session = self._launch()
        table = session.app.query_one(PriorityTable)
        floor_static = session.app.query_one("#priority-list-floor")

        session.poll_tick()

        self.assertTrue(session.app._priority_floor)
        self.assertTrue(session.app._priority_needs_rebuild)
        self.assertEqual(table.row_count, 0)

        region = floor_static.region
        strips = session.app.screen._compositor.render_strips()
        painted = "".join(
            "".join(seg.text for seg in strips[y]) for y in range(region.y, region.y + region.height)
        )
        self.assertIn("Widen the terminal", painted)

    def test_resize_wide_clears_the_floor_and_renders_the_table(self):
        session = self._launch()
        self.assertTrue(session.app._priority_floor)

        session.resize(220, 24)

        table = session.app.query_one(PriorityTable)
        floor_static = session.app.query_one("#priority-list-floor")
        self.assertTrue(table.display)
        self.assertEqual(table.row_count, len(session.app._last_priority_rows))
        self.assertFalse(floor_static.display)


def _launch_done(store, **kwargs):
    session = launch(make_test_container(store=store, **kwargs))
    session.press("]")
    session.press("]")
    return session


def _done_cell(session, row_id, column):
    table = session.app.query_one(DoneTable)
    return _cell_text(table.get_cell(row_key(session, row_id), column))


class TestDoneTabSwitch(unittest.TestCase):
    def _launch(self, store=None):
        session = launch(make_test_container(store=store or FakeStore()))
        self.addCleanup(session.close)
        return session

    def test_two_presses_shows_done_in_place_of_priority_and_backlog(self):
        session = self._launch()

        session.press("]")
        session.press("]")

        self.assertTrue(session.app.query_one(DoneView).display)
        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-done").classes)

    def test_three_presses_shows_report(self):
        session = self._launch()

        session.press("]")
        session.press("]")
        session.press("]")

        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertTrue(session.app.query_one(ReportView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-report").classes)

    def test_four_presses_returns_to_priority(self):
        session = self._launch()

        for _ in range(4):
            session.press("]")

        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertFalse(session.app.query_one(ReportView).display)
        self.assertIn("tab-active", session.app.query_one("#tab-current-work").classes)


_DONE_STORE_READS = (
    "all_items_including_done", "closed_items", "labels_of_many", "step_usages_of_many",
    "closed_items_signature",
)


def _record_store_reads(store):
    reads = []
    for name in _DONE_STORE_READS:
        original = getattr(store, name)

        def wrapped(*args, _original=original, _name=name, **kwargs):
            reads.append((_name, threading.get_ident()))
            return _original(*args, **kwargs)

        setattr(store, name, wrapped)
    return reads


def _closed_store_of(count):
    store = FakeStore()
    ids = []
    for i in range(count):
        item = store.create_item("done item %d" % i, "a description")
        store.complete_node(item, "merged")
        ids.append(item)
    return store, ids


class TestDoneBackgroundLoad(unittest.TestCase):
    def _launch(self, store, done_compute=None):
        session = launch(make_test_container(store=store), done_compute=done_compute)
        self.addCleanup(session.close)
        return session

    def _blocking_compute(self, store, calls=None):
        from lightcycle.adapters.tui.done_list import DoneLoad

        release = threading.Event()
        self.addCleanup(release.set)
        real = DoneLoad(store).execute

        def compute(request):
            if calls is not None:
                calls.append(request)
            release.wait(30)
            return real(request)

        return release, compute

    def _counting_compute(self, store, calls):
        from lightcycle.adapters.tui.done_list import DoneLoad

        real = DoneLoad(store).execute

        def compute(request):
            calls.append(request)
            return real(request)

        return compute

    def test_the_done_tab_is_active_while_the_load_is_still_running(self):
        store, ids = _closed_store_of(2)
        release, compute = self._blocking_compute(store)
        session = self._launch(store, done_compute=compute)

        session.press_nowait("]")
        session.press_nowait("]")
        session._run(session.pilot.pause())

        self.assertIn("tab-active", session.app.query_one("#tab-done").classes)
        self.assertTrue(session.app.query_one(DoneView).display)
        self.assertTrue(session.app.query_one("#done-loading").display)
        release.set()
        session.pause()
        self.assertEqual(session.app.query_one(DoneTable).row_count, 2)
        self.assertFalse(session.app.query_one("#done-loading").display)

    def test_entering_done_makes_no_store_read_on_the_ui_thread(self):
        store, _ids = _closed_store_of(2)
        reads = _record_store_reads(store)
        session = self._launch(store)

        session.press("]")
        session.press("]")

        self.assertTrue(reads)
        self.assertNotIn(threading.get_ident(), [thread for _name, thread in reads])

    def test_a_poll_with_no_new_closed_item_starts_no_load(self):
        store, _ids = _closed_store_of(2)
        calls = []
        session = self._launch(store, done_compute=self._counting_compute(store, calls))
        session.press("]")
        session.press("]")
        before = len(calls)

        session.poll_tick()

        self.assertEqual(len(calls), before)
        self.assertEqual(session.app.query_one(DoneTable).row_count, 2)

    def test_a_poll_after_an_item_closes_reloads_done(self):
        store, _ids = _closed_store_of(2)
        calls = []
        session = self._launch(store, done_compute=self._counting_compute(store, calls))
        session.press("]")
        session.press("]")
        before = len(calls)
        extra = store.create_item("a late close", "a description")
        store.complete_node(extra, "merged")

        session.poll_tick()

        self.assertEqual(len(calls), before + 1)
        self.assertIn(extra, session.app.query_one(DoneTable).rows)

    def test_a_load_finishing_after_leaving_done_is_discarded(self):
        store, _ids = _closed_store_of(2)
        calls = []
        release, compute = self._blocking_compute(store, calls)
        session = self._launch(store, done_compute=compute)
        session.press_nowait("]")
        session.press_nowait("]")
        session.press_nowait("]")

        release.set()
        session.pause()

        self.assertEqual(session.app.query_one(DoneTable).row_count, 0)
        self.assertIsNone(session.app._done_loaded_key)
        session.press("]")
        session.press("]")
        session.press("]")
        self.assertEqual(session.app._view, "done")
        self.assertEqual(len(calls), 2)
        self.assertEqual(session.app.query_one(DoneTable).row_count, 2)

    def test_a_result_for_changed_filters_is_discarded_and_one_reload_follows(self):
        store = FakeStore()
        alpha = store.create_item("alpha item", "a description")
        store.complete_node(alpha, "merged")
        beta = store.create_item("beta item", "a description")
        store.complete_node(beta, "merged")
        calls = []
        release, compute = self._blocking_compute(store, calls)
        session = self._launch(store, done_compute=compute)
        session.press_nowait("]")
        session.press_nowait("]")
        session._run(session.pilot.pause())
        session.app._done_text_filter = "alp"
        session.run(session.app._on_done_filter_settled)
        session.app._done_text_filter = "beta"
        session.run(session.app._on_done_filter_settled)

        release.set()
        session.pause()

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1].text, "beta")
        self.assertEqual(list(session.app.query_one(DoneTable).rows), [beta])

    def test_a_failed_first_load_shows_unavailable_and_the_next_poll_retries(self):
        from lightcycle.adapters.tui.done_list import DoneLoad

        store, ids = _closed_store_of(1)
        real = DoneLoad(store).execute
        attempts = []

        def compute(request):
            attempts.append(request)
            if len(attempts) == 1:
                raise RuntimeError("boom")
            return real(request)

        session = self._launch(store, done_compute=compute)
        session.press("]")
        session.press("]")

        loading = session.app.query_one("#done-loading", Static)
        self.assertTrue(loading.display)
        self.assertIn("Done items unavailable", _rendered_text(loading))

        session.poll_tick()

        self.assertEqual(list(session.app.query_one(DoneTable).rows), ids)

    def test_the_project_picker_counts_come_from_the_last_load_without_a_store_read(self):
        store, _ids = _closed_store_of(2)
        reads = _record_store_reads(store)
        session = self._launch(store)
        session.press("]")
        session.press("]")
        reads.clear()

        session.press("f")

        self.assertEqual(reads, [])
        labels = [label for label, _count in _picker_rows(session)]
        self.assertIn("All", labels)
        counts = session.app._done_counts
        self.assertEqual(
            dict(_picker_rows(session))["All (no automation)"], str(counts.no_automation_count))

    def test_the_day_picker_does_not_open_before_the_first_load(self):
        store, _ids = _closed_store_of(1)
        release, compute = self._blocking_compute(store)
        session = self._launch(store, done_compute=compute)
        session.press_nowait("]")
        session.press_nowait("]")
        session._run(session.pilot.pause())

        session.press_nowait("d")
        session._run(session.pilot.pause())

        self.assertFalse(isinstance(session.app.screen, DayFilterPicker))
        release.set()
        session.pause()


class TestDoneRows(unittest.TestCase):
    def _launch(self, store):
        session = _launch_done(store)
        self.addCleanup(session.close)
        return session

    def test_closed_items_render_as_rows_once_done_is_current(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")

        session = self._launch(store)

        table = session.app.query_one(DoneTable)
        self.assertIn(item, table.rows)
        self.assertEqual(_done_cell(session, item, "id"), item)
        self.assertEqual(_done_cell(session, item, "title"), "done item")

    def test_open_items_are_not_listed(self):
        store = FakeStore()
        store.create_item("still open", "a description")

        session = self._launch(store)

        self.assertEqual(session.app.query_one(DoneTable).row_count, 0)


class TestDoneFilterRowFlow(unittest.TestCase):
    DAY = DayFilter.day(datetime.date(2026, 9, 20))

    def _flowed(self, width, project=None, day=DAY, count=149, store=None):
        session = _launch_sized(width, 2, store)
        self.addCleanup(session.close)
        session.app.query_one(DoneView)._render_filter_bar(project, day, count, CATEGORY_ALL)
        session.pause()
        return session

    def test_wide_row_has_project_day_and_count_in_order_on_one_line(self):
        session = self._flowed(80)

        self.assertEqual(_block_height(session, "done"), 4)
        row = block_rows(session.app, "done")[1]
        self.assertLess(row.index("SEARCH"), row.index("PROJECT All"))
        self.assertLess(row.index("PROJECT All"), row.index("DAY 2026-09-20"))
        self.assertTrue(row.rstrip().endswith("149 items"))
        self.assertEqual(_painted_box_width(session, "done"), 80 - 10 - 13 - 16 - 11)

    def test_count_takes_the_second_line_alone_when_only_it_does_not_fit(self):
        session = self._flowed(60)

        self.assertEqual(_block_height(session, "done"), 5)
        rows = block_rows(session.app, "done")
        self.assertIn("DAY 2026-09-20", rows[1])
        self.assertEqual(rows[3].strip(), "149 items")
        self.assertTrue(rows[3].rstrip().endswith("149 items"))

    def test_day_moves_to_the_second_line_with_the_count_after_it(self):
        session = self._flowed(50)

        rows = block_rows(session.app, "done")
        self.assertNotIn("DAY", rows[1])
        self.assertTrue(rows[3].startswith("DAY 2026-09-20"))
        self.assertTrue(rows[3].rstrip().endswith("149 items"))

    def test_box_is_exactly_the_minimum_where_day_just_still_fits(self):
        session = self._flowed(55)

        self.assertIn("DAY 2026-09-20", block_rows(session.app, "done")[1])
        self.assertEqual(_painted_box_width(session, "done"), SEARCH_MIN_WIDTH)

    def test_day_moves_to_line_two_one_column_narrower(self):
        session = self._flowed(54)

        self.assertNotIn("DAY", block_rows(session.app, "done")[1])
        self.assertEqual(_painted_box_width(session, "done"), 54 - 10 - 13)

    def test_box_is_one_column_wider_one_column_past_the_boundary(self):
        session = self._flowed(56)

        self.assertEqual(_painted_box_width(session, "done"), SEARCH_MIN_WIDTH + 1)

    def test_each_value_appears_next_to_its_own_label(self):
        session = self._flowed(90, project="proj-a", day=None)
        text = block_text(session.app, "done")
        self.assertIn("PROJECT proj-a", text)
        self.assertIn("DAY All", text)

        session.app.query_one(DoneView)._render_filter_bar("proj-a", self.DAY, 1)
        session.pause()
        text = block_text(session.app, "done")
        self.assertIn("PROJECT proj-a", text)
        self.assertIn("DAY 2026-09-20", text)
        self.assertTrue(last_text_row(session.app, "done").rstrip().endswith("1 items"))

    def test_table_starts_directly_below_the_block_at_both_heights(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        for width in (90, 50):
            session = self._flowed(width, store=store)
            block = session.app.query_one("#done-filter-block")
            table = session.app.query_one(DoneTable)
            self.assertEqual(table.region.y, block.region.y + block.region.height)

    def test_resize_alone_reflows_the_row_in_both_directions(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = _launch_sized(100, 2, store)
        self.addCleanup(session.close)
        self.assertEqual(_block_height(session, "done"), 4)

        session.resize(70, 30)
        self.assertEqual(_block_height(session, "done"), 5)
        self.assertTrue(last_text_row(session.app, "done").rstrip().endswith("1 items"))

        session.resize(100, 30)
        self.assertEqual(_block_height(session, "done"), 4)


class TestDoneEmptyStates(unittest.TestCase):
    def _launch(self, store):
        session = _launch_done(store)
        self.addCleanup(session.close)
        return session

    def test_overall_empty_shows_a_calm_message(self):
        session = self._launch(FakeStore())

        widget = session.app.query_one("#done-empty-overall", Static)
        self.assertTrue(widget.display)
        self.assertEqual(_rendered_text(widget).strip(), "Nothing is done yet.")


class TestDoneFooter(unittest.TestCase):
    def _launch(self, store):
        session = _launch_done(store)
        self.addCleanup(session.close)
        return session

    def test_rows_present_shows_the_done_shortcuts(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")

        session = self._launch(store)

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, DONE_SHORTCUTS)

    def test_overall_empty_shows_the_trimmed_shortcuts(self):
        session = self._launch(FakeStore())

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, DONE_EMPTY_SHORTCUTS)

    def test_filtered_empty_shows_the_filter_reachable_shortcuts(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.add_artifact(item, "repo", "other")
        store.complete_node(item, "merged")
        session = self._launch(store)

        session.app._done_project_filter = "lightcycle"
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(
            session.app.query_one(ShortcutBar).shortcuts, DONE_FILTERED_EMPTY_SHORTCUTS
        )

    def test_focusing_the_search_box_with_rows_present_shows_the_search_shortcuts(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)

        session.press("/")

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, DONE_SEARCH_SHORTCUTS)

    def test_focusing_the_search_box_with_zero_filtered_rows_shows_the_search_empty_shortcuts(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        app.query_one(DoneFilterInput).value = "nonexistent"
        session.settle_done_filter()

        self.assertEqual(app.query_one(ShortcutBar).shortcuts, DONE_SEARCH_EMPTY_SHORTCUTS)

    def test_leaving_the_search_box_restores_the_shortcuts_the_row_state_calls_for(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        session.press("escape")

        self.assertEqual(app.query_one(ShortcutBar).shortcuts, DONE_SHORTCUTS)


class TestDoneSearchInput(unittest.TestCase):
    def _launch(self, store):
        session = _launch_done(store)
        self.addCleanup(session.close)
        return session

    def test_on_input_changed_sets_the_done_text_filter_and_refreshes(self):
        store = FakeStore()
        keep = store.create_item("keep this", "a description")
        store.complete_node(keep, "merged")
        drop = store.create_item("drop this", "a description")
        store.complete_node(drop, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "keep"
        session.settle_done_filter()

        self.assertEqual(app._done_text_filter, "keep")
        self.assertEqual(app.query_one(DoneTable).row_count, 1)

    def test_escape_returns_focus_to_the_table_without_clearing_the_term(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "term"
        session.pause()
        self.assertEqual(app._done_text_filter, "term")

        session.press("escape")

        self.assertIs(app.focused, app.query_one(DoneTable))
        self.assertEqual(app._done_text_filter, "term")
        self.assertEqual(search.value, "term")

    def test_down_moves_focus_to_the_table_leaving_the_term_and_rows_unchanged(self):
        store = FakeStore()
        widget_item = store.create_item("widget one", "a description")
        store.complete_node(widget_item, "merged")
        gadget_item = store.create_item("gadget two", "a description")
        store.complete_node(gadget_item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "widget"
        session.settle_done_filter()

        session.press("down")

        self.assertIs(app.focused, app.query_one(DoneTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(DoneTable).row_count, 1)

    def test_up_moves_focus_to_the_table_leaving_the_term_and_rows_unchanged(self):
        store = FakeStore()
        widget_item = store.create_item("widget one", "a description")
        store.complete_node(widget_item, "merged")
        gadget_item = store.create_item("gadget two", "a description")
        store.complete_node(gadget_item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "widget"
        session.settle_done_filter()

        session.press("up")

        self.assertIs(app.focused, app.query_one(DoneTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(DoneTable).row_count, 1)

    def test_tab_leaves_the_search_input_without_discarding_the_term_or_changing_the_view(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "term"
        session.pause()

        session.press("tab")

        self.assertEqual(app._view, "done")
        self.assertEqual(search.value, "term")
        self.assertIs(app.focused, app.query_one(DoneTable))

    def test_enter_leaves_the_search_box_with_the_term_and_results_unchanged_then_a_second_enter_opens_the_hub(self):
        from lightcycle.adapters.tui.hub import NodeHubScreen

        store = FakeStore()
        widget_item = store.create_item("widget one", "a description")
        store.complete_node(widget_item, "merged")
        gadget_item = store.create_item("gadget two", "a description")
        store.complete_node(gadget_item, "merged")
        session = self._launch(store)
        app = session.app

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "widget"
        session.settle_done_filter()

        session.press("enter")

        self.assertIs(app.focused, app.query_one(DoneTable))
        self.assertEqual(search.value, "widget")
        self.assertEqual(app.query_one(DoneTable).row_count, 1)

        session.press("enter")

        self.assertIsInstance(app.screen, NodeHubScreen)
        self.assertEqual(app.screen._node_id, widget_item)

    def test_enter_with_zero_filtered_rows_leaves_the_search_box(self):
        store = FakeStore()
        item = store.create_item("widget one", "a description")
        store.complete_node(item, "merged")
        session = self._launch(store)
        app = session.app
        default_screen = app.screen

        session.press("/")
        search = app.query_one(DoneFilterInput)
        search.value = "nonexistent"
        session.settle_done_filter()

        session.press("enter")

        self.assertIs(app.screen, default_screen)
        self.assertIs(app.focused, app.query_one(DoneTable))

    def test_on_priority_slash_does_not_focus_the_done_search_box(self):
        session = launch(make_test_container(store=FakeStore()))
        self.addCleanup(session.close)

        session.press("/")

        self.assertNotIsInstance(session.app.focused, DoneFilterInput)

    def test_typing_rapidly_produces_exactly_one_scoped_refresh_after_settling(self):
        session = self._launch(FakeStore())

        session.press("/")
        search = session.app.query_one(DoneFilterInput)
        with patch.object(LightcycleApp, "_refresh_done_view") as done_refresh:
            def _type_without_yielding_to_the_debounce_timer():
                for char in "widget":
                    search.value += char
                    session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_without_yielding_to_the_debounce_timer)
            done_refresh.assert_not_called()

            session.settle_done_filter()

            done_refresh.assert_called_once()

    def test_typing_rapidly_cancels_the_previous_pending_timer(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        search = session.app.query_one(DoneFilterInput)
        with patch.object(LightcycleApp, "_refresh_done_view") as done_refresh:
            def _type_first_char():
                search.value = "w"
                session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_first_char)
            first_timer = app._done_filter_timer

            def _type_second_char():
                search.value = "wi"
                session.app.on_input_changed(Input.Changed(search, search.value))

            session.run(_type_second_char)
            self.assertIsNot(app._done_filter_timer, first_timer)

            session.settle_done_filter()

            done_refresh.assert_called_once()

    def test_a_settled_done_filter_refreshes_the_done_view_only(self):
        session = self._launch(FakeStore())

        with patch.object(LightcycleApp, "_refresh_done_view") as done_refresh, \
                patch.object(LightcycleApp, "_refresh_backlog_view") as backlog_refresh, \
                patch.object(LightcycleApp, "_apply_view_visibility") as apply_visibility, \
                patch("lightcycle.adapters.tui.app.StatusUseCase") as status_uc, \
                patch("lightcycle.adapters.tui.app.PoolRunningUseCase") as pool_uc, \
                patch("lightcycle.adapters.tui.app.BreakerStatusUseCase") as breaker_uc:
            session.press("/")
            session.press("w")
            session.settle_done_filter()

            done_refresh.assert_called_once()
            backlog_refresh.assert_not_called()
            apply_visibility.assert_not_called()
            status_uc.assert_not_called()
            pool_uc.assert_not_called()
            breaker_uc.assert_not_called()

    def test_escape_cancels_a_pending_debounced_refresh(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        session.press("w")
        with patch.object(LightcycleApp, "_refresh_done_view") as done_refresh:
            session.press("escape")

            self.assertIsNone(app._done_filter_timer)
            done_refresh.assert_not_called()

    def test_switching_tabs_cancels_a_pending_debounced_done_refresh(self):
        session = self._launch(FakeStore())
        app = session.app

        session.press("/")
        session.press("w")
        with patch.object(LightcycleApp, "_refresh_done_view") as done_refresh:
            session.press("tab")
            session.press("]")

            self.assertIsNone(app._done_filter_timer)
            done_refresh.assert_not_called()


def _spy_children_and_history_calls(store):
    calls = {"children": 0, "history": 0}
    original_children = store.children
    original_history = store.history

    def counted_children(item_id):
        calls["children"] += 1
        return original_children(item_id)

    def counted_history(tid):
        calls["history"] += 1
        return original_history(tid)

    store.children = counted_children
    store.history = counted_history
    return calls


def _closed_item_with_cost(store):
    item = store.create_item("done item", "a description")
    step = store.create_step(stage="build", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([step], 300)
    seed_usage(store, step, 100, 10, 0, 0, 2.50, "list", None)
    store.complete_node(step, "done")
    store.complete_node(item, "merged")
    return item


class TestDoneCostTimeGatedOffThePoll(unittest.TestCase):
    def test_polling_while_on_priority_never_computes_done_cost_or_time(self):
        store = FakeStore()
        _closed_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "priority")

        calls = _spy_children_and_history_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)

    def test_polling_while_on_backlog_never_computes_done_cost_or_time(self):
        store = FakeStore()
        _closed_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        self.assertEqual(session.app._view, "backlog")

        calls = _spy_children_and_history_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)

    def test_switching_to_done_computes_cost_and_time_immediately_without_a_poll(self):
        store = FakeStore()
        item = _closed_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)

        session.press("]")
        session.press("]")

        self.assertEqual(session.app._view, "done")
        self.assertEqual(_done_cell(session, item, "cost"), "$2.50")

    def test_revisiting_an_already_computed_day_does_not_recompute(self):
        store = FakeStore()
        a = _closed_item_with_cost(store)
        store._records[a]["closed_at"] = "2026-01-01T10:00:00+00:00"
        b = store.create_item("other day item", "a description")
        store.complete_node(b, "merged")
        store._records[b]["closed_at"] = "2026-01-02T10:00:00+00:00"
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        app = session.app
        day_a = DayFilter.day(datetime.date(2026, 1, 1))
        day_b = DayFilter.day(datetime.date(2026, 1, 2))

        app._done_day_filter = day_a
        session.run(app._refresh)
        session.pause()

        calls = _spy_children_and_history_calls(store)

        app._done_day_filter = day_b
        session.run(app._refresh)
        session.pause()
        app._done_day_filter = day_a
        session.run(app._refresh)
        session.pause()

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)


def _active_item_with_cost(store):
    step = create_owned_step(store, "active item", stage="build", role="agent")
    store.assign(step, "worker-1")
    store.update_state(step, State.RUNNING)
    store.accrue_active_seconds([step], 300)
    seed_usage(store, step, 100, 10, 0, 0, 2.50, "list", None)
    return step


class TestPriorityCostTimeGatedOffThePoll(unittest.TestCase):
    def test_polling_while_on_backlog_never_computes_priority_cost_or_time(self):
        store = FakeStore()
        _active_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        self.assertEqual(session.app._view, "backlog")

        calls = _spy_children_and_history_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)

    def test_polling_while_on_done_never_computes_priority_cost_or_time(self):
        store = FakeStore()
        _active_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        self.assertEqual(session.app._view, "done")

        calls = _spy_children_and_history_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["children"], 0)
        self.assertEqual(calls["history"], 0)

    def test_switching_to_priority_computes_cost_and_time_immediately_without_a_poll(self):
        store = FakeStore()
        step = _active_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        self.assertEqual(session.app._view, "backlog")

        session.press("[")

        self.assertEqual(session.app._view, "priority")
        self.assertEqual(_cell(session, step, "cost"), "$2.50")


def _spy_all_items_calls(store):
    calls = {"n": 0}
    original = store.all_items

    def counted():
        calls["n"] += 1
        return original()

    store.all_items = counted
    return calls


class TestBacklogRowsGatedOffThePoll(unittest.TestCase):
    def test_polling_while_on_priority_never_computes_backlog_rows(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "priority")

        calls = _spy_all_items_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)
        self.assertEqual(session.app._backlog_total, 0)
        self.assertEqual(session.app._backlog_filtered_count, 0)

    def test_polling_while_on_done_never_computes_backlog_rows(self):
        store = FakeStore()
        store.create_item("todo item", "a description")
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        self.assertEqual(session.app._view, "done")
        total_before = session.app._backlog_total
        filtered_before = session.app._backlog_filtered_count

        store.create_item("second todo item", "a description")
        calls = _spy_all_items_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)
        self.assertEqual(session.app._backlog_total, total_before)
        self.assertEqual(session.app._backlog_filtered_count, filtered_before)

    def test_switching_to_backlog_computes_rows_and_counts_immediately_without_a_poll(self):
        store = FakeStore()
        item = store.create_item("todo item", "a description")
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "priority")

        session.press("]")

        self.assertEqual(session.app._view, "backlog")
        self.assertIn(item, session.app.query_one(BacklogTable).rows)
        self.assertEqual(session.app._backlog_total, 1)
        self.assertEqual(session.app._backlog_filtered_count, 1)


def _spy_all_items_including_done_calls(store):
    calls = {"n": 0}
    original = store.all_items_including_done

    def counted():
        calls["n"] += 1
        return original()

    store.all_items_including_done = counted
    return calls


class TestDoneUseCaseGatedOffThePoll(unittest.TestCase):
    def test_polling_while_on_priority_never_scans_for_done_items(self):
        store = FakeStore()
        _closed_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "priority")

        calls = _spy_all_items_including_done_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)
        self.assertEqual(session.app._done_total, 0)
        self.assertEqual(session.app._done_filtered_count, 0)

    def test_polling_while_on_backlog_never_scans_for_done_items(self):
        store = FakeStore()
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        session.press("]")
        self.assertEqual(session.app._view, "backlog")
        total_before = session.app._done_total
        filtered_before = session.app._done_filtered_count

        _closed_item_with_cost(store)
        calls = _spy_all_items_including_done_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)
        self.assertEqual(session.app._done_total, total_before)
        self.assertEqual(session.app._done_filtered_count, filtered_before)

    def test_switching_to_done_computes_counts_and_rows_immediately_without_a_poll(self):
        store = FakeStore()
        item = _closed_item_with_cost(store)
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)

        session.press("]")
        session.press("]")

        self.assertEqual(session.app._view, "done")
        self.assertEqual(session.app._done_total, 1)
        self.assertEqual(session.app._done_filtered_count, 1)
        self.assertEqual(_done_cell(session, item, "id"), item)


def _picker_rows(session):
    from lightcycle.adapters.tui.design_system import CURSOR_GLYPH

    rows = []
    for option in session.app.screen.query(PickerOption):
        if not option.display:
            continue
        label = _rendered_text(option.query_one("#picker-option-label", Static))
        count = _rendered_text(option.query_one(".picker-option-count", Static))
        rows.append((label.replace(CURSOR_GLYPH.glyph, "").strip(), count.strip()))
    return rows


def _hidden_picker_labels(session):
    return [o.label_text.strip() for o in session.app.screen.query(PickerOption) if not o.display]


class TestDoneDayPicker(unittest.TestCase):
    def _launch_two_days(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        newer = store.create_item("newer item", "a description")
        store.complete_node(newer, "merged")
        store._records[newer]["closed_at"] = "2026-01-02T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 3, 9, 0, 0),
        )
        session.press("]")
        session.press("]")
        self.addCleanup(session.close)
        return session, older, newer

    def test_d_opens_the_day_picker_with_all_and_each_distinct_day(self):
        session, _older, _newer = self._launch_two_days()

        session.press("d")

        self.assertIsInstance(session.app.screen, DayFilterPicker)
        head = session.app.screen.query_one("#picker-head")
        self.assertEqual(_rendered_text(head).strip(), "Filter by day")
        self.assertEqual(_picker_rows(session), [
            ("All", "2"), ("\u25be January 2026", "2"), ("\u25be This week", "2"),
            ("2026-01-02 Fri", "1"), ("2026-01-01 Thu", "1"),
        ])

    def test_selecting_a_day_filters_immediately_and_closes_the_picker(self):
        session, older, newer = self._launch_two_days()

        session.press("d")
        session.press("down")
        session.press("down")
        session.press("down")
        session.press("enter")

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)
        table = session.app.query_one(DoneTable)
        self.assertEqual(table.row_count, 1)
        self.assertIn(row_key(session, newer), table.rows)
        self.assertNotIn(row_key(session, older), table.rows)

    def test_applying_a_week_filters_done_and_names_it_in_the_day_field(self):
        session, older, newer = self._launch_two_days()

        session.press("d")
        session.press("down")
        session.press("down")
        session.press("enter")

        self.assertEqual(session.app.query_one(DoneTable).row_count, 2)
        self.assertIn("DAY This week (2026-01-01 to 2026-01-03)", block_text(session.app, "done"))

    def test_applying_a_month_filters_done_to_that_month_only(self):
        session, older, newer = self._launch_two_days()
        session.app._container.store._records[older]["closed_at"] = "2025-12-20T10:00:00+00:00"

        session.press("d")
        session.press("down")
        session.press("enter")

        table = session.app.query_one(DoneTable)
        self.assertEqual(table.row_count, 1)
        self.assertIn(row_key(session, newer), table.rows)
        self.assertIn("DAY January 2026", block_text(session.app, "done"))

    def test_d_is_a_no_op_outside_the_done_tab(self):
        session = launch(make_test_container(store=FakeStore()))
        self.addCleanup(session.close)

        session.press("d")

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)


class TestDayFilterPicker(unittest.TestCase):
    def _launch(self, now=datetime.datetime(2026, 1, 3, 9, 0, 0)):
        store = FakeStore()
        for title, closed in (
            ("a", "2026-01-01T10:00:00+00:00"), ("b", "2026-01-02T10:00:00+00:00"),
            ("c", "2025-12-30T10:00:00+00:00"), ("d", "2025-11-10T10:00:00+00:00"),
        ):
            item = store.create_item(title, "a description")
            store.complete_node(item, "merged")
            store._records[item]["closed_at"] = closed
        session = launch(make_test_container(store=store), now=lambda: now)
        session.press("]")
        session.press("]")
        self.addCleanup(session.close)
        return session

    def test_opens_with_only_the_current_month_and_week_expanded(self):
        session = self._launch()

        session.press("d")

        shown = [label for label, _ in _picker_rows(session)]
        self.assertEqual(shown[:3], ["All", "\u25be January 2026", "\u25be This week"])
        self.assertIn("\u25b8 December 2025", shown)
        self.assertIn("\u25b8 November 2025", shown)
        hidden = _hidden_picker_labels(session)
        self.assertIn("2025-11-10 Mon", hidden)
        self.assertEqual(len(hidden), len(session.app.screen.query(PickerOption)) - len(shown))
        self.assertGreater(len(hidden), 0)

    def test_right_opens_a_collapsed_group_and_left_closes_or_moves_to_the_parent(self):
        session = self._launch()
        session.press("d")
        for _ in range(5):
            session.press("down")

        session.press("right")
        month_opened = [label for label, _ in _picker_rows(session)]
        session.press("down")
        session.press("right")
        week_opened = [label for label, _ in _picker_rows(session)]
        session.press("left")
        week_closed = [label for label, _ in _picker_rows(session)]
        session.press("right")
        session.press("down")
        session.press("left")
        on_week = session.app.screen._day_nodes[session.app.screen._index].label
        session.press("left")
        session.press("left")
        session.press("left")
        collapsed_month = [label for label, _ in _picker_rows(session)]
        session.press("left")
        on_month = session.app.screen._day_nodes[session.app.screen._index].label

        self.assertIn("\u25b8 Week of 29 Dec", month_opened)
        self.assertNotIn("2025-12-30 Tue", month_opened)
        self.assertIn("2025-12-30 Tue", week_opened)
        self.assertNotIn("2025-12-30 Tue", week_closed)
        self.assertEqual(on_week, "Week of 29 Dec")
        self.assertIn("\u25b8 December 2025", collapsed_month)
        self.assertEqual(on_month, "December 2025")

    def test_left_on_a_collapsed_month_and_on_the_all_row_does_nothing(self):
        session = self._launch()
        session.press("d")

        session.press("left")
        on_all = session.app.screen._index
        for _ in range(5):
            session.press("down")
        before = session.app.screen._index
        session.press("left")

        self.assertEqual(on_all, 0)
        self.assertEqual(before, 5)
        self.assertEqual(session.app.screen._index, 5)

    def test_enter_on_a_week_applies_the_whole_week_and_does_not_toggle(self):
        session = self._launch()
        session.press("d")
        session.press("down")
        session.press("down")

        session.press("enter")

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)
        self.assertEqual(
            session.app._done_day_filter,
            DayFilter(
                "week", datetime.date(2026, 1, 1), datetime.date(2026, 1, 4)),
        )
        session.press("d")
        self.assertEqual(session.app.screen._index, 2)
        self.assertIn(2, session.app.screen._open)

    def test_the_footer_text_is_exact(self):
        session = self._launch()

        session.press("d")

        foot = session.app.screen.query_one("#picker-foot", Static)
        self.assertEqual(_rendered_text(foot).strip(), "\u2191\u2193 move \u00b7 \u2192\u2190 open/close \u00b7 enter apply \u00b7 esc cancel")

    def test_the_cursor_starts_on_the_current_selection(self):
        session = self._launch()
        session.app._done_day_filter = DayFilter.day(datetime.date(2026, 1, 1))
        session.run(session.app._refresh)
        session.pause()

        session.press("d")
        session.press("enter")

        self.assertEqual(session.app._done_day_filter, DayFilter.day(datetime.date(2026, 1, 1)))

    def test_the_cursor_opens_the_ancestors_of_a_selection_in_a_collapsed_group(self):
        session = self._launch()
        session.app._done_day_filter = DayFilter.day(datetime.date(2025, 11, 10))
        session.run(session.app._refresh)
        session.pause()

        session.press("d")

        shown = [label for label, _ in _picker_rows(session)]
        self.assertIn("2025-11-10 Mon", shown)

    def test_escape_cancels_without_changing_the_filter(self):
        session = self._launch()

        session.press("d")
        session.press("down")
        session.press("escape")

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)
        self.assertIsNone(session.app._done_day_filter)


def _launch_report(store, **kwargs):
    session = launch(make_test_container(store=store, **kwargs))
    session.press("]")
    session.press("]")
    session.press("]")
    return session


def _report_source(session):
    return session.app.query_one("#report-markdown", Markdown).source


def _spy_report_calls(store):
    calls = {"n": 0}
    original = store.day_summary

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    store.day_summary = counted
    return calls


class _CountingReportUseCase:
    def __init__(self):
        self.calls = 0

    def patcher(self):
        real_execute = ReportUseCase.execute
        counts = self

        def counted(self_uc, input):
            counts.calls += 1
            return real_execute(self_uc, input)

        return patch.object(ReportUseCase, "execute", counted)


class TestReportTabSwitch(unittest.TestCase):
    def _launch(self, store=None):
        session = launch(make_test_container(store=store or FakeStore()))
        self.addCleanup(session.close)
        return session

    def test_three_presses_shows_report_in_place_of_everything_else(self):
        session = self._launch()

        session.press("]")
        session.press("]")
        session.press("]")

        self.assertTrue(session.app.query_one(ReportView).display)
        self.assertFalse(session.app.query_one(DoneView).display)
        self.assertFalse(session.app.query_one(BacklogView).display)
        self.assertFalse(session.app.query_one(PriorityTable).display)
        self.assertIn("tab-active", session.app.query_one("#tab-report").classes)

    def test_shows_the_report_shortcuts(self):
        session = self._launch()

        session.press("]")
        session.press("]")
        session.press("]")

        self.assertEqual(session.app.query_one(ShortcutBar).shortcuts, REPORT_SHORTCUTS)


class TestReportFigures(unittest.TestCase):
    def test_shows_the_top_line_for_today_by_default(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        step = store.create_step(stage="build", role="agent", item=item)
        store.claim_ready("agent")
        seed_usage(store, step, 100, 10, 0, 0, 2.50, "list", None)
        store.complete_node(step, "done")
        store.complete_node(item, "merged", disposition="completed")

        session = _launch_report(store)
        self.addCleanup(session.close)

        source = _report_source(session)
        self.assertTrue(source.startswith("# "))
        self.assertIn(
            "1 item closed · $2.50 spent · 0.0% cache hit · 0 automation items (not recorded)"
            " · backlog 0 → 0 (+0)",
            source,
        )

    def test_zero_activity_day_still_renders_the_title_and_top_line(self):
        session = _launch_report(FakeStore())
        self.addCleanup(session.close)

        lines = _report_source(session).strip().split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(
            lines[2],
            "0 items closed · not recorded spent · n/a cache hit · 0 automation items (not recorded)"
            " · backlog 0 → 0 (+0)",
        )


class TestReportGatedOffThePoll(unittest.TestCase):
    def test_polling_while_on_priority_never_computes_report(self):
        store = FakeStore()
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "priority")

        calls = _spy_report_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)

    def test_polling_while_on_done_never_computes_report(self):
        store = FakeStore()
        session = _launch_done(store)
        self.addCleanup(session.close)
        self.assertEqual(session.app._view, "done")

        calls = _spy_report_calls(store)
        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(calls["n"], 0)

    def test_switching_to_report_triggers_exactly_one_execute_call(self):
        store = FakeStore()
        session = launch(make_test_container(store=store))
        self.addCleanup(session.close)
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.press("]")
            session.press("]")
            session.press("]")

        self.assertEqual(counter.calls, 1)

    def test_poll_ticks_while_on_report_today_recompute_once_each(self):
        store = FakeStore()
        session = _launch_report(store)
        self.addCleanup(session.close)
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.poll_tick()
            session.poll_tick()
            session.poll_tick()

        self.assertEqual(counter.calls, 3)

    def test_a_poll_while_the_previous_run_is_unfinished_does_not_start_another(self):
        store = FakeStore()
        session = _launch_report(store)
        self.addCleanup(session.close)
        session.app._report_inflight_filter = DayFilter.day(session.app._now().date())
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.poll_tick()

        self.assertEqual(counter.calls, 0)

    def test_a_poll_on_a_past_day_does_not_recompute(self):
        store = FakeStore()
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 2, 9, 0, 0),
        )
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        session.press("]")
        session.app._report_day_filter = DayFilter.day(datetime.date(2026, 1, 1))
        session.run(session.app._refresh_report_view)
        session.pause()
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.poll_tick()

        self.assertEqual(counter.calls, 0)

    def _launch_report_at(self, now):
        session = launch(make_test_container(store=FakeStore()), now=lambda: now)
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        session.press("]")
        return session

    def test_a_poll_while_a_week_holding_today_is_selected_recomputes(self):
        session = self._launch_report_at(datetime.datetime(2026, 1, 2, 9, 0, 0))
        session.app._report_day_filter = DayFilter.week_of(datetime.date(2026, 1, 2))
        session.run(session.app._refresh_report_view)
        session.pause()
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.poll_tick()
            session.poll_tick()

        self.assertEqual(counter.calls, 2)

    def test_a_poll_on_a_past_month_does_not_recompute(self):
        session = self._launch_report_at(datetime.datetime(2026, 2, 2, 9, 0, 0))
        session.app._report_day_filter = DayFilter.month_of(datetime.date(2026, 1, 2))
        session.run(session.app._refresh_report_view)
        session.pause()
        counter = _CountingReportUseCase()

        with counter.patcher():
            session.poll_tick()

        self.assertEqual(counter.calls, 0)

    def test_revisiting_a_past_day_does_not_recompute_but_today_always_does(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 2, 9, 0, 0),
        )
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        session.press("]")
        app = session.app
        day_a = DayFilter.day(datetime.date(2026, 1, 1))
        today = datetime.date(2026, 1, 2)

        app._report_day_filter = day_a
        session.run(app._refresh_report_view)
        session.pause()

        counter = _CountingReportUseCase()
        with counter.patcher():
            app._report_day_filter = day_a
            session.run(app._refresh_report_view)
            session.pause()
        self.assertEqual(counter.calls, 0, "revisiting an already-computed past day should not recompute")

        counter = _CountingReportUseCase()
        with counter.patcher():
            app._report_day_filter = DayFilter.day(today)
            session.run(app._refresh_report_view)
            session.pause()
            app._report_day_filter = DayFilter.day(today)
            session.run(app._refresh_report_view)
            session.pause()
        self.assertEqual(counter.calls, 2, "today should always be recomputed on every trigger")


def _store_summary(store, text):
    today = datetime.date.today()
    with store.transaction():
        store.mark_day_summary_dirty(today)
        seed_day_summary_claim(store, today, step_id="fake-summary-step", spawn_count=1)
    store.finish_day_summary(today, summary=text, summarized_count=1, clear_dirty=True)


class TestReportOffTheUiThread(unittest.TestCase):
    def test_leaving_the_app_closes_the_report_store_once(self):
        container = make_test_container(store=FakeStore())
        closed = []
        container.close_report_store = lambda: closed.append(1)
        session = launch(container)

        session.close()

        self.assertEqual(closed, [1])

    def _blocked_report(self, store):
        release = threading.Event()
        started = threading.Event()
        finished = threading.Event()

        def compute(request):
            started.set()
            release.wait(HANG_GUARD_SECONDS)
            finished.set()
            return ReportUseCase(store).execute(request)

        self.addCleanup(release.set)
        return compute, started, release, finished

    def test_switching_to_report_returns_before_the_use_case_finishes_and_shows_loading(self):
        store = FakeStore()
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged", disposition="completed")
        _store_summary(store, "Closed one item.")
        compute, started, release, finished = self._blocked_report(store)
        session = launch(make_test_container(store=store), report_compute=compute)
        self.addCleanup(session.close)

        for _ in range(3):
            session._run(session.pilot.press("]"))

        self.assertTrue(session._run(asyncio.to_thread(started.wait, HANG_GUARD_SECONDS)))
        session._run(session.pilot.pause())
        self.assertFalse(finished.is_set())
        self.assertEqual(session.app._view, "report")
        loading = session.app.query_one("#report-loading", Static)
        self.assertTrue(loading.display)
        self.assertEqual(_rendered_text(loading).strip(), "Loading report...")
        self.assertFalse(session.app.query_one("#report-body").display)

        release.set()
        session.pause()

        self.assertFalse(session.app.query_one("#report-loading", Static).display)
        self.assertIn("1 item closed", _report_source(session))
        self.assertTrue(session.app.query_one("#report-body").display)
        self.assertTrue(_report_source(session).endswith("## Not matched to a project\n\nClosed one item.\n"))

    def test_a_result_for_a_day_no_longer_selected_is_discarded(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged", disposition="completed")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 2, 9, 0, 0),
        )
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        session.press("]")
        stale = ReportUseCase(store).execute(ReportInput(DayFilter.day(datetime.date(2026, 1, 1))))
        self.assertIn("0 items closed", _report_source(session))

        session.run(lambda: session.app._apply_report_result(DayFilter.day(datetime.date(2026, 1, 1)), stale))
        session.pause()

        self.assertIn("0 items closed", _report_source(session))
        left = session.app.query_one("#report-day-filter-left", Static)
        self.assertEqual(_rendered_text(left).strip(), "2026-01-02")

    def test_a_result_that_lands_after_leaving_the_tab_is_not_applied(self):
        store = FakeStore()
        compute, started, release, finished = self._blocked_report(store)
        session = launch(make_test_container(store=store), report_compute=compute)
        self.addCleanup(session.close)
        for _ in range(3):
            session._run(session.pilot.press("]"))
        self.assertTrue(session._run(asyncio.to_thread(started.wait, HANG_GUARD_SECONDS)))
        session._run(session.pilot.press("]"))
        session._run(session.pilot.pause())
        self.assertFalse(finished.is_set())

        release.set()
        session.pause()

        self.assertFalse(session.app.query_one(ReportView).display)
        self.assertFalse(session.app.query_one("#report-body").display)

    def test_a_poll_while_on_today_refreshes_the_stats(self):
        store = FakeStore()
        session = _launch_report(store)
        self.addCleanup(session.close)
        self.assertIn("0 items closed", _report_source(session))
        item = store.create_item("done item", "a description")
        store.complete_node(item, "merged", disposition="completed")

        session.poll_tick()

        self.assertIn("1 item closed", _report_source(session))

    def test_a_failed_computation_clears_the_loading_line_and_is_retried_by_the_next_poll(self):
        store = FakeStore()
        outcomes = iter([RuntimeError("boom"), None])

        def compute(request):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome
            return ReportUseCase(store).execute(request)

        session = launch(make_test_container(store=store), report_compute=compute)
        self.addCleanup(session.close)
        for _ in range(3):
            session.press("]")
        loading = session.app.query_one("#report-loading", Static)
        self.assertIn("unavailable", _rendered_text(loading))
        self.assertIsNone(session.app._report_inflight_filter)

        session.poll_tick()

        self.assertFalse(loading.display)
        self.assertIn("0 items closed", _report_source(session))


class TestReportDocumentScrolls(unittest.TestCase):
    def test_a_tall_document_is_scrollable_to_its_last_line(self):
        store = FakeStore()
        lines = ["summary line %02d" % n for n in range(40)]
        _store_summary(store, "\n\n".join(lines))
        session = launch(make_test_container(store=store), size=(100, 40))
        self.addCleanup(session.close)
        for _ in range(3):
            session.press("]")
        body = session.app.query_one("#report-body")

        session.run(lambda: body.scroll_end(animate=False))
        session.pause()
        strips = session.run(lambda: session.app.screen._compositor.render_strips())
        frame = "\n".join("".join(segment.text for segment in strip) for strip in strips)

        self.assertIn("summary line 39", frame)

    def test_an_unchanged_poll_does_not_reset_the_scroll_position(self):
        store = FakeStore()
        lines = ["summary line %02d" % n for n in range(40)]
        _store_summary(store, "\n\n".join(lines))
        session = launch(make_test_container(store=store), size=(100, 40))
        self.addCleanup(session.close)
        for _ in range(3):
            session.press("]")
        body = session.app.query_one("#report-body")
        session.run(lambda: body.scroll_end(animate=False))
        session.pause()
        offset = body.scroll_y
        self.assertGreater(offset, 0)

        session.poll_tick()
        session.pause()

        self.assertEqual(body.scroll_y, offset)


class TestReportMarkdownMountsBeforePauseReturns(unittest.TestCase):
    def test_a_slow_markdown_parse_is_awaited_by_the_worker(self):
        import markdown_it

        release = threading.Event()
        real_parse = markdown_it.MarkdownIt.parse

        def gated(parser, *args, **kwargs):
            release.wait(timeout=3)
            return real_parse(parser, *args, **kwargs)

        store = FakeStore()
        _store_summary(store, "\n\n".join("summary line %02d" % n for n in range(5)))
        timer = threading.Timer(0.5, release.set)
        self.addCleanup(timer.cancel)
        self.addCleanup(release.set)
        with patch.object(markdown_it.MarkdownIt, "parse", gated):
            timer.start()
            session = launch(make_test_container(store=store), size=(100, 40))
            self.addCleanup(session.close)
            for _ in range(3):
                session.press("]")
            markdown = session.app.query_one("#report-markdown", Markdown)

            self.assertGreater(len(markdown.children), 0)


class TestReportDayPicker(unittest.TestCase):
    def _launch_two_days(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged", disposition="completed")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        newer = store.create_item("newer item", "a description")
        store.complete_node(newer, "merged", disposition="completed")
        store._records[newer]["closed_at"] = "2026-01-02T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 3, 9, 0, 0),
        )
        session.press("]")
        session.press("]")
        session.press("]")
        self.addCleanup(session.close)
        return session, older, newer

    def test_a_cached_day_has_its_markdown_mounted_once_pause_returns(self):
        session, _older, _newer = self._launch_two_days()
        session.press("d")
        session.press("down")
        session.press("enter")
        session.pause()

        markdown = session.app.query_one("#report-markdown", Markdown)

        self.assertGreater(len(markdown.children), 0)

    def test_d_opens_the_day_picker_including_today_at_zero_count(self):
        session, _older, _newer = self._launch_two_days()

        session.press("d")

        self.assertIsInstance(session.app.screen, DayFilterPicker)
        head = session.app.screen.query_one("#picker-head")
        self.assertEqual(_rendered_text(head).strip(), "Filter by day")
        self.assertEqual(_picker_rows(session), [
            ("All time", "2"), ("\u25be January 2026", "2"), ("\u25be This week", "2"),
            ("2026-01-03 Sat  today", "0"), ("2026-01-02 Fri", "1"), ("2026-01-01 Thu", "1"),
        ])

    def test_d_on_the_report_tab_reads_no_store_on_the_ui_thread(self):
        from lightcycle.application.work import done as done_module

        ui_thread = threading.get_ident()
        original = done_module.DoneUseCase.__init__

        def guarded(self_, *args, **kwargs):
            if threading.get_ident() == ui_thread:
                raise AssertionError("DoneUseCase built on the UI thread")
            original(self_, *args, **kwargs)

        store = FakeStore()
        for day in ("2026-01-01", "2026-01-02"):
            item = store.create_item("item %s" % day, "a description")
            store.complete_node(item, "merged", disposition="completed")
            store._records[item]["closed_at"] = day + "T10:00:00+00:00"
        reads = _record_store_reads(store)
        with patch.object(done_module.DoneUseCase, "__init__", guarded):
            session = launch(
                make_test_container(store=store),
                now=lambda: datetime.datetime(2026, 1, 3, 9, 0, 0),
            )
            self.addCleanup(session.close)
            for _ in range(3):
                session.press("]")
            reads.clear()

            session.press("d")

            self.assertEqual(reads, [])
            self.assertIsInstance(session.app.screen, DayFilterPicker)
            self.assertEqual(_picker_rows(session), [
                ("All time", "2"), ("\u25be January 2026", "2"), ("\u25be This week", "2"),
                ("2026-01-03 Sat  today", "0"), ("2026-01-02 Fri", "1"), ("2026-01-01 Thu", "1"),
            ])

    def test_the_report_day_picker_does_not_open_before_the_first_load(self):
        store = FakeStore()
        release = threading.Event()
        self.addCleanup(release.set)

        def compute(request):
            release.wait(HANG_GUARD_SECONDS)
            return ReportUseCase(store).execute(request)

        session = launch(make_test_container(store=store), report_compute=compute)
        self.addCleanup(session.close)
        for _ in range(3):
            session.press_nowait("]")
        session.press_nowait("d")
        session._run(session.pilot.pause())

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)
        release.set()
        session.pause()

    def test_the_report_day_picker_does_not_open_after_a_failed_load(self):
        store = FakeStore()
        outcomes = iter([RuntimeError("boom"), None])

        def compute(request):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome
            return ReportUseCase(store).execute(request)

        session = launch(make_test_container(store=store), report_compute=compute)
        self.addCleanup(session.close)
        for _ in range(3):
            session.press("]")

        session.press("d")
        self.assertNotIsInstance(session.app.screen, DayFilterPicker)

        session.poll_tick()
        session.press("d")
        self.assertIsInstance(session.app.screen, DayFilterPicker)

    def test_a_close_between_loads_updates_the_report_day_picker_counts(self):
        session, _older, _newer = self._launch_two_days()
        store = session.app._container.store
        extra = store.create_item("extra item", "a description")
        store.complete_node(extra, "merged", disposition="completed")
        store._records[extra]["closed_at"] = "2026-01-03T10:00:00+00:00"

        session.poll_tick()
        session.press("d")

        self.assertIn(("2026-01-03 Sat  today", "1"), _picker_rows(session))

    def test_an_unchanged_signature_keeps_the_held_day_counts(self):
        from lightcycle.application.work import done as done_module

        calls = []
        original = done_module.DoneUseCase.day_counts

        def counting(self_, *args, **kwargs):
            calls.append(1)
            return original(self_, *args, **kwargs)

        with patch.object(done_module.DoneUseCase, "day_counts", counting):
            session, _older, _newer = self._launch_two_days()
            session.pause()
            loaded = len(calls)
            session.poll_tick()
            session.pause()
            self.assertEqual(len(calls), loaded)

            store = session.app._container.store
            extra = store.create_item("extra item", "a description")
            store.complete_node(extra, "merged", disposition="completed")
            session.poll_tick()
            session.pause()
            self.assertEqual(len(calls), loaded + 1)

    def test_selecting_a_day_updates_the_figures_and_day_filter_bar(self):
        session, older, newer = self._launch_two_days()

        session.press("d")
        session.press("down")
        session.press("down")
        session.press("enter")

        self.assertNotIsInstance(session.app.screen, DayFilterPicker)
        self.assertEqual(session.app._report_day_filter, DayFilter.day(datetime.date(2026, 1, 1)))
        left = session.app.query_one("#report-day-filter-left", Static)
        self.assertEqual(_rendered_text(left).strip(), "2026-01-01")
        self.assertIn("1 item closed", _report_source(session))

    def test_applying_a_month_updates_the_document_and_the_day_field(self):
        session, _older, _newer = self._launch_two_days()

        session.press("d")
        session.press("up")
        session.press("up")
        session.press("enter")
        session.pause()

        left = session.app.query_one("#report-day-filter-left", Static)
        self.assertEqual(_rendered_text(left).strip(), "January 2026")
        self.assertIn("2 items closed", _report_source(session))
        self.assertIn("# January 2026", _report_source(session))

    def test_applying_all_time_reports_every_closed_item(self):
        session, _older, _newer = self._launch_two_days()

        session.press("d")
        for _ in range(3):
            session.press("up")
        session.press("enter")
        session.pause()

        left = session.app.query_one("#report-day-filter-left", Static)
        self.assertEqual(_rendered_text(left).strip(), "All time")
        self.assertIn("2 items closed", _report_source(session))

    def test_applying_the_week_names_it_with_its_range_up_to_today(self):
        session, _older, _newer = self._launch_two_days()

        session.press("d")
        session.press("up")
        session.press("enter")
        session.pause()

        left = session.app.query_one("#report-day-filter-left", Static)
        self.assertEqual(_rendered_text(left).strip(), "This week (2026-01-01 to 2026-01-03)")


class TestReportOpensDoneForDay(unittest.TestCase):
    def test_enter_on_report_opens_done_filtered_to_the_shown_day(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        newer = store.create_item("newer item", "a description")
        store.complete_node(newer, "merged")
        store._records[newer]["closed_at"] = "2026-01-02T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 2, 9, 0, 0),
        )
        self.addCleanup(session.close)
        session.press("]")
        session.press("]")
        session.press("]")
        session.press("d")
        session.press("down")
        session.press("enter")
        self.assertEqual(session.app._report_day_filter, DayFilter.day(datetime.date(2026, 1, 1)))

        session.press("enter")

        self.assertEqual(session.app._view, "done")
        self.assertEqual(session.app._done_day_filter, DayFilter.day(datetime.date(2026, 1, 1)))
        table = session.app.query_one(DoneTable)
        self.assertIn(row_key(session, older), table.rows)
        self.assertNotIn(row_key(session, newer), table.rows)

    def _launch_on_report(self):
        store = FakeStore()
        older = store.create_item("older item", "a description")
        store.complete_node(older, "merged")
        store._records[older]["closed_at"] = "2026-01-01T10:00:00+00:00"
        newer = store.create_item("newer item", "a description")
        store.complete_node(newer, "merged")
        store._records[newer]["closed_at"] = "2026-01-02T10:00:00+00:00"
        session = launch(
            make_test_container(store=store),
            now=lambda: datetime.datetime(2026, 1, 3, 9, 0, 0),
        )
        self.addCleanup(session.close)
        for _ in range(3):
            session.press("]")
        return session, older, newer

    def test_enter_carries_the_selected_week_to_done(self):
        session, older, newer = self._launch_on_report()
        session.press("d")
        session.press("up")
        session.press("enter")

        session.press("enter")

        self.assertEqual(session.app._view, "done")
        self.assertEqual(
            session.app._done_day_filter,
            DayFilter("week", datetime.date(2026, 1, 1), datetime.date(2026, 1, 4)),
        )
        table = session.app.query_one(DoneTable)
        self.assertIn(row_key(session, older), table.rows)
        self.assertIn(row_key(session, newer), table.rows)

    def test_enter_on_all_time_clears_the_done_day_filter(self):
        session, _older, _newer = self._launch_on_report()
        session.press("d")
        for _ in range(3):
            session.press("up")
        session.press("enter")

        session.press("right")

        self.assertEqual(session.app._view, "done")
        self.assertIsNone(session.app._done_day_filter)

    def test_enter_is_a_no_op_outside_report(self):
        session = launch(make_test_container(store=FakeStore()))
        self.addCleanup(session.close)

        session.press("enter")

        self.assertEqual(session.app._view, "priority")


class TestPoolControl(unittest.TestCase):
    def _launch(self, running=False, autostart=False, workers=None, spawner=None, now=None):
        spawner = spawner or FakeSpawner()
        container = make_test_container(
            lock=FakeLock(running=running),
            workers=workers or FakeWorkers(),
            spawner=spawner,
            autostart_pool=autostart,
        )
        session = launch(container, now=now)
        self.addCleanup(session.close)
        return session, spawner, container

    def test_p_starts_the_pool_when_it_is_not_running(self):
        session, spawner, _ = self._launch(running=False)

        session.press("p")

        self.assertEqual(spawner.pool_spawns, 1)
        self.assertFalse(
            any(isinstance(s, PoolPromptScreen) for s in session.app.screen_stack)
        )

    def test_p_does_not_start_a_second_pool_when_one_is_running(self):
        session, spawner, _ = self._launch(running=True)

        session.press("p")

        self.assertEqual(spawner.pool_spawns, 0)

    def test_a_second_p_press_while_starting_does_not_spawn_again(self):
        session, spawner, _ = self._launch(running=False)

        session.press("p")
        session.press("p")

        self.assertEqual(spawner.pool_spawns, 1)

    def test_a_second_p_press_while_stopping_does_not_reprompt(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("p")
        session.press("enter")
        session.press("p")

        self.assertEqual(len(container.workers.killed), 1)
        self.assertLessEqual(
            len([s for s in session.app.screen_stack if isinstance(s, PoolPromptScreen)]), 1
        )

    def test_p_can_retry_starting_after_the_transition_times_out(self):
        clock = {"now": datetime.datetime(2026, 1, 1, 12, 0, 0)}
        session, spawner, _ = self._launch(running=False, now=lambda: clock["now"])

        session.press("p")
        clock["now"] += datetime.timedelta(seconds=POOL_START_TIMEOUT_SECONDS)
        session.run(session.app._tick_pool_transition)
        session.pause()
        session.press("p")

        self.assertEqual(spawner.pool_spawns, 2)

    def test_p_on_a_running_pool_asks_before_stopping(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("p")

        prompt = session.app.screen_stack[-1]
        self.assertIsInstance(prompt, PoolPromptScreen)
        self.assertIn("1 worker running", _rendered_text(prompt.query_one("#pool-prompt-body", Static)))
        self.assertEqual(container.workers.killed, [])

    def test_cancelling_the_stop_prompt_leaves_the_pool_alone(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("p")
        session.press("escape")

        self.assertEqual(container.workers.killed, [])

    def test_confirming_the_stop_prompt_signals_the_lock_holder(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("p")
        session.press("enter")

        self.assertEqual(container.workers.killed, [container.lock.holder_pid()])

    def test_quitting_with_no_pool_running_does_not_prompt(self):
        session, _, _ = self._launch(running=False)

        session.press("q")

        self.assertFalse(
            any(isinstance(s, PoolPromptScreen) for s in session.app.screen_stack)
        )

    def test_quitting_with_a_running_pool_offers_to_stop_it(self):
        workers = FakeWorkers(
            workers=[
                {"spawnid": "a", "pid": 1, "started": 0},
                {"spawnid": "b", "pid": 2, "started": 0},
            ],
            alive_pids=(1, 2),
        )
        session, _, _ = self._launch(running=True, workers=workers)

        session.press("q")

        prompt = session.app.screen_stack[-1]
        self.assertIsInstance(prompt, PoolPromptScreen)
        self.assertIn("2 workers running", _rendered_text(prompt.query_one("#pool-prompt-body", Static)))

    def test_quitting_and_leaving_the_pool_running_signals_nothing(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("q")
        session.press("enter")

        self.assertEqual(container.workers.killed, [])

    def test_quitting_and_stopping_signals_the_lock_holder(self):
        workers = FakeWorkers(
            workers=[{"spawnid": "a", "pid": 1, "started": 0}], alive_pids=(1,))
        session, _, container = self._launch(running=True, workers=workers)

        session.press("q")
        session.press("down")
        session.press("enter")

        self.assertEqual(container.workers.killed, [container.lock.holder_pid()])

    def test_autostart_off_does_not_start_the_pool_on_launch(self):
        _, spawner, _ = self._launch(running=False, autostart=False)

        self.assertEqual(spawner.pool_spawns, 0)

    def test_autostart_on_starts_the_pool_on_launch(self):
        _, spawner, _ = self._launch(running=False, autostart=True)

        self.assertEqual(spawner.pool_spawns, 1)

    def test_autostart_on_does_not_start_a_second_pool(self):
        _, spawner, _ = self._launch(running=True, autostart=True)

        self.assertEqual(spawner.pool_spawns, 0)


class TestTuiMetricLine(unittest.TestCase):
    def test_wall_ms_and_rss_kb_fields_are_present(self):
        line = _tui_metric_line(0.123, 4242, 1700000000.0)

        self.assertIn("wall_ms=123", line)
        self.assertIn("rss_kb=4242", line)

    def test_none_rss_renders_as_a_question_mark_not_the_word_none(self):
        line = _tui_metric_line(0.05, None, 1700000000.0)

        self.assertIn("rss_kb=?", line)
        self.assertNotIn("rss_kb=None", line)


class TestTuiMetricsRecording(unittest.TestCase):
    def _run_log_lines(self, container):
        content = container.worker_log._files.get(os.path.join("logs", "run.log"), b"")
        return content.decode("utf-8").splitlines()

    def test_enabled_records_one_metric_line_per_refresh(self):
        container = make_test_container(machine=FakeMachine(rss=4242), tui_metrics=True)
        session = launch(container)
        self.addCleanup(session.close)
        before = len(self._run_log_lines(container))

        session.run(session.app._refresh)
        session.pause()

        after = self._run_log_lines(container)
        self.assertEqual(len(after), before + 1)
        self.assertIn("wall_ms=", after[-1])
        self.assertIn("rss_kb=4242", after[-1])

    def test_disabled_records_no_metric_line(self):
        container = make_test_container(machine=FakeMachine(rss=4242), tui_metrics=False)
        session = launch(container)
        self.addCleanup(session.close)
        before = self._run_log_lines(container)

        session.run(session.app._refresh)
        session.pause()

        self.assertEqual(self._run_log_lines(container), before)


def _automation_item(store, id, label, step, closed_at="2026-01-01T10:00:00+00:00"):
    item = store.create_item("title %s" % id, "d", id=id)
    child = store.create_step(stage=step, role="agent", item=item)
    store.complete_node(child, "done")
    store.complete_node(item, "merged", disposition="completed")
    store._records[item]["closed_at"] = closed_at
    store.label_add(item, label)
    return item


class TestDoneTabAutomationFilter(unittest.TestCase):
    def _store(self):
        store = FakeStore()
        _automation_item(store, "AUD-1", RETRO_ORIGIN_LABEL, "audit")
        _automation_item(store, "SUM-1", SUMMARY_ORIGIN_LABEL, "daily-summary")
        return store

    def _ids(self, session):
        return {r.key.value for r in session.app.query_one(DoneTable).ordered_rows}

    def test_tab_strip_reads_report_last(self):
        session = launch(make_test_container(store=FakeStore()))
        self.addCleanup(session.close)
        strip = session.app.query_one(TabStrip)
        text = "".join(str(w.render()) for w in strip.query(Static))
        self.assertTrue(text.endswith("Done · Report"))

    def test_done_opens_without_automation_and_names_the_choice(self):
        session = _launch_done(self._store())
        self.addCleanup(session.close)

        self.assertEqual(self._ids(session), set())
        bar = "\n".join(block_rows(session.app, "done"))
        self.assertIn("All (no automation)", bar)

    def test_f_lists_the_categories_then_projects_with_counts(self):
        session = _launch_done(self._store())
        self.addCleanup(session.close)

        session.press("f")
        screen = session.app.screen
        labels = [
            _rendered_text(o.query_one("#picker-option-label", Static)).strip()
            for o in screen.query(".picker-option")
        ]

        labels = [l.lstrip("❯ ") for l in labels]
        self.assertEqual(labels[:3], ["All", "All (no automation)", "Automations"])
        counts = [
            _rendered_text(o.query_one(".picker-option-count", Static)).strip()
            for o in screen.query(".picker-option")
        ]
        self.assertEqual(counts[:3], ["2", "0", "2"])

    def test_choosing_automations_lists_only_automation_items(self):
        session = _launch_done(self._store())
        self.addCleanup(session.close)

        session.press("f")
        session.press("down")
        session.press("down")
        session.press("enter")
        session.pause()

        self.assertEqual(self._ids(session), {"AUD-1", "SUM-1"})
        bar = "\n".join(block_rows(session.app, "done"))
        self.assertIn("Automations", bar)

    def test_the_day_picker_counts_the_chosen_category(self):
        session = _launch_done(self._store())
        self.addCleanup(session.close)
        session.app._done_category = "automation"
        session.run(session.app._refresh)
        session.pause()

        session.press("d")
        counts = [count for _label, count in _picker_rows(session)]

        self.assertEqual(counts[:2], ["2", "2"])


class TestDoctorReportView(unittest.TestCase):
    def _launch(self, doctor_check):
        session = launch(make_test_container(), doctor_check=doctor_check)
        self.addCleanup(session.close)
        return session

    def _body_text(self, session):
        from lightcycle.adapters.tui.doctor_report import ArtifactTextBody

        body = session.app.screen.query_one(ArtifactTextBody)
        return "\n".join(strip.text for strip in body.lines)

    def _shortcut_keys(self, session):
        from lightcycle.adapters.tui.footer import ShortcutBar

        return [key for key, _ in session.app.screen_stack[0].query_one(ShortcutBar).shortcuts]

    def test_D_opens_the_report_with_every_message_and_fix(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        session = self._launch(lambda: _behind_report(2))
        session.press("D")
        self.assertIsInstance(session.app.screen, DoctorReportScreen)
        text = self._body_text(session)
        self.assertIn("workflows:", text)
        self.assertIn("origin0: behind main", text)
        self.assertIn("fix: lc workflow upgrade origin1", text)

    def test_the_report_includes_github_findings(self):
        session = self._launch(lambda: _doctor_report("github", "config"))
        session.press("D")
        text = self._body_text(session)
        self.assertIn("github:", text)
        self.assertIn("config is off", text)

    def test_the_header_carries_the_summary(self):
        session = self._launch(lambda: _behind_report(2))
        session.press("D")
        header = session.app.screen.query_one("#doctor-report-header")
        self.assertIn("doctor · 2 workflow problems", str(header.render()))

    def test_the_header_shows_when_the_report_was_checked(self):
        import datetime
        import time

        checked = datetime.datetime(2026, 1, 1, 9, 5, 0)
        session = launch(
            make_test_container(), now=lambda: checked, doctor_check=lambda: _behind_report(2))
        self.addCleanup(session.close)
        session.press("D")
        expected = time.strftime("%H:%M", time.localtime(checked.timestamp()))
        strips = session.run(lambda: session.app.screen._compositor.render_strips())
        rendered = "\n".join(strip.text for strip in strips)
        self.assertIn("checked " + expected, rendered)

    def test_github_only_findings_neither_open_the_report_nor_hint_it(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        session = self._launch(lambda: _doctor_report("github"))
        session.press("D")
        self.assertNotIsInstance(session.app.screen, DoctorReportScreen)
        self.assertNotIn("D", self._shortcut_keys(session))

    def test_escape_returns_to_the_main_screen(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        session = self._launch(lambda: _behind_report(1))
        session.press("D")
        session.press("escape")
        self.assertNotIsInstance(session.app.screen, DoctorReportScreen)

    def test_D_does_nothing_when_healthy(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        session = self._launch(lambda: _doctor_report())
        session.press("D")
        self.assertNotIsInstance(session.app.screen, DoctorReportScreen)

    def test_D_does_nothing_when_the_check_failed(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        def _boom():
            raise RuntimeError("store locked")

        session = self._launch(_boom)
        session.press("D")
        self.assertNotIsInstance(session.app.screen, DoctorReportScreen)

    def test_lower_d_still_opens_the_day_picker_path_not_the_report(self):
        from lightcycle.adapters.tui.doctor_report import DoctorReportScreen

        session = self._launch(lambda: _behind_report(1))
        session.press("d")
        self.assertNotIsInstance(session.app.screen, DoctorReportScreen)

    def test_shortcut_line_gains_doctor_only_with_findings(self):
        healthy = self._launch(lambda: _doctor_report())
        self.assertEqual(len(self._shortcut_keys(healthy)), 5)
        self.assertNotIn("D", self._shortcut_keys(healthy))
        broken = self._launch(lambda: _behind_report(1))
        keys = self._shortcut_keys(broken)
        self.assertEqual(keys[-2:], ["D", "q"])
