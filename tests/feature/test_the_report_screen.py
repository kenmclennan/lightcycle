from tests.support.store_seed import seed_day_summary_claim, seed_usage
import datetime

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from lightcycle.adapters.tui.app import DoneTable, PickerOption, ReportView
from textual.widgets import Markdown

from lightcycle.domain.work import DayFilter

from tests.support.fake_store import FakeStore
from tests.support.tui_harness import launch, make_test_container

scenarios("the-report-screen.feature")

_TODAY = datetime.date(2026, 1, 3)
_NOW = datetime.datetime(2026, 1, 3, 9, 0, 0)


@pytest.fixture
def ctx():
    state = {}
    yield state
    session = state.get("session")
    if session is not None:
        session.close()


def _rendered_text(widget):
    strip = widget.render_line(0)
    return "".join(segment.text for segment in strip)


def _report_source(session):
    return session.app.query_one("#report-markdown", Markdown).source


def _picker_option_by_label(screen, label):
    for option in screen.query(PickerOption):
        if option.label_text.strip() == label:
            return option
    raise AssertionError("no picker option labelled %r" % label)


def _launch(ctx, store):
    ctx["store"] = store
    ctx["session"] = launch(make_test_container(store=store), now=lambda: _NOW)


@given("the store has no closed items anywhere")
def _store_no_closed_items(ctx):
    _launch(ctx, FakeStore(now=lambda: _NOW.isoformat()))


@given("the store has a closed item today, costing money, with a completed disposition")
def _store_closed_item_today_with_cost(ctx):
    store = FakeStore(now=lambda: _NOW.isoformat())
    item = store.create_item("done item", "a description")
    step = store.create_step(stage="build", role="agent", item=item)
    store.claim_ready("agent")
    seed_usage(store, step, 100, 10, 0, 0, 2.50, "list", None)
    store.complete_node(step, "done")
    store.complete_node(item, "merged", disposition="completed")
    store._records[item]["closed_at"] = _NOW.isoformat()
    _launch(ctx, store)


_SUMMARY_TEXT = "A quiet day: mostly hardening the report tab's own machinery."


@given("the store has a closed item today with a stored daily summary")
def _store_closed_item_today_with_summary(ctx):
    store = FakeStore(now=lambda: _NOW.isoformat())
    item = store.create_item("done item", "a description")
    store.complete_node(item, "merged", disposition="completed")
    store._records[item]["closed_at"] = _NOW.isoformat()
    today = _NOW.date()
    with store.transaction():
        store.mark_day_summary_dirty(today)
        seed_day_summary_claim(store, today, step_id="fake-summary-step", spawn_count=1)
    store.finish_day_summary(
        today, summary=_SUMMARY_TEXT, summarized_count=1, clear_dirty=True,
    )
    _launch(ctx, store)


@given("the store has closed items on two distinct days before today")
def _store_closed_items_two_days(ctx):
    store = FakeStore(now=lambda: _NOW.isoformat())
    earlier = store.create_item("earlier item", "a description")
    store.complete_node(earlier, "merged", disposition="completed")
    store._records[earlier]["closed_at"] = "2026-01-01T10:00:00+00:00"
    later = store.create_item("later item", "a description")
    store.complete_node(later, "merged", disposition="completed")
    store._records[later]["closed_at"] = "2026-01-02T10:00:00+00:00"
    ctx["earlier_day"] = datetime.date(2026, 1, 1)
    ctx["later_day"] = datetime.date(2026, 1, 2)
    ctx["earlier_item"] = earlier
    ctx["later_item"] = later
    _launch(ctx, store)


@when("I switch to the report tab")
def _switch_to_report(ctx):
    ctx["session"].press("]")
    ctx["session"].press("]")
    ctx["session"].press("]")


@when("d is pressed")
def _press_d(ctx):
    ctx["session"].press("d")


@when("Down is pressed")
def _press_down(ctx):
    ctx["session"].press("down")


@when("Up is pressed")
def _press_up(ctx):
    ctx["session"].press("up")


@when("Enter is pressed")
def _press_enter(ctx):
    ctx["session"].press("enter")


@then("the report tab is shown")
def _report_tab_shown(ctx):
    session = ctx["session"]
    assert session.app.query_one(ReportView).display
    assert "tab-active" in session.app.query_one("#tab-report").classes


@then(parsers.parse("the report document shows {closed:d} item closed"))
def _report_document_closed(ctx, closed):
    assert "%d item closed" % closed in _report_source(ctx["session"])


@then(parsers.parse("the report document shows {closed:d} items closed"))
def _report_document_closed_plural(ctx, closed):
    assert "%d items closed" % closed in _report_source(ctx["session"])


@then(parsers.parse('the report day filter row shows "{value}"'))
def _report_day_filter_row_shows(ctx, value):
    widget = ctx["session"].app.query_one("#report-day-filter-left")
    assert _rendered_text(widget).strip() == value


@then(parsers.parse('the picker lists "{label}"'))
def _picker_lists(ctx, label):
    option = _picker_option_by_label(ctx["session"].app.screen, label)
    assert option.display


@then("the report document shows a recorded cost")
def _report_document_cost(ctx):
    assert "$2.50 spent" in _report_source(ctx["session"])


@then(parsers.parse('the picker\'s header reads "{text}"'))
def _picker_header(ctx, text):
    widget = ctx["session"].app.screen.query_one("#picker-head")
    assert _rendered_text(widget).strip() == text


@then("the picker shows today with a zero count")
def _picker_shows_today_zero(ctx):
    screen = ctx["session"].app.screen
    option = _picker_option_by_label(screen, _TODAY.isoformat() + " " + _TODAY.strftime("%a") + "  today")
    count_widget = option.query_one(".picker-option-count")
    assert _rendered_text(count_widget).strip() == "0"


@then("the picker shows each distinct day under its week and month with its own item count, most recent first")
def _picker_shows_days(ctx):
    from lightcycle.adapters.tui.design_system import CURSOR_GLYPH

    screen = ctx["session"].app.screen
    labels = []
    for option in screen.query(PickerOption):
        if not option.display:
            continue
        text = _rendered_text(option.query_one("#picker-option-label"))
        labels.append(text.replace(CURSOR_GLYPH.glyph, "").strip())
    assert labels == [
        "All time", "\u25be January 2026", "\u25be This week",
        "2026-01-03 Sat  today", "2026-01-02 Fri", "2026-01-01 Thu",
    ]


@then("the report day filter row shows the earlier day")
def _report_day_filter_row(ctx):
    widget = ctx["session"].app.query_one("#report-day-filter-left")
    assert _rendered_text(widget).strip() == ctx["earlier_day"].isoformat()


@then("the done tab is shown, filtered to the earlier day, with its row already populated")
def _done_tab_filtered_to_earlier_day(ctx):
    session = ctx["session"]
    assert session.app._view == "done"
    assert session.app._done_day_filter == DayFilter.day(ctx["earlier_day"])
    table = session.app.query_one(DoneTable)
    assert table.row_count == 1
    assert table.ordered_rows[0].key.value == ctx["earlier_item"]


@then("the report document ends with the stored text under its own heading")
def _report_summary_shown(ctx):
    source = _report_source(ctx["session"])
    assert source.endswith("## Not matched to a project\n\n%s\n" % _SUMMARY_TEXT)


@then("the report document has no unmatched section")
def _no_report_summary_shown(ctx):
    assert "Not matched to a project" not in _report_source(ctx["session"])
