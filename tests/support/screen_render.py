from tests.support.store_seed import seed_attribution, seed_day_summary_claim, seed_usage
import argparse
import datetime
import functools
import os
from dataclasses import dataclass, replace
import sys
import threading

from lightcycle.application.services.closed_item_flow import ClosedItemFlowService
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.application.work.step_inputs import StepInputs
from lightcycle.application.work.done import CATEGORY_AUTOMATION
from lightcycle.application.flow.engine_steps import (
    RETRO_ORIGIN_LABEL,
    SUMMARY_ORIGIN_LABEL,
)
from lightcycle.domain.flow import Flow
from lightcycle.domain.work import DayFilter
from lightcycle.domain.flow.step_def import StepDef
from lightcycle.domain.pool import GithubBudget, MemoryGateState, ToolUsage
from lightcycle.domain.work import State
from lightcycle.domain.work.callout_runs import CALLOUT_RUNS, dump_runs
from tests.support.fake_fs import FakeFs
from tests.support.fake_github_budget_status import FakeGithubBudgetStatus
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers
from tests.support.step_factory import route_to_human
from tests.support.tui_harness import (
    FakeBreakerPort, FakeLauncher, FakeLock, FakeMemoryGateStatus, launch, make_test_container,
)

NOW = datetime.datetime(2026, 1, 1, 14, 16, 0)
DEFAULT_SIZE = (100, 30)
WRAPPED_BACKLOG_WIDTH = 40
WRAPPED_DONE_WIDTH = 50


def _at(minutes):
    return (NOW - datetime.timedelta(minutes=minutes)).isoformat()


class DemoStore(FakeStore):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._next_id = None

    def _new_record(self, **fields):
        record = super()._new_record(**fields)
        if self._next_id is not None:
            record["id"] = self._next_id
            self._next_id = None
        return record

    def item(self, node_id, title, description="a description", **kwargs):
        self._next_id = node_id
        return self.create_item(title, description, **kwargs)

    def step(self, node_id, **kwargs):
        self._next_id = node_id
        return self.create_step(**kwargs)


REGISTRY_TITLE = "Registry table and identity-based repo resolution"
CLONE_TITLE = "Clone-on-demand: fetch an absent project on resolve"
SCAN_TITLE = "lc project scan: recursive discovery by git remote"
WORKFLOW = "lightcycle/spec-driven@abfb01d"


def _populated_store(claimed_minutes_ago=14):
    store = DemoStore(now=lambda: _at(claimed_minutes_ago))

    scan = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    store.edit_node(
        scan,
        description="Phase 3 of the registry work. lc project scan walks a tree recursively "
        "and lists registration candidates.",
    )
    spec = store.step("LC-143.3.1", stage="spec-writer", role="agent",
                      item=scan)
    store.complete_node(spec, "done")
    coding = store.step("LC-143.3.4", stage="write-code", role="agent",
                        item=scan)
    store.step("LC-143.3.5", stage="code-open-pr", role="agent", item=scan)
    store.step("LC-143.3.6", stage="code-await-merge", role="human", item=scan)
    store.claim_ready("agent")

    registry = store.item("LC-143.1", REGISTRY_TITLE, workflow=WORKFLOW)
    store.step("LC-143.1.4", stage="write-code", role="agent", item=registry)
    store.claim_ready("agent")

    clone = store.item("LC-143.2", CLONE_TITLE, workflow=WORKFLOW)
    store.step("LC-143.2.4", stage="write-code", role="agent", item=clone)

    store.add_artifact(scan, "repo", "kenmclennan/lightcycle")
    store.add_artifact(scan, "pr", "https://github.com/kenmclennan/lightcycle/pull/143")

    return store, scan, coding


LONG_DESCRIPTION = (
    "## Problem\n\nWaits on [[LC-861]].\n\n"
    + ("This item exists to fix a header that grows without bound. " * 50).strip()
)


def _long_description_store(description=LONG_DESCRIPTION):
    store = DemoStore(now=lambda: _at(2))
    item = store.item("LC-319.1", SCAN_TITLE, workflow=WORKFLOW)
    if description is not None:
        store.edit_node(item, description=description)
    store.step("LC-319.1.4", stage="write-code", role="agent", item=item)
    store.item("LC-861", "Goals slice 4: the gate a human clears", workflow=WORKFLOW)
    return store, item


def _blocked_store():
    store = DemoStore(now=lambda: _at(3))
    blocker = store.item("LC-143.1", REGISTRY_TITLE, workflow=WORKFLOW)
    blocking_step = store.step("LC-143.1.4", stage="write-code",
                               role="agent", item=blocker)
    waiting = store.item("LC-143.2", CLONE_TITLE, workflow=WORKFLOW)
    store.step("LC-143.2.4", stage="write-code", role="agent",
               item=waiting, deps=[blocking_step])
    return store, waiting


def _no_workflow_store():
    store = DemoStore(now=lambda: _at(4))
    item = store.item("LC-561", "Engine-filed item with no workflow pin")
    store.step("LC-561.1", stage="write-code", role="agent", item=item)
    return store, item


def _human_step_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.6", stage="code-await-merge", role="human",
                      item=item)
    store.update_metadata(step, {"needs": "Resolve the merge conflict manually"})
    return store, item


def _escalated_step_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.4", stage="write-code", role="agent",
                      item=item)
    store.update_metadata(
        step,
        {
            "needs": "Which registry key wins on a naming collision",
            "reason": "Two agents wrote to the same project slug",
        },
    )
    route_to_human(store, step, "BLOCKED: Which registry key wins on a naming collision")
    fs = FakeFs(metas={
        "write-code": {"step": "write-code", "model": "sonnet", "routes": {"done": "code-open-pr"}},
    })
    return store, item, fs


LONG_ESCALATION_REASON = (
    "CI still pending on PR #424 head 7d4d840 (integration and unit-feature jobs in-progress) - "
    "scenario review itself is clean (see feedback), just waiting on CI to conclude before "
    "posting a pass verdict. Also, the integration job flaked once and was retried successfully "
    "before landing."
)


def _long_reason_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.6", stage="code-await-merge", role="human",
                      item=item)
    store.update_metadata(
        step,
        {"needs": "Resolve the merge conflict manually", "reason": LONG_ESCALATION_REASON},
    )
    return store, item


def _backlog_store():
    store = DemoStore()
    lc273 = store.item("LC-273", "Row title repeats the step name", project="lightcycle")
    store.item("LC-275", "Active glyph unreadable at terminal size", project="lightcycle")
    store.item("LC-277", "Human-facing step display names", project="saga")
    store.add_project("kenmclennan/lightcycle")
    store.add_artifact(lc273, "repo", "kenmclennan/lightcycle")
    return store


STACKED_TITLE = "A title long enough to need a continuation line for real"


STACKED_PROJECT_REPO = "kenmclennan/lightcycle-workflows"


def _stacked_priority_store():
    from lightcycle.domain.work import State

    store = DemoStore(now=lambda: _at(14))
    item = store.item("LC-3900.100.100", STACKED_TITLE, project="lightcycle-workflows")
    store.add_artifact(item, "repo", STACKED_PROJECT_REPO)
    step = store.step(
        "LC-3900.100.100.1", stage="handle-feedback", role="agent", item=item)
    store.assign(step, "worker-1")
    store.update_state(step, State.RUNNING)
    return store


STACKED_BACKLOG_PROJECT_REPO = "kenmclennan/an-extremely-long-project-name-for-testing"


def _stacked_backlog_store():
    store = DemoStore()
    store.item(
        "LIGHTCYCLE-3900.100.100.100", STACKED_TITLE, project=STACKED_BACKLOG_PROJECT_REPO,
    )
    return store


def _stacked_hierarchy_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-290.1", LONG_ITEM_TITLE, project="lightcycle")
    step = store.step(
        "LC-290.1.86", stage="implement-features", role="agent",
        item=item)
    return store, item, step


def _stacked_outputs_store():
    store = DemoStore()
    item = store.item("LC-45", "Lightcycle trend audit", project="lightcycle")
    store.add_artifact(
        item, "code-review-findings-and-remediation-plan-notes",
        "feat/LC-290.1-code-3-deliver-the-operator",
    )
    return store, item


LONG_ITEM_TITLE = "Deliver the operator-monitors-the-pipeline Blueprint"

_LOOP = [
    ("plan-next", "plan-next"),
    ("feature-writer", "feature-writer"),
    ("feature-open-pr", "open-pr"),
    ("feature-watch-ci", "watch-ci"),
    ("review-features", "review-features"),
    ("implement-features", "implement-features"),
    ("code-open-pr", "open-pr"),
    ("code-watch-ci", "watch-ci"),
    ("review-code", "review-code"),
    ("code-await-merge", "human"),
    ("handle-feedback", "handle-feedback"),
]


def _long_hierarchy_store(passes=4):
    store = DemoStore(now=lambda: _at(2))
    item = store.item(
        "LC-290.1", LONG_ITEM_TITLE, workflow="flynns-workflows/blueprint-delivery@0333918"
    )
    n = 0
    for p in range(passes):
        pid = store.open_pass(item)
        for step, role in _LOOP:
            n += 1
            step_id = store.step(
                "LC-290.1.%d" % n,
                stage=step,
                role=role,
                item=item)
            store.set_step_pass(step_id, pid)
        if p < passes - 1:
            store.close_pass(pid)
    return store, item


def _launch(store, *, lock_running=True, breaker_open=False, size=DEFAULT_SIZE, fs=None, workers=None,
            launcher=None, machine=None, memory_gate_status=None, drain=None,
            github_budget_status=None, tick_timing_status=None, phase_health_status=None, doctor_check=None,
            done_compute=None):
    container = make_test_container(
        store=store,
        lock=FakeLock(running=lock_running),
        breaker=FakeBreakerPort(
            is_open=breaker_open,
            reset_at=(NOW + datetime.timedelta(minutes=4)).timestamp() if breaker_open else None,
        ),
        fs=fs,
        workers=workers,
        launcher=launcher,
        machine=machine,
        memory_gate_status=memory_gate_status,
        drain=drain,
        github_budget_status=github_budget_status,
        tick_timing_status=tick_timing_status,
        phase_health_status=phase_health_status,
    )
    return launch(container, now=lambda: NOW, size=size, doctor_check=doctor_check,
                  done_compute=done_compute)


def _open_hub(session, node_id, tab=None):
    from lightcycle.adapters.tui.hub import HubTabStrip, NodeHubScreen

    screen = NodeHubScreen(session.app._container, node_id, lambda: NOW, initial_tab=tab)
    session.run(lambda: session.app.push_screen(screen))
    session.pause()
    session.pause()
    if tab:
        session.run(lambda: screen.query_one(HubTabStrip).set_active(tab))
        session.run(screen._apply_tab_visibility)
        session.pause()
        session.pause()
    return session


def _priority_normal(size):
    store, _scan, _coding = _populated_store()
    return _launch(store, size=size)


def _priority_empty(size):
    return _launch(FakeStore(), size=size)


def _priority_claude_unavailable(size):
    store, _scan, _coding = _populated_store()
    return _launch(store, breaker_open=True, size=size)


def _priority_stacked(size):
    return _launch(_stacked_priority_store(), size=size)


def _priority_cost_store():
    store = DemoStore(now=lambda: _at(14))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    spec = store.step("LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.complete_node(spec, "done")
    seed_usage(store, spec, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, spec, 20, {})
    store.step("LC-143.3.4", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    return store


def _priority_cost(size):
    return _launch(_priority_cost_store(), size=size)


def _priority_cost_not_recorded_store():
    store = DemoStore(now=lambda: _at(14))
    item = store.item("LC-447", SCAN_TITLE, workflow=WORKFLOW)
    feedback = store.step(
        "LC-447.4", stage="handle-feedback", role="agent", item=item)
    store.complete_node(feedback, "done")
    seed_attribution(store, feedback, 246, {})
    store.step("LC-447.5", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    return store


def _priority_cost_not_recorded(size):
    return _launch(_priority_cost_not_recorded_store(), size=size)


def _backlog_normal(size):
    session = _launch(_backlog_store(), size=size)
    session.press("]")
    return session


def _backlog_stacked(size):
    session = _launch(_stacked_backlog_store(), size=size)
    session.press("]")
    return session


def _backlog_empty(size):
    session = _launch(FakeStore(), size=size)
    session.press("]")
    return session


def _backlog_empty_filtered(size):
    store = _backlog_store()
    store.item("LC-999", "An item in another project", project="horde")
    session = _launch(store, size=size)
    session.press("]")
    session.app._backlog_project_filter = "horde"
    session.run(session.app._refresh)
    session.pause()
    return session


def _backlog_picker_open(size):
    session = _backlog_normal(size)
    session.press("f")
    return session


def _backlog_search_focused(size):
    session = _backlog_normal(size)
    session.press("/")
    return session


def _pool_workers(n):
    from tests.support.fake_workers import FakeWorkers

    return FakeWorkers(
        workers=[{"spawnid": "w%d" % i, "pid": i + 1, "started": 0} for i in range(n)],
        alive_pids=tuple(range(1, n + 1)),
    )


def _pool_prompt_session(size, worker_count):
    store, _scan, _coding = _populated_store()
    return _launch(store, size=size, workers=_pool_workers(worker_count))


def _priority_pool_holding(size):
    store, _scan, _coding = _populated_store()
    status = FakeMemoryGateStatus(MemoryGateState(cap=0))
    return _launch(store, size=size, workers=_pool_workers(2), memory_gate_status=status)


_GITHUB_BUDGET_CAPTURE = GithubBudget(
    limit=5000, remaining=4261, reset=1792503970, read_at=1792500400.0,
)


def _priority_github_budget(size):
    store, _scan, _coding = _populated_store()
    status = FakeGithubBudgetStatus(_GITHUB_BUDGET_CAPTURE)
    return _launch(store, size=size, github_budget_status=status)


def _priority_github_budget_low(size):
    store, _scan, _coding = _populated_store()
    status = FakeGithubBudgetStatus(replace(_GITHUB_BUDGET_CAPTURE, remaining=312))
    return _launch(store, size=size, github_budget_status=status)


def _priority_github_budget_close(size):
    store, _scan, _coding = _populated_store()
    status = FakeGithubBudgetStatus(replace(_GITHUB_BUDGET_CAPTURE, remaining=1200))
    return _launch(store, size=size, github_budget_status=status)


def _priority_pool_draining(size):
    from tests.support.fake_drain import FakeDrain

    store, _scan, _coding = _populated_store()
    return _launch(store, size=size, workers=_pool_workers(3), drain=FakeDrain(requested=True))


def _priority_config_changed(size):
    store, _scan, _coding = _populated_store()
    session = _launch(store, size=size)
    path = session.app._container.config.config_path()
    edited = os.stat(path).st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(edited, edited))
    session.app._refresh_status_bar()
    session.pause()
    return session


def _engine_active_store():
    store = DemoStore(now=lambda: _at(4))
    item = store.item(
        "LC-710", "lc config --edit cannot use an editor with arguments", project="lightcycle")
    store.step("LC-710.1", stage="poll-ci", role="engine", item=item)
    return store, item


def _priority_engine_active(size):
    store, _item = _engine_active_store()
    return _launch(store, size=size)


_LARGE_CHANGE_METAS = {
    "planner": {"model": "sonnet", "step": "planner", "routes": {"scoped": "coder"}},
    "coder": {"model": "sonnet", "step": "coder", "routes": {"done": "checkpoint-reviewer"}},
    "checkpoint-reviewer": {
        "model": "sonnet", "step": "checkpoint-reviewer",
        "routes": {"rejected": "coder", "accepted": "planner"},
    },
}

_LARGE_CHANGE_LOOP = (
    ("planner", "scoped"),
    ("coder", "done"),
    ("checkpoint-reviewer", "rejected"),
    ("coder", "done"),
    ("checkpoint-reviewer", "accepted"),
    ("planner", "scoped"),
    ("coder", None),
)


def _priority_run_count(size):
    store = DemoStore(now=lambda: _at(20))
    item = store.item(
        "MOR-1", "Core and basic CLI for creating, editing, saving and exporting a spec",
        project="morrow")
    pid = store.open_pass(item)
    store.open_run(item, pid, None)
    for n, (stage, outcome) in enumerate(_LARGE_CHANGE_LOOP, start=1):
        step = store.step("MOR-1.%d" % n, stage=stage, role="agent", item=item)
        store.set_step_pass(step, pid)
        if outcome:
            store.complete_node(step, outcome)
    store.claim_ready("agent", item=item)
    return _launch(store, size=size, fs=FakeFs(metas=_LARGE_CHANGE_METAS))


def _pool_stop_prompt(size):
    session = _pool_prompt_session(size, 3)
    session.press("p")
    return session


def _pool_quit_prompt(size):
    session = _pool_prompt_session(size, 3)
    session.press("q")
    return session


def _pool_stop_prompt_no_workers(size):
    session = _pool_prompt_session(size, 0)
    session.press("p")
    return session


LONG_PROJECT_NAME = "kenmclennan/a-registered-project-name-longer-than-lightcycle-workflows"


def _backlog_picker_long_label(size):
    store = _backlog_store()
    store.add_project(LONG_PROJECT_NAME)
    session = _launch(store, size=size)
    session.press("]")
    session.press("f")
    return session


def _backlog_long_project_filter(size):
    from lightcycle.application.work.project_of import short_project_label

    store = _backlog_store()
    store.add_project(LONG_PROJECT_NAME)
    session = _launch(store, size=size)
    session.press("]")
    session.app._backlog_project_filter = short_project_label(LONG_PROJECT_NAME)
    session.run(session.app._refresh)
    session.pause()
    return session


def _backlog_text_filter(size):
    from lightcycle.adapters.tui.app import BacklogFilterInput

    session = _launch(_backlog_store(), size=size)
    session.press("]")
    session.app.query_one(BacklogFilterInput).value = "row"
    session.settle_backlog_filter()
    return session


def _backlog_text_and_project_filter(size):
    from lightcycle.adapters.tui.app import BacklogFilterInput

    session = _launch(_backlog_store(), size=size)
    session.press("]")
    session.app._backlog_project_filter = "lightcycle"
    session.app.query_one(BacklogFilterInput).value = "row"
    session.settle_backlog_filter()
    return session


def _backlog_claude_unavailable(size):
    session = _launch(_backlog_store(), breaker_open=True, size=size)
    session.press("]")
    return session


def _done_store():
    store = DemoStore()
    lc273 = store.item("LC-273", "Row title repeats the step name", project="lightcycle")
    store.add_artifact(lc273, "repo", "kenmclennan/lightcycle")
    store.complete_node(lc273, "merged")
    lc275 = store.item("LC-275", "Active glyph unreadable at terminal size", project="lightcycle")
    store.add_artifact(lc275, "repo", "kenmclennan/lightcycle")
    store.complete_node(lc275, "merged")
    lc277 = store.item("LC-277", "Human-facing step display names", project="saga")
    store.complete_node(lc277, "merged")
    store.add_project("kenmclennan/lightcycle")
    return store


def _done_normal(size):
    session = _launch(_done_store(), size=size)
    session.press("]")
    session.press("]")
    return session


def _done_loading(size):
    release = threading.Event()
    store = _done_store()
    session = _launch(store, size=size, done_compute=lambda request: release.wait(30) and None)
    session.release_blocked_load = release.set
    session.press("]")
    session.press_nowait("]")
    session._run(session.pilot.pause())
    return session


def _done_search_focused(size):
    session = _done_normal(size)
    session.press("/")
    return session


def _done_empty(size):
    session = _launch(FakeStore(), size=size)
    session.press("]")
    session.press("]")
    return session


def _done_empty_filtered(size):
    store = _done_store()
    session = _launch(store, size=size)
    session.press("]")
    session.press("]")
    session.app._done_project_filter = "horde"
    session.run(session.app._refresh)
    session.pause()
    return session


def _stacked_done_store():
    store = DemoStore()
    item = store.item(
        "LIGHTCYCLE-3900.100.100.100", STACKED_TITLE, project=STACKED_BACKLOG_PROJECT_REPO,
    )
    store.complete_node(item, "merged")
    return store


def _done_stacked(size):
    session = _launch(_stacked_done_store(), size=size)
    session.press("]")
    session.press("]")
    return session


def _done_with_cost_store():
    store = DemoStore(now=lambda: _at(90))
    lc273 = store.item("LC-273", "Row title repeats the step name", project="lightcycle")
    step273 = store.step("LC-273.1", stage="write-code", role="agent", item=lc273)
    store.claim_ready("agent")
    store.accrue_active_seconds([step273], 600)
    seed_usage(store, step273, 1000, 200, 0, 0, 2.91, "list", None)
    store.complete_node(step273, "done")
    store.complete_node(lc273, "merged")
    store._records[lc273]["closed_at"] = "2026-01-01T15:00:00+00:00"

    lc275 = store.item("LC-275", "Active glyph unreadable at terminal size", project="lightcycle")
    step275 = store.step("LC-275.1", stage="write-code", role="agent", item=lc275)
    store.claim_ready("agent")
    store.accrue_active_seconds([step275], 900)
    seed_usage(store, step275, 1500, 300, 0, 0, 4.10, "list", None)
    store.complete_node(step275, "done")
    store.complete_node(lc275, "merged")
    store._records[lc275]["closed_at"] = "2026-01-02T09:30:00+00:00"

    store.add_project("kenmclennan/lightcycle")
    return store


def _done_with_cost(size):
    session = _launch(_done_with_cost_store(), size=size)
    session.press("]")
    session.press("]")
    return session


def _done_day_picker(size):
    session = _done_with_cost(size)
    session.press("d")
    return session


def _done_day_filtered(size):
    session = _done_with_cost(size)
    session.app._done_day_filter = DayFilter.day(datetime.date(2026, 1, 1))
    session.run(session.app._refresh)
    session.pause()
    return session


def _backlog_filter_wrapped(size):
    return _backlog_normal((WRAPPED_BACKLOG_WIDTH, size[1]))


def _done_filter_wrapped(size):
    session = _done_with_cost((WRAPPED_DONE_WIDTH, size[1]))
    session.app._done_day_filter = DayFilter.day(datetime.date(2026, 1, 1))
    session.run(session.app._refresh)
    session.pause()
    return session


def _report_store():
    store = DemoStore(now=lambda: NOW.isoformat())
    lc273 = store.item("LC-273", "Row title repeats the step name", project="lightcycle")
    step273 = store.step("LC-273.1", stage="write-code", role="agent", item=lc273)
    store.claim_ready("agent")
    store.accrue_active_seconds([step273], 600)
    seed_usage(store, step273, 1000, 200, 0, 0, 2.91, "list", None)
    store.complete_node(step273, "done")
    store.complete_node(lc273, "merged", disposition="completed")
    store._records[lc273]["closed_at"] = _at(60)

    lc275 = store.item("LC-275", "Active glyph unreadable at terminal size", project="lightcycle")
    store.complete_node(lc275, "merged", disposition="abandoned")
    store._records[lc275]["closed_at"] = "2025-12-31T09:30:00+00:00"

    aud1 = store.item("AUD-1", "Quarterly review of recent audits", project="lightcycle")
    store.complete_node(aud1, "merged", disposition="completed")
    store._records[aud1]["closed_at"] = _at(30)
    store.label_add(aud1, RETRO_ORIGIN_LABEL)

    lc277 = store.item("LC-277", "Human-facing step display names", project="lightcycle")
    parked = store.step("LC-277.1", stage="scope-and-code", role="agent", item=lc277)
    route_to_human(store, parked, "which display convention should win here")

    store.add_project("kenmclennan/lightcycle")
    return store


def _automation_store():
    store = DemoStore(now=lambda: NOW.isoformat())
    for index, (item_id, title, label, step_name, cost, minutes) in enumerate([
        ("AUD-48", "Audit of recent work", RETRO_ORIGIN_LABEL, "audit", 0.42, 30),
        ("SUM-3", "Daily summary: 2026-09-19", SUMMARY_ORIGIN_LABEL, "daily-summary", 0.11, 90),
        ("LC-12", "Labelled before the shortcode existed", RETRO_ORIGIN_LABEL, "audit", 0.35, 210),
    ]):
        item = store.item(item_id, title)
        step = store.step("%s.1" % item_id, stage=step_name, role="agent", item=item)
        store.claim_ready("agent")
        seed_usage(store, step, 100, 10, 0, 0, cost, "list", None)
        store.complete_node(step, "done")
        store.complete_node(item, "merged", disposition="completed")
        store._records[item]["closed_at"] = _at(minutes)
        store.label_add(item, label)
    return store


def _done_automations(size):
    session = _launch(_automation_store(), size=size)
    session.press("]")
    session.press("]")
    session.app._done_category = CATEGORY_AUTOMATION
    session.run(session.app._refresh)
    session.pause()
    return session


def _report_with_automation(size):
    session = _launch(_automation_store(), size=size)
    for _ in range(3):
        session.press("]")
    return session


def _report_today(size):
    session = _launch(_report_store(), size=size)
    session.press("]")
    session.press("]")
    session.press("]")
    return session


def _report_day_picker(size):
    session = _report_today(size)
    session.press("d")
    return session


def _report_historical_day(size):
    session = _report_today(size)
    session.app._report_day_filter = DayFilter.day(datetime.date(2025, 12, 31))
    session.run(session.app._refresh_report_view)
    session.pause()
    return session


def _report_stacked(size):
    session = _launch(_report_store(), size=(40, size[1]))
    session.press("]")
    session.press("]")
    session.press("]")
    return session


def _report_with_summary(size, width=None):
    store = _report_store()
    today = NOW.date()
    with store.transaction():
        store.mark_day_summary_dirty(today)
        seed_day_summary_claim(store, today, step_id="fake-summary-step", spawn_count=1)
    store.finish_day_summary(
        today,
        summary="Closed a handful of items today, mostly hardening the reporting surface.",
        summarized_count=1,
        clear_dirty=True,
    )
    session = _launch(store, size=(width or size[0], size[1]))
    session.press("]")
    session.press("]")
    session.press("]")
    return session


def _report_by_project(size, width=None):
    store = _report_store()
    today = NOW.date()
    yo7 = store.item("YO-7", "Open a note from the list", project="yori")
    store.complete_node(yo7, "merged", disposition="completed")
    store._records[yo7]["closed_at"] = _at(45)
    yo8 = store.item("YO-8", "Note list sorts by title", project="yori")
    store.complete_node(yo8, "merged", disposition="completed")
    store._records[yo8]["closed_at"] = _at(50)
    with store.transaction():
        store.mark_day_summary_dirty(today)
        seed_day_summary_claim(store, today, step_id="fake-summary-step", spawn_count=1)
    store.finish_day_summary(
        today,
        summary=(
            "Delivered\n"
            "- Row titles stop repeating the step name [LC-273]\n"
            "- Yori opens a note from the list [YO-7]\n"
            "- A line the summariser could not attribute\n"
            "\n"
            "Fixed\n"
            "- The note list sorts by title [YO-8]\n"
        ),
        summarized_count=3,
        clear_dirty=True,
    )
    session = _launch(store, size=(width or size[0], size[1]))
    session.press("]")
    session.press("]")
    session.press("]")
    return session


def _report_stacked_with_summary(size):
    return _report_with_summary(size, width=40)


def _hub_hierarchy(size):
    store, scan, _coding = _populated_store()
    return _open_hub(_launch(store, size=size), scan, tab="workflow")


def _hub_workflow_engine_active(size):
    store, item = _engine_active_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hub_hierarchy_stacked(size):
    store, item, _step = _stacked_hierarchy_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hierarchy_cost_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    recorded = store.step(
        "LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.complete_node(recorded, "done")
    seed_usage(store, recorded, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, recorded, 20, {})
    not_recorded = store.step(
        "LC-143.3.4", stage="handle-feedback", role="agent", item=item)
    store.complete_node(not_recorded, "done")
    seed_attribution(store, not_recorded, 246, {})
    store.step("LC-143.3.6", stage="code-await-merge", role="human", item=item)
    return store, item


def _hub_hierarchy_cost(size):
    store, item = _hierarchy_cost_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hierarchy_human_square_store():
    store = DemoStore(now=lambda: _at(30))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)

    done_human = store.step(
        "LC-143.3.1", stage="ready-merge", role="human", item=item)
    store.complete_node(done_human, "merged")
    store._records[done_human]["closed_at"] = _at(10)

    blocker = store.step("LC-143.3.4", stage="write-code", role="agent", item=item)
    queued_human = store.step(
        "LC-143.3.5", stage="ready-merge", role="human", item=item,
        deps=[blocker])

    done_agent = store.step(
        "LC-143.3.6", stage="spec-writer", role="agent", item=item)
    store.complete_node(done_agent, "done")
    store._records[done_agent]["closed_at"] = _at(8)

    store.step("LC-143.3.7", stage="code-await-merge", role="human", item=item)

    return store, item, queued_human


def _hub_hierarchy_human_square(size):
    store, item, _queued_human = _hierarchy_human_square_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hierarchy_callouts_store():
    store = DemoStore(now=lambda: _at(30))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    first = store.step("LC-143.3.1", stage="ready-merge", role="human", item=item)
    second = store.step("LC-143.3.2", stage="code-await-merge", role="human", item=item)
    base = NOW.timestamp()
    store.replace_artifact(first, CALLOUT_RUNS, dump_runs({
        "recognizer-spec-view": {
            "status": "ok", "wait": False, "started": base - 100, "finished": base - 60,
            "deadline": base + 100, "timeout": 200, "message": None, "artifacts": []},
        "spec-digest": {
            "status": "running", "wait": True, "started": base - 20,
            "deadline": base + 100, "timeout": 120, "message": None, "artifacts": []},
    }), internal=True)
    store.replace_artifact(second, CALLOUT_RUNS, dump_runs({
        "lint-view": {
            "status": "failed", "wait": False, "started": base - 50, "finished": base - 30,
            "deadline": base + 100, "timeout": 120, "message": "exited with code 1",
            "artifacts": []},
    }), internal=True)
    return store, item


def _hub_hierarchy_callouts(size):
    store, item = _hierarchy_callouts_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hierarchy_time_store():
    clock = {"now": _at(40)}
    store = DemoStore(now=lambda: clock["now"])
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)

    done = store.step("LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([done], 60 * 20)
    clock["now"] = _at(16)
    store.complete_node(done, "done")
    store._records[done]["closed_at"] = _at(16)

    clock["now"] = _at(12)
    active = store.step("LC-143.3.4", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([active], 60 * 9)

    clock["now"] = _at(6)
    store.step("LC-143.3.5", stage="code-open-pr", role="agent", item=item)
    store.step("LC-143.3.6", stage="code-await-merge", role="human", item=item)
    return store, item


def _hub_hierarchy_time(size):
    store, item = _hierarchy_time_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _hierarchy_parked_ran_store():
    clock = {"now": _at(40)}
    store = DemoStore(now=lambda: clock["now"])
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)

    ran = store.step("LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([ran], 60 * 20)
    seed_usage(store, ran, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, ran, 20, {})
    clock["now"] = _at(16)
    store.complete_node(ran, "done")
    store._records[ran]["closed_at"] = _at(16)

    clock["now"] = _at(14)
    parked = store.step("LC-143.3.4", stage="watch-ci", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([parked], 57)
    seed_usage(store, parked, 500, 100, 0, 0, 0.23, "list", None)
    seed_attribution(store, parked, 9, {})
    clock["now"] = _at(13)
    route_to_human(store, parked, "BLOCKED: re-run the CI job")

    clock["now"] = _at(6)
    store.step("LC-143.3.6", stage="code-await-merge", role="human", item=item)
    return store, item


def _hub_hierarchy_parked_ran(size):
    store, item = _hierarchy_parked_ran_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


def _stacked_hierarchy_time_store():
    store = DemoStore(now=lambda: _at(12))
    item = store.item("LC-290.1", LONG_ITEM_TITLE, project="lightcycle")
    step = store.step(
        "LC-290.1.86", stage="implement-features", role="agent",
        item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([step], 60 * 9)
    return store, item, step


def _hub_hierarchy_stacked_time(size):
    store, item, _step = _stacked_hierarchy_time_store()
    return _open_hub(_launch(store, size=size), item, tab="workflow")


_LOG_PATH = "/fake/logs/worker-write-code.log"

_LOG_EXCERPT = (
    b'{"type":"assistant","message":{"model":"claude-sonnet-4-6","id":"msg_9gmXGiUWuLMEWJM07HdrCHvm","type":"message","role":"assistant","content":[{"type":"text","text":"Now run the tests and linter to verify everything is green."}],"stop_reason":null,"stop_sequence":null,"stop_details":null,"usage":{"input_tokens":1,"cache_creation_input_tokens":555,"cache_read_input_tokens":34014,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":555},"output_tokens":2,"service_tier":"standard","inference_geo":"not_available"},"diagnostics":null,"context_management":null},"parent_tool_use_id":null,"session_id":"00ac1a59-a39e-52be-a577-5f13db9ba373","uuid":"51941f41-2347-f966-5d92-5fcedbfe9322","request_id":"req_pMH4CqBg8N69h5GRqIwnWGjD"}\n'
    b'{"type":"assistant","message":{"model":"claude-sonnet-4-6","id":"msg_9gmXGiUWuLMEWJM07HdrCHvm","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_STYh6S2JGnIaIXZlaDMWMb9E","name":"Bash","input":{"command":"cd /Users/dev/workspace/projects/sample-app/.worktrees/wt1 && bash tests/run.sh 2>&1 | tail -20","description":"Run test suite in worktree","timeout":120000},"caller":{"type":"direct"}}],"stop_reason":null,"stop_sequence":null,"stop_details":null,"usage":{"input_tokens":1,"cache_creation_input_tokens":555,"cache_read_input_tokens":34014,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":555},"output_tokens":2,"service_tier":"standard","inference_geo":"not_available"},"diagnostics":null,"context_management":null},"parent_tool_use_id":null,"session_id":"00ac1a59-a39e-52be-a577-5f13db9ba373","uuid":"21396294-7e2e-cd22-c1d6-1e779a84c898","request_id":"req_pMH4CqBg8N69h5GRqIwnWGjD"}\n'
    b'{"type":"assistant","message":{"model":"claude-sonnet-4-6","id":"msg_09rMu7EmumBuaNlF9E07GlRh","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_ryJZCjW0BPFqbnSaDcM9qI8q","name":"Bash","input":{"command":"cd /Users/dev/workspace/projects/sample-app/.worktrees/wt1 && uv run ruff check .","description":"Run ruff linter in worktree"},"caller":{"type":"direct"}}],"stop_reason":null,"stop_sequence":null,"stop_details":null,"usage":{"input_tokens":1,"cache_creation_input_tokens":262,"cache_read_input_tokens":34569,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":262},"output_tokens":57,"service_tier":"standard","inference_geo":"not_available"},"diagnostics":null,"context_management":null},"parent_tool_use_id":null,"session_id":"00ac1a59-a39e-52be-a577-5f13db9ba373","uuid":"df300c01-62eb-94e0-d8de-887acf423dd5","request_id":"req_9B3HQDq4jWof6jmnzDjGAQH5"}\n'
    b'{"type":"user","message":{"role":"user","content":[{"tool_use_id":"toolu_ryJZCjW0BPFqbnSaDcM9qI8q","type":"tool_result","content":"All checks passed!","is_error":false}]},"parent_tool_use_id":null,"session_id":"00ac1a59-a39e-52be-a577-5f13db9ba373","uuid":"8fdf8e0d-ceaa-77b3-2d6e-ceb3b321b986","timestamp":"2026-07-03T12:42:28.304Z","tool_use_result":{"stdout":"All checks passed!","stderr":"","interrupted":false,"isImage":false,"noOutputExpected":false}}\n'
    b'{"type":"assistant","message":{"model":"claude-sonnet-4-6","id":"msg_eufvys2GV6nPBf3orlLiVsyh","type":"message","role":"assistant","content":[{"type":"text","text":"Ruff is clean. Waiting for tests."}],"stop_reason":null,"stop_sequence":null,"stop_details":null,"usage":{"input_tokens":1,"cache_creation_input_tokens":222,"cache_read_input_tokens":34831,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":222},"output_tokens":2,"service_tier":"standard","inference_geo":"not_available"},"diagnostics":null,"context_management":null},"parent_tool_use_id":null,"session_id":"00ac1a59-a39e-52be-a577-5f13db9ba373","uuid":"9642b52c-ed05-2c55-7f8f-f70c6a8a14f3","request_id":"req_MVuMIm79yNF5BpftMuHGjx5F"}\n'
    b'{"type":"assistant","message":{"model":"claude-sonnet-5","id":"msg_ov1gqhQMuBaHHEuS4KT2yglE","type":"message","role":"assistant","content":[{"type":"text","text":"# User Story Acceptance Criteria Extraction\\n\\n## 18fdcc37-373a-4b2c-a045-18a1c20e0fc3 \\u2014 \\"Open the item detail view\\"\\n- Given the priority list is showing, when I select a row and press Enter or \\u2192, then the item\'s detail view opens, replacing the list on screen.\\n- Given the detail view has just opened, when it renders, then it shows the item\'s identity - id, title, owning project, theme (if it has one), and the workflow it\'s running under (if any).\\n- Given the item has a description, when the detail view renders, then the description is shown in the header, below the identity fields.\\n- Given the item has no description, when the detail view renders, then no description line is shown.\\n\\n## 45d7d629-f736-4875-8470-f928558a88ea \\u2014 \\"See the item\'s current step, role, and elapsed time\\"\\n- Given an item\'s detail view is open, when I look at it, then it names the current step.\\n- Given the current step is performed by a worker, when I look at the detail view, then it names the role (e.g. write-code, review-code).\\n- Given the item is active, when I look at the detail view, then it shows an approximate elapsed time, matching the list\'s format (e.g. \'14m\', \'1h 7m\').\\n- Given the current step is a human step with no worker, when I look at the detail view, then no role or elapsed time is shown for a worker that doesn\'t exist.\\n\\n## 265befe7-7a49-4219-8f4c-8aabee2f201d \\u2014 \\"Return to the list without losing position\\"\\n- Given I opened an item\'s detail view from a specific row, when I close it with Esc or \\u2190, then the priority list reappears with that row still selected and the same scroll position.\\n- Given I scrolled or navigated within the detail view itself, when I return to the list, then the list\'s scroll position is unaffected by anything I did inside the detail view.\\n\\n## 4bee4625-16c6-4f37-a7af-01893eba78ea \\u2014 \\"See why an item is escalated\\"\\n- Given an item is blocked on a dependency, when I open its detail view, then it names the specific blocking dependency.\\n- Given an item\'s current step is escalated (e.g. rejected, needing rework), when I open its detail view, then it names what\'s being asked of me.\\n- Given an item is active or queued, not needs-attention, when I open its detail view, then no escalation reason is shown.\\n- Given an item is blocked on another item\'s completion, when I select the named blocking item with Enter or \\u2192, then I\'m taken straight to that item\'s own detail view.\\n- Given I jumped to a blocking item\'s hub via that link, when I press Esc or \\u2190, then I return to the original, blocked item\'s hub - not the priority list - at the tab I was on.\\n\\n## 74dd1219-8a28-4c16-a293-83a82b4db930 \\u2014 \\"Land on the tab that matches the item\'s status\\"\\n- Given the node is active (a worker is performing its current step), when I open it, then it lands on the Log tab.\\n- Given the node is a needs-attention item on a human step (e.g. await-merge, or rejected/needs rework), when I open it, then it lands on the Artifacts tab.\\n- Given the node is blocked on another item\'s completion, or is still queued/not yet run, when I open it, then it lands on the Hierarchy tab.\\n- Given the node is done, when I open it, then it lands on the Artifacts tab, same as a needs-attention item on a human step.\\n- Given the node is a theme, when I open it, then it lands on the Hierarchy tab, since a theme has no single item-level state of its own to key a different default off.\\n\\n## 3480e340-d1f3-44ac-a0d8-e6ef269f6d13 \\u2014 \\"Cycle tabs with [ and ]\\"\\n- Given a node\'s hub is open, when I press ], then the next tab in the Hierarchy \\u2192 Log \\u2192 Artifacts cycle becomes active.\\n- Given a node\'s hub is open, when I press [, then the previous tab in that cycle becomes active.\\n- Given a node\'s hub is open, on any tab, when I press Tab, then I jump straight to Backlog (or Current work), same as everywhere else - it never gets reinterpreted as a tab-cycle key.\\n- (What field notes cycle order explicitly: ] moves Hierarchy \\u2192 Log \\u2192 Artifacts \\u2192 Hierarchy; [ moves the reverse direction.)\\n\\n## 9c53daa8-4b1a-425e-a3be-4f4a2ba53849 \\u2014 \\"See which nodes have content\\"\\n- Given a node has at least one artifact whose internal flag is false, when it appears in the hierarchy, then it shows a content indicator.\\n- Given a node has only internal-flagged artifacts, or none at all, when it appears in the hierarchy, then no content indicator is shown.\\n- Given the content indicator is shown, when I open that node, then at least one artifact I can actually view is there.\\n\\n## f448a52c-0755-4ded-bea1-7992a79555e4 \\u2014 \\"See the hierarchy from its root node down\\"\\n- Given a node under a theme, when I open the hierarchy from it, then it shows that theme at the top with all its items and their steps below.\\n- Given a themeless item, when I open the hierarchy from it or one of its steps, then it shows that item as the root, with its steps below - no blank or missing theme row.\\n- Given the hierarchy is showing, when I look at any node, then its depth (theme/item/step) is visible by indentation.\\n\\n## 833b6039-ab42-4b6a-b1d7-e757b9dc9233 \\u2014 \\"See each node\'s id, status, and role in the hierarchy\\"\\n- Given a node in the hierarchy, when it renders, then its own real id (e.g. LC-143.3.4) is shown alongside its title, and its current state is shown using the same labels/icons/colours as the priority list.\\n- Given a node\'s state changes while the hierarchy is open, when that happens, then it updates without a manual refresh.\\n- Given a step node has been performed, or is being performed, by a worker, when it renders in the hierarchy, then its role (e.g. write-code, review-code) is shown alongside its state.\\n- Given a step node is a human step, when it renders, then no role is shown for a worker that doesn\'t exist. (Context: for human steps the literal text \\"human\\" is rendered in the role slot - the distinction is worker-role name vs. the \\"human\\" value, not role vs. no role at all.)\\n- Given a node is blocked on another item\'s completion, when it renders in the hierarchy, then a dependency indicator is shown alongside its state, distinct from other blocked reasons.\\n\\n## 92e81697-0e0b-4290-ac26-ba46ca3f680d \\u2014 \\"Scroll the hierarchy with the keyboard\\"\\n- Given the hierarchy has more rows than fit on screen, when I press up/down, then the selection moves to the previous/next node, scrolling as needed.\\n- Given the selection is at the first or last node, when I press past the end, then it stays put rather than wrapping.\\n- Given the hierarchy is longer than one screen, when I press Ctrl+U or Ctrl+D, then the view jumps by roughly a full screen at a time.\\n\\n## ccd1d6ac-5812-43f6-a9bc-4cdfb667fa57 \\u2014 \\"Open a node from the hierarchy\\"\\n- Given any node (theme, item, or step) is selected in the hierarchy, when I confirm the selection with Enter or \\u2192, then it opens into its own tabbed hub, landing on the tab that matches its state.\\n- Given the selected node is a step rather than a theme or item, when its hub opens, then the header shows its role and state in place of the theme/workflow/description fields, which only apply to themes and items.\\n\\n## ded8dbd1-c1ef-45c0-97df-562b72a52e91 \\u2014 \\"Return to the hierarchy tab without losing position\\"\\n- Given I opened a node from the Hierarchy tab, when I close it with Esc or \\u2190, then the Hierarchy tab reappears with that node still selected and scrolled to the same position.\\n\\n## eaa87e0b-0a4f-4c35-b3ff-d372ec1a286f \\u2014 \\"Keep ancestry visible while I scroll\\"\\n- Given I scroll down past a node\'s parent item or theme, when they leave the visible scroll area, then their row stays pinned to the top instead of scrolling away.\\n- Given I scroll back up to where the ancestor\'s actual row is, when it comes back into normal view, then the pinned duplicate is no longer shown.\\n\\n## 8f6e008e-f9d8-4c6d-a061-02da7002bd42 \\u2014 \\"Jump straight to a node\'s artifacts or log from the hierarchy\\"\\n- Given a node is highlighted in the tree, when I press a, then its artifact list opens directly.\\n- Given a node is highlighted in the tree, when I press l, then its log opens directly - live if it\'s the active step, past/historical if it\'s done.\\n- Given the highlighted node is a human step or hasn\'t run yet, when I press l, then the shortcut is a no-op, consistent with there being no log content to show.\\n\\n## 3b552243-e146-426c-b0e1-2c3c0d2b3801 \\u2014 \\"See the current node highlighted in the hierarchy\\"\\n- Given the current node is a root item or theme with no parent, when I view the Hierarchy tab, then it\'s highlighted at the top row.\\n- Given the current node is nested under a theme and/or a parent item, when I view the Hierarchy tab, then it\'s highlighted at its actual depth, not the top row.\\n\\n## 7f92f015-2d19-449f-bb47-f389e6dc9691 \\u2014 \\"Explore a backlog item\'s context in the hierarchy\\"\\n- Given a backlog item is selected, when I open it with Enter or \\u2192, then its hub opens, landing on the Hierarchy tab, showing its place in the tree.\\n\\n## 572ae397-7fb6-453c-832a-80700e1bd483 \\u2014 \\"Return to the backlog without losing position\\"\\n- Given I opened a backlog item\'s hub, when I close it with Esc or \\u2190, then the backlog reappears at the same scroll/selection position.\\n\\n## 02c20dfb-88af-4b91-887b-6c9f1fa660aa \\u2014 \\"See whether Claude is available to process work\\"\\n- Given the circuit breaker is closed, when I view any screen, then the footer\'s status line shows \\"claude available\\" in its default styling, next to the pool status.\\n- Given the circuit breaker is open, when I view any screen, then the footer\'s status line shows \\"claude unavailable\\" plus the time it will next probe for recovery (e.g. \\"resumes 14:32:00\\"), styled as an alert.\\n- Given the breaker opened while a step\'s worker was running and that worker was killed and reclaimed back to ready, when I open that node, then the hub shows its real current state (queued, not active) - the same reclaim behavior the engine already applies to any lost worker, not new behavior this indicator introduces.\\n- Given the breaker closes again, when the next poll runs, then the footer returns to \\"claude available\\" without requiring a restart."}],"stop_reason":null,"stop_sequence":null,"stop_details":null,"usage":{"input_tokens":2,"cache_creation_input_tokens":26640,"cache_read_input_tokens":11539,"cache_creation":{"ephemeral_5m_input_tokens":26640,"ephemeral_1h_input_tokens":0},"output_tokens":2,"service_tier":"standard","inference_geo":"not_available"},"diagnostics":null,"context_management":null},"parent_tool_use_id":"toolu_GTXBsMaVjbYXRt8QkkcIvjKH","session_id":"930d5260-0f07-d352-3716-5e61f077461d","uuid":"f5ecb5fd-3346-42c6-7546-4de2860bfd35","timestamp":"2026-08-17T13:42:03.904Z","request_id":"req_je4TjcfGsmzB8x9QrmXpERUM","subagent_type":"general-purpose","task_description":"Summarize WI-005 story acceptance criteria"}\n'
)


def _hub_active_log(size):
    store, _scan, coding = _populated_store()
    fs = FakeFs(files={_LOG_PATH: _LOG_EXCERPT})
    workers = FakeWorkers(
        workers=[{"step": coding, "role": "write-code", "pid": 4242, "pid_started": None,
                  "log": _LOG_PATH}],
        alive_pids={4242},
    )
    return _open_hub(_launch(store, size=size, fs=fs, workers=workers), coding, tab="log")


def _hub_log_earlier_not_loaded(size):
    from lightcycle.adapters.tui.hub import LogPane
    from lightcycle.adapters.tui.hub_render import LOG_INITIAL_TAIL_BYTES

    store, _scan, coding = _populated_store()
    repeats = 3 * LOG_INITIAL_TAIL_BYTES // len(_LOG_EXCERPT) + 1
    fs = FakeFs(files={_LOG_PATH: _LOG_EXCERPT * repeats})
    workers = FakeWorkers(
        workers=[{"step": coding, "role": "write-code", "pid": 4242, "pid_started": None,
                  "log": _LOG_PATH}],
        alive_pids=set(),
    )
    session = _open_hub(_launch(store, size=size, fs=fs, workers=workers), coding, tab="log")
    pane = session.app.screen.query_one(LogPane)
    pane.quiet_top = True
    session.run(lambda: pane.scroll_home(animate=False))
    session.pause()
    pane.quiet_top = False
    return session


def _hub_log_finished(size):
    store, _scan, coding = _populated_store()
    fs = FakeFs(files={_LOG_PATH: _LOG_EXCERPT})
    workers = FakeWorkers(
        workers=[{"step": coding, "role": "write-code", "pid": 4242, "pid_started": None,
                  "log": _LOG_PATH}],
        alive_pids=set(),
    )
    return _open_hub(_launch(store, size=size, fs=fs, workers=workers), coding, tab="log")


def _hub_outputs(size):
    store, scan, _coding = _populated_store()
    return _open_hub(_launch(store, size=size), scan, tab="outputs")


def _hub_outputs_stacked(size):
    store, item = _stacked_outputs_store()
    return _open_hub(_launch(store, size=size), item, tab="outputs")


FINDINGS_TEXT = (
    "Lightcycle trend audit - N=93 closed items, batch: 1nu, 33j, tg-2, tg-18, tg-20,\n"
    "LC-4.1, LC-8.1, LC-3.1, LC-10, LC-5.1, LC-7.1, LC-7.2, LC-18, LC-19, LC-13.1, LC-20, LC-13.4, LC-21.\n"
    "\n"
    "FINDING 1: Recurring missed version bump causes avoidable review-reject/rework cycles.\n"
    "The version-bump CI gate was missed by build/implementation steps at least twice independently."
)
BRIEF_PATH = "/home/dev/workspace/specs/GRID-012-agents-report-tool-friction.md"


def _artifact_viewer_store():
    store = DemoStore(now=lambda: _at(2))
    item = store.item("LC-45", "Lightcycle trend audit", project="lightcycle")
    store.add_artifact(item, "findings", FINDINGS_TEXT, kind="text")
    store.add_artifact(
        item, "watched-prs",
        "lightcycle/pull/277\nlightcycle/pull/281\nlightcycle-specs/pull/61",
        kind="list",
    )
    store.add_artifact(item, "pr", "https://github.com/kenmclennan/lightcycle/pull/277", kind="url")
    store.add_artifact(item, "brief", BRIEF_PATH, kind="filepath")
    return store, item


def _open_artifact_at(session, item, tab_row):
    from lightcycle.adapters.tui.hub import OutputsTable

    session = _open_hub(session, item, tab="outputs")
    table = session.app.screen.query_one(OutputsTable)
    session.run(lambda: table.move_cursor(row=tab_row))
    session.press("enter")
    session.pause()
    session.pause()
    session.pause()
    session.pause()
    return session


def _doctor_report_view(size):
    from lightcycle.application.inspect import DoctorReport
    from lightcycle.domain.health import Problem

    report = DoctorReport(problems={"workflows": [Problem(
        "workflows",
        "flynns-workflows: behind main - pulled 1cf796873241, remote ba40bbe64130",
        kind=None,
        fix="lc workflow upgrade flynns-workflows",
    )]})
    session = _launch(FakeStore(), size=size, doctor_check=lambda: report)
    session.press("D")
    session.pause()
    return session


def _artifact_viewer_text(size):
    store, item = _artifact_viewer_store()
    return _open_artifact_at(_launch(store, size=size), item, 0)


def _artifact_viewer_list(size):
    store, item = _artifact_viewer_store()
    return _open_artifact_at(_launch(store, size=size), item, 1)


def _artifact_viewer_url_toast(size):
    store, item = _artifact_viewer_store()
    launcher = FakeLauncher(url_succeeds=True)
    return _open_artifact_at(_launch(store, size=size, launcher=launcher), item, 2)


def _artifact_viewer_filepath_toast(size):
    store, item = _artifact_viewer_store()
    fs = FakeFs(files={BRIEF_PATH: b"content"})
    launcher = FakeLauncher(path_succeeds=True)
    return _open_artifact_at(_launch(store, size=size, fs=fs, launcher=launcher), item, 3)


def _running_with_dependency_store():
    store = DemoStore(now=lambda: _at(3))
    blocker = store.item("LC-143.1", REGISTRY_TITLE, workflow=WORKFLOW)
    blocking_step = store.step("LC-143.1.4", stage="write-code",
                               role="agent", item=blocker)
    running = store.item("LC-143.2", CLONE_TITLE, workflow=WORKFLOW)
    dependent_step = store.step("LC-143.2.4", stage="write-code", role="agent",
                                item=running, deps=[blocking_step])
    store.assign(dependent_step, "worker-1")
    store.update_state(dependent_step, State.RUNNING)
    return store, running


def _hub_done_item(size):
    store, scan, coding = _populated_store()
    seed_usage(store, "LC-143.3.1", 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, "LC-143.3.1", 20, {})
    store.complete_node(coding, "done")
    store.complete_node(scan, "done")
    store._records[scan]["closed_at"] = _at(2)
    return _open_hub(_launch(store, size=size), scan)


INSTALLED_WORKFLOW_NAME = "lightcycle/spec-driven"
INSTALLED_WORKFLOW = INSTALLED_WORKFLOW_NAME + "@c0ffee1"


class _PrunedFlowService(ClosedItemFlowService):
    def __init__(self, container, gone):
        super().__init__(
            container.workflow_bundle, container.store, container.config,
            container.workflow_source)
        self._gone = gone

    def resolve_selection(self, selector):
        if selector == INSTALLED_WORKFLOW_NAME:
            return INSTALLED_WORKFLOW
        return super().resolve_selection(selector)

    def load_graph(self, name=None):
        self._refuse_gone(name)
        return super().load_graph(name)

    def load_flow(self, name=None):
        self._refuse_gone(name)
        return super().load_flow(name)

    def _refuse_gone(self, name):
        if name in self._gone:
            raise ValueError("workflow %r not found" % name)


def _done_item_with_gone_pin(size, gone):
    store, scan, coding = _populated_store()
    store.complete_node(coding, "done")
    store.complete_node(scan, "done")
    store._records[scan]["closed_at"] = _at(2)
    session = _launch(store, size=size)
    container = session.app._container
    container.reading_flow_service = lambda: _PrunedFlowService(container, gone)
    return _open_hub(session, scan)


def _hub_done_item_flow_fallback(size):
    return _done_item_with_gone_pin(size, (WORKFLOW,))


def _hub_done_item_flow_unreadable(size):
    return _done_item_with_gone_pin(size, (WORKFLOW, INSTALLED_WORKFLOW))


def _hub_blocked_dependency(size):
    store, waiting = _blocked_store()
    return _open_hub(_launch(store, size=size), waiting)


def _hub_no_workflow(size):
    store, item = _no_workflow_store()
    return _open_hub(_launch(store, size=size), item)


def _hub_running_with_dependency(size):
    store, running = _running_with_dependency_store()
    return _open_hub(_launch(store, size=size), running)


def _hub_gate(size):
    store, item = _human_step_store()
    return _open_hub(_launch(store, size=size), item)


class _PresentsFlowService:
    def __init__(self, real, stage, presents, detail=None, owner="human"):
        self._real = real
        self._flow = Flow({stage: StepDef(owner=owner, presents=presents, detail=detail)})

    def flow_for(self, node):
        return self._flow

    def meta_for_step(self, stage, name=None):
        if stage == "audit":
            return {"produces": {"findings": "optional"}}
        return self._real.meta_for_step(stage, name)

    def __getattr__(self, name):
        return getattr(self._real, name)


GATE_DESCRIPTION = "Triage description the gate presents"
GATE_FINDINGS_LINES = (
    "Findings digest the gate presents",
    "- registry.py: scan skips symlinked checkouts",
    "- cli.py: project scan prints no summary line",
)
GATE_FINDINGS = "\n".join(GATE_FINDINGS_LINES)
MERGE_REPORT = "Approved: the scan walks nested checkouts and the tests cover the symlink case."
MERGE_PR = "https://github.com/kenmclennan/lightcycle/pull/143"
CONTEXT_SPEC_REPORT = "Spec merged; build as written."
CONTEXT_REFLECTION = "The spec named every file; no guessing."
CONTEXT_FINDINGS = (
    "## Finding\nThe scan skips symlinked checkouts.\n\n"
    "- cli.py: project scan prints no summary line\n"
    "- tests: no symlink case\n\n"
    "See [the scan spec](https://example.test/scan-spec) or https://example.test/scan."
)


def _gate_presenting(size, stage, presents, findings=False, detail=None):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    store.edit_node(item, description=GATE_DESCRIPTION)
    gate = store.step("LC-143.3.6", stage=stage, role="human", item=item)
    if findings:
        audit = store.step("LC-143.3.5", stage="audit", role="agent", item=item)
        store.add_artifact(audit, "findings", GATE_FINDINGS)
    session = _launch(store, size=size)
    container = session.app._container
    real = container.reading_flow_service()
    container.reading_flow_service = lambda: _PresentsFlowService(real, stage, presents, detail=detail)
    return _open_hub(session, gate)


def _hub_gate_presents_pr(size):
    return _gate_presenting(size, "await-merge", "pr")


def _hub_gate_presents_description(size):
    return _gate_presenting(size, "review-scope", "description")


def _hub_gate_presents_findings(size):
    return _gate_presenting(size, "review-findings", "artifact:findings", findings=True)


def _hub_gate_declares_findings_detail(size):
    return _gate_presenting(
        size, "review-findings", "artifact:findings", findings=True, detail=("in:findings",))


CALLOUT_REVIEW_VIEW = (
    "Review view skipped: https://github.com/kenmclennan/lightcycle-specs/pull/1161 is in "
    "kenmclennan/lightcycle-specs, not the item's repository kenmclennan/lightcycle."
)
CALLOUT_SPEC_PROPOSAL_VIEW = (
    "recognizer://open?repo=%2FUsers%2Fkenmclennan%2Fworkspace%2Fprojects%2Flightcycle"
    "&view=review-spec-LC-1571"
)


def _hub_gate_merge(
    size, detail=("pr", "in:report"), report=MERGE_REPORT, callouts=False,
):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    review = store.step("LC-143.3.5", stage="code-review", role="agent", item=item)
    store.claim_ready("agent")
    store.set_report(review, report)
    store.complete_node(review, "done")
    gate = store.step(
        "LC-143.3.6", stage="code-await-merge", role="human", item=item, previous=review)
    pid = store.open_pass(item)
    store.set_step_pass(gate, pid)
    rid = store.open_run(item, pid, "code")
    store.set_branch(rid, "feat/LC-143-scan")
    store.set_pr(rid, MERGE_PR)
    if callouts:
        base = NOW.timestamp()
        store.replace_artifact(gate, CALLOUT_RUNS, dump_runs({
            "review": {
                "status": "ok", "wait": False, "started": base - 100, "finished": base - 60,
                "deadline": base + 100, "timeout": 200, "message": None,
                "artifacts": [
                    {"label": "Review view", "kind": "text", "value": CALLOUT_REVIEW_VIEW},
                    {
                        "label": "Spec proposal view", "kind": "url",
                        "value": CALLOUT_SPEC_PROPOSAL_VIEW,
                    },
                ]},
        }), internal=True)
    fs = FakeFs(metas={"code-await-merge": {"step": "code-await-merge", "phase": "code"}})
    session = _launch(store, size=size, fs=fs)
    container = session.app._container
    real = container.reading_flow_service()
    container.reading_flow_service = lambda: _PresentsFlowService(
        real, "code-await-merge", "pr", detail=detail)
    return _open_hub(session, gate)


def _hub_gate_callout_artifacts(size):
    return _hub_gate_merge(size, callouts=True)


def _hub_gate_merge_missing_input(size):
    return _hub_gate_merge(size, detail=("pr", "in:report", "in:findings"))


def _hub_step_done_context(size):
    store = DemoStore(now=lambda: _at(30))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    pid = store.open_pass(item)
    spec = store.step("LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.set_step_pass(spec, pid)
    store.claim_ready("agent")
    store.set_report(spec, CONTEXT_SPEC_REPORT)
    store.complete_node(spec, "done")
    audit = store.step("LC-143.3.2", stage="audit", role="agent", item=item, previous=spec)
    store.set_step_pass(audit, pid)
    store.claim_ready("agent")
    session = _launch(store, size=size)
    container = session.app._container
    real = container.reading_flow_service()
    flow = _PresentsFlowService(real, "audit", None, owner="agent")
    StepInputs(store, flow, ItemOutputs(store, flow), now=lambda: _at(29)).freeze(store.get_node(audit))
    store.add_artifact(audit, "findings", CONTEXT_FINDINGS)
    store.add_artifact(audit, "reflection", CONTEXT_REFLECTION, internal=True)
    store.add_artifact(audit, "guidance-delivered", "git/commit-subjects\nstyle/hyphens", internal=True)
    store.set_report(audit, "Audit found one issue.")
    store.complete_node(audit, "done")
    container.reading_flow_service = lambda: flow
    return _open_hub(session, audit)


def _hub_step_done_context_reconstructed(size):
    store = DemoStore(now=lambda: _at(30))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    pid = store.open_pass(item)
    audit = store.step("LC-143.3.2", stage="audit", role="agent", item=item)
    store.set_step_pass(audit, pid)
    store.claim_ready("agent")
    store.add_artifact(audit, "findings", CONTEXT_FINDINGS)
    store.set_report(audit, "Audit found one issue.")
    store.complete_node(audit, "done")
    session = _launch(store, size=size)
    container = session.app._container
    flow = _PresentsFlowService(container.reading_flow_service(), "audit", None, owner="agent")
    container.reading_flow_service = lambda: flow
    return _open_hub(session, audit)


def _hub_escalation(size):
    store, item, fs = _escalated_step_store()
    return _open_hub(_launch(store, size=size, fs=fs), item)


SCRIPT_PARK_REASON = "check exited 1: 2 source files failed validation"


WRITE_CODE_PARK_PR = "https://github.com/kenmclennan/lightcycle/pull/143"


def _hub_write_code_parked_with_pr(size):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    pid = store.open_pass(item)
    store.set_pr(store.open_run(item, pid, "code"), WRITE_CODE_PARK_PR)
    step = store.step("LC-143.3.7", stage="write-code", role="agent", item=item)
    store.set_step_pass(step, pid)
    store.update_metadata(
        step, {"needs": "Which review comment wins", "reason": "two comments on the PR disagree"})
    route_to_human(store, step, "BLOCKED: Which review comment wins")
    session = _launch(store, size=size)
    container = session.app._container
    flow = _PresentsFlowService(
        container.reading_flow_service(), "write-code", None, detail=("outcome",), owner="agent")
    flow.phase_for = lambda node: "code"
    container.reading_flow_service = lambda: flow
    return _open_hub(session, step)


def _hub_script_parked(size):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.4", stage="check", role="agent", item=item)
    store.update_metadata(
        step, {"needs": "Fix the failing sources", "reason": SCRIPT_PARK_REASON})
    route_to_human(store, step, "BLOCKED: Fix the failing sources")
    session = _launch(store, size=size)
    container = session.app._container
    flow = _PresentsFlowService(
        container.reading_flow_service(), "check", None,
        detail=("outcome", "out:check-report"), owner="agent")
    container.reading_flow_service = lambda: flow
    return _open_hub(session, step)


def park_panel_agent_reason():
    return (
        "Merged-phase release refused: the worktree %s/workspace/projects/specs/.worktrees/REC-6-spec "
        "has uncommitted paths: .vscode/settings.json" % os.path.expanduser("~")
    )


PARK_PANEL_NEEDS = "Commit, push or discard the work named."


PARK_PANEL_TRIED = "git stash, git clean"


def _hub_park_panel_agent(size):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.7", stage="write-code", role="agent", item=item)
    store.update_metadata(
        step, {"needs": PARK_PANEL_NEEDS, "reason": park_panel_agent_reason()})
    route_to_human(store, step, "BLOCKED: " + PARK_PANEL_NEEDS)
    session = _launch(store, size=size)
    container = session.app._container
    flow = _PresentsFlowService(
        container.reading_flow_service(), "write-code", None, detail=("outcome", "report"), owner="agent")
    container.reading_flow_service = lambda: flow
    return _open_hub(session, step)


def _hub_park_panel_gate(size):
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step("LC-143.3.6", stage="code-await-merge", role="human", item=item)
    store.update_metadata(
        step,
        {"needs": PARK_PANEL_NEEDS, "reason": park_panel_agent_reason(),
         "tried": PARK_PANEL_TRIED},
    )
    return _open_hub(_launch(store, size=size), step)


def _hub_escalated_long_reason(size):
    store, item = _long_reason_store()
    return _open_hub(_launch(store, size=size), item)


def _hub_step_node(size):
    store, _scan, coding = _populated_store()
    return _open_hub(_launch(store, size=size), coding)


def _composite_title_store():
    store = DemoStore(now=lambda: _at(9))
    item = store.item(
        "LC-472.1", "Per-step cost attribution and historical backfill", workflow=WORKFLOW,
    )
    step = store.step(
        "LC-472.1.6",
        stage="code-await-merge", role="human", item=item)
    fs = FakeFs(metas={"code-await-merge": {"step": "code-await-merge", "display": "Review the PR"}})
    return store, step, fs


def _hub_step_composite_title(size):
    store, step, fs = _composite_title_store()
    return _open_hub(_launch(store, size=size, fs=fs), step)


def _hub_step_active_with_cost_store():
    store = DemoStore(now=lambda: _at(17))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.4", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([step], 300)
    seed_usage(store, step, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, step, 20, {})
    return store, step


def _hub_step_active_with_cost(size):
    store, step = _hub_step_active_with_cost_store()
    return _open_hub(_launch(store, size=size), step)


def _hub_step_done_with_cost_store():
    clock = {"now": _at(30)}
    store = DemoStore(now=lambda: clock["now"])
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.4", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    store.accrue_active_seconds([step], 600)
    seed_usage(store, step, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, step, 20, {})
    clock["now"] = _at(2)
    store.complete_node(step, "done")
    store._records[step]["closed_at"] = _at(2)
    return store, step


def _hub_step_done_with_cost(size):
    store, step = _hub_step_done_with_cost_store()
    return _open_hub(_launch(store, size=size), step)


def _hub_step_waiting_store():
    store = DemoStore(now=lambda: _at(12))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.6", stage="code-await-merge", role="human", item=item)
    return store, step


def _hub_step_waiting(size):
    store, step = _hub_step_waiting_store()
    return _open_hub(_launch(store, size=size), step)


def _hub_step_reclaimed_active_store():
    clock = {"now": _at(90)}
    store = DemoStore(now=lambda: clock["now"])
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.4", stage="write-code", role="agent", item=item)
    store.claim_ready("agent")
    clock["now"] = _at(70)
    store.reclaim(step)
    clock["now"] = _at(6)
    store.claim_ready("agent")
    return store, step


def _hub_step_reclaimed_active(size):
    store, step = _hub_step_reclaimed_active_store()
    return _open_hub(_launch(store, size=size), step)


def _detail_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.6", stage="code-await-merge", role="human", item=item)
    pid = store.open_pass(item)
    store.set_step_pass(step, pid)
    rid = store.open_run(item, pid, "code")
    store.set_branch(rid, "feat/LC-143-scan")
    store.set_pr(rid, "https://github.com/kenmclennan/lightcycle/pull/143")
    store.set_notes(step, "opened for review")
    return store, step


def _hub_detail(size):
    store, step = _detail_store()
    fs = FakeFs(metas={"code-await-merge": {"step": "code-await-merge", "phase": "code"}})
    return _open_hub(_launch(store, size=size, fs=fs), step)


def _hub_hierarchy_scrolled(size):
    store, item = _long_hierarchy_store()
    session = _open_hub(_launch(store, size=size), item, tab="workflow")
    for _ in range(30):
        session.press("down")
    session.pause()
    return session


def _hub_claude_unavailable(size):
    store, scan, _coding = _populated_store()
    return _open_hub(_launch(store, breaker_open=True, size=size), scan)


def _reworked_outputs_store():
    from tests.support.fake_fs import FakeFs

    store = DemoStore(now=lambda: _at(2))
    item = store.item("LC-45", "Lightcycle trend audit", project="lightcycle", workflow=WORKFLOW)
    first_pass = store.open_pass(item)
    spec_1 = store.step("LC-45.1", stage="spec-writer", role="agent", item=item)
    store.set_step_pass(spec_1, first_pass)
    store.add_artifact(spec_1, "spec", "lightcycle/LC-45-trend-audit.md")
    store.set_pr(store.open_run(item, first_pass, "spec"), "https://github.com/kenmclennan/lightcycle-specs/pull/61")
    second_pass = store.open_pass(item)
    spec_2 = store.step("LC-45.2", stage="spec-writer", role="agent", item=item)
    store.set_step_pass(spec_2, second_pass)
    store.add_artifact(spec_2, "spec", "lightcycle/LC-45-trend-audit-v2.md")
    store.set_pr(store.open_run(item, second_pass, "code"), "https://github.com/kenmclennan/lightcycle/pull/277")
    fs = FakeFs(metas={"spec-writer": {"model": "sonnet", "step": "spec-writer", "produces": {"spec": "optional"}}})
    return store, item, fs


def _hub_outputs_history(size):
    store, item, fs = _reworked_outputs_store()
    session = _open_hub(_launch(store, size=size, fs=fs), item, tab="outputs")
    session.press("space")
    session.pause()
    return session


def _hub_description_context(size):
    store = DemoStore(now=lambda: _at(2))
    backlog = store.item("LC-12", "Header grows without bound")
    item = store.item("LC-45", "Lightcycle trend audit", project="lightcycle", workflow=WORKFLOW)
    store.edit_node(item, description="Audit the closed items for recurring friction.")
    store.add_artifact(item, "repo", "kenmclennan/lightcycle")
    store.add_artifact(item, "resolves", backlog, internal=True)
    store.complete_node(item, "merged", disposition="completed", note="Shipped in lightcycle#277.")
    return _open_hub(_launch(store, size=size), item, tab="description")


def _hub_long_description(size):
    store, item = _long_description_store()
    return _open_hub(_launch(store, size=size), item, tab="description")


def _cost_human_step_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.6", stage="code-await-merge", role="human", item=item)
    return store, step


def _hub_cost_human(size):
    store, step = _cost_human_step_store()
    return _open_hub(_launch(store, size=size), step, tab="cost")


def _cost_step_recorded_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-143.3.4", stage="write-code", role="agent", item=item)
    seed_usage(store, step, 204_321, 2, 21_685_338, 555, 5.70, "list", None)
    seed_attribution(store, 
        step, 42, {"Read": ToolUsage(calls=12, bytes=4300), "Bash": ToolUsage(calls=3, bytes=512)},
    )
    return store, step


def _hub_cost_step_recorded(size):
    store, step = _cost_step_recorded_store()
    return _open_hub(_launch(store, size=size), step, tab="cost")


def _cost_step_not_recorded_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-447", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-447.4", stage="handle-feedback", role="agent", item=item)
    seed_attribution(store, step, 246, {})
    return store, step


def _hub_cost_step_not_recorded(size):
    store, step = _cost_step_not_recorded_store()
    return _open_hub(_launch(store, size=size), step, tab="cost")


def _cost_step_unpriced_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-522", SCAN_TITLE, workflow=WORKFLOW)
    step = store.step(
        "LC-522.4", stage="write-code", role="agent", item=item)
    seed_usage(store, step, 100, 20, 0, 0, 0.0, "unpriced", None)
    seed_attribution(store, step, 12, {})
    return store, step


def _hub_cost_step_unpriced(size):
    store, step = _cost_step_unpriced_store()
    return _open_hub(_launch(store, size=size), step, tab="cost")


def _cost_item_store():
    store = DemoStore(now=lambda: _at(6))
    item = store.item("LC-143.3", SCAN_TITLE, workflow=WORKFLOW)

    pass_1 = store.open_pass(item)
    spec = store.step("LC-143.3.1", stage="spec-writer", role="agent", item=item)
    store.set_step_pass(spec, pass_1)
    seed_usage(store, spec, 1000, 200, 0, 0, 2.91, "list", None)
    seed_attribution(store, spec, 20, {})
    cleanup = store.step("LC-143.3.7", stage="cleanup", role="agent", item=item)
    store.set_step_pass(cleanup, pass_1)
    seed_usage(store, cleanup, 100, 20, 0, 0, 0.17, "derived", None)
    seed_attribution(store, cleanup, 3, {})
    review = store.step("LC-143.3.8", stage="review-code", role="agent", item=item)
    store.set_step_pass(review, pass_1)
    seed_attribution(store, review, 60, {})
    unpriced = store.step("LC-143.3.10", stage="review-code", role="agent", item=item)
    store.set_step_pass(unpriced, pass_1)
    seed_usage(store, unpriced, 50, 10, 0, 0, 0.0, "unpriced", None)
    seed_attribution(store, unpriced, 8, {})
    gate = store.step(
        "LC-143.3.6", stage="code-await-merge", role="human", item=item)
    store.set_step_pass(gate, pass_1)
    store.complete_node(gate, "merged")
    store.close_pass(pass_1)

    pass_2 = store.open_pass(item)
    rework = store.step("LC-143.3.9", stage="write-code", role="agent", item=item)
    store.set_step_pass(rework, pass_2)
    seed_usage(store, rework, 500, 100, 0, 0, 0.5, "list", None)
    seed_attribution(store, rework, 5, {})

    return store, item


def _hub_cost_item(size):
    store, item = _cost_item_store()
    return _open_hub(_launch(store, size=size), item, tab="cost")



SCREENS = {
    "priority-list#normal": _priority_normal,
    "priority-list#empty": _priority_empty,
    "priority-list#claude-unavailable": _priority_claude_unavailable,
    "priority-list#stacked": _priority_stacked,
    "priority-list#cost": _priority_cost,
    "priority-list#cost-not-recorded": _priority_cost_not_recorded,
    "priority-list#pool-holding": _priority_pool_holding,
    "priority-list#pool-draining": _priority_pool_draining,
    "priority-list#github-budget": _priority_github_budget,
    "priority-list#github-budget-low": _priority_github_budget_low,
    "priority-list#github-budget-close": _priority_github_budget_close,
    "priority-list#config-changed": _priority_config_changed,
    "priority-list#engine-active": _priority_engine_active,
    "priority-list#run-count": _priority_run_count,
    "backlog#normal": _backlog_normal,
    "backlog#empty": _backlog_empty,
    "backlog#empty-filtered": _backlog_empty_filtered,
    "pool#stop-prompt": _pool_stop_prompt,
    "pool#quit-prompt": _pool_quit_prompt,
    "pool#stop-prompt-no-workers": _pool_stop_prompt_no_workers,
    "backlog#picker-open": _backlog_picker_open,
    "backlog#search-focused": _backlog_search_focused,
    "backlog#picker-long-label": _backlog_picker_long_label,
    "backlog#long-project-filter": _backlog_long_project_filter,
    "backlog#text-filter": _backlog_text_filter,
    "backlog#text-and-project-filter": _backlog_text_and_project_filter,
    "backlog#claude-unavailable": _backlog_claude_unavailable,
    "backlog#stacked": _backlog_stacked,
    "backlog#filter-wrapped": _backlog_filter_wrapped,
    "done#normal": _done_normal,
    "done#search-focused": _done_search_focused,
    "done#empty": _done_empty,
    "done#loading": _done_loading,
    "done#empty-filtered": _done_empty_filtered,
    "done#stacked": _done_stacked,
    "done#with-cost": _done_with_cost,
    "done#day-picker": _done_day_picker,
    "done#day-filtered": _done_day_filtered,
    "done#filter-wrapped": _done_filter_wrapped,
    "done#automations": _done_automations,
    "report#with-automation": _report_with_automation,
    "report#today": _report_today,
"report#by-project": _report_by_project,
    "report#day-picker": _report_day_picker,
    "report#historical-day": _report_historical_day,
    "report#stacked": _report_stacked,
    "report#with-summary": _report_with_summary,
    "report#stacked-with-summary": _report_stacked_with_summary,
    "hub#workflow": _hub_hierarchy,
    "hub#workflow-engine-active": _hub_workflow_engine_active,
    "hub#workflow-stacked": _hub_hierarchy_stacked,
    "hub#workflow-cost": _hub_hierarchy_cost,
    "hub#workflow-human-square": _hub_hierarchy_human_square,
    "hub#workflow-time": _hub_hierarchy_time,
    "hub#workflow-callouts": _hub_hierarchy_callouts,
    "hub#workflow-parked-ran": _hub_hierarchy_parked_ran,
    "hub#workflow-stacked-time": _hub_hierarchy_stacked_time,
    "hub#active-log": _hub_active_log,
    "hub#log-finished": _hub_log_finished,
    "hub#log-earlier-not-loaded": _hub_log_earlier_not_loaded,
    "hub#outputs": _hub_outputs,
    "hub#outputs-stacked": _hub_outputs_stacked,
    "hub#outputs-history": _hub_outputs_history,
    "hub#description-context": _hub_description_context,
    "doctor-report": _doctor_report_view,
    "artifact-viewer#text": _artifact_viewer_text,
    "artifact-viewer#list": _artifact_viewer_list,
    "artifact-viewer#url-toast": _artifact_viewer_url_toast,
    "artifact-viewer#filepath-toast": _artifact_viewer_filepath_toast,
    "hub#done-item": _hub_done_item,
    "hub#done-item-flow-fallback": _hub_done_item_flow_fallback,
    "hub#done-item-flow-unreadable": _hub_done_item_flow_unreadable,
    "hub#blocked-dependency": _hub_blocked_dependency,
    "hub#no-workflow": _hub_no_workflow,
    "hub#running-with-dependency": _hub_running_with_dependency,
    "hub#gate": _hub_gate,
    "hub#gate-presents-pr": _hub_gate_presents_pr,
    "hub#gate-presents-description": _hub_gate_presents_description,
    "hub#gate-presents-findings": _hub_gate_presents_findings,
    "hub#gate-declares-findings-detail": _hub_gate_declares_findings_detail,
    "hub#gate-merge": _hub_gate_merge,
    "hub#gate-callout-artifacts": _hub_gate_callout_artifacts,
    "hub#gate-merge-missing-input": _hub_gate_merge_missing_input,
    "hub#step-done-context": _hub_step_done_context,
    "hub#step-done-context-reconstructed": _hub_step_done_context_reconstructed,
    "hub#escalation": _hub_escalation,
    "hub#script-parked": _hub_script_parked,
    "hub#write-code-parked-with-pr": _hub_write_code_parked_with_pr,
    "hub#park-panel-agent": _hub_park_panel_agent,
    "hub#park-panel-gate": _hub_park_panel_gate,
    "hub#escalated-long-reason": _hub_escalated_long_reason,
    "hub#step-node": _hub_step_node,
    "hub#step-composite-title": _hub_step_composite_title,
    "hub#step-active-with-cost": _hub_step_active_with_cost,
    "hub#step-done-with-cost": _hub_step_done_with_cost,
    "hub#step-waiting": _hub_step_waiting,
    "hub#step-reclaimed-active": _hub_step_reclaimed_active,
    "hub#detail": _hub_detail,
    "hub#workflow-scrolled": _hub_hierarchy_scrolled,
    "hub#claude-unavailable": _hub_claude_unavailable,
    "hub#long-description": _hub_long_description,
    "hub#cost-human": _hub_cost_human,
    "hub#cost-step-recorded": _hub_cost_step_recorded,
    "hub#cost-step-not-recorded": _hub_cost_step_not_recorded,
    "hub#cost-step-unpriced": _hub_cost_step_unpriced,
    "hub#cost-item": _hub_cost_item,
}


def _plain_row(strip):
    return "".join(segment.text for segment in strip).rstrip()


def _coloured_row(strip):
    out = []
    for segment in strip:
        fg = segment.style.color if segment.style else None
        bg = segment.style.bgcolor if segment.style else None
        codes = []
        if fg is not None:
            rgb = fg.get_truecolor()
            codes.append("38;2;%d;%d;%d" % (rgb.red, rgb.green, rgb.blue))
        if bg is not None:
            rgb = bg.get_truecolor()
            codes.append("48;2;%d;%d;%d" % (rgb.red, rgb.green, rgb.blue))
        if codes:
            out.append("\x1b[%sm%s\x1b[0m" % (";".join(codes), segment.text))
        else:
            out.append(segment.text)
    return "".join(out).rstrip()


UNRENDERABLE = {}


@dataclass(frozen=True)
class Capture:
    strips: list
    virtual_height: int
    viewport_height: int


@functools.lru_cache(maxsize=None)
def _capture(state, size):
    session = SCREENS[state](size)
    try:
        return session.run(
            lambda: Capture(
                strips=session.app.screen._compositor.render_strips(),
                virtual_height=session.app.screen.virtual_size.height,
                viewport_height=session.app.screen.size.height,
            )
        )
    finally:
        release = getattr(session, "release_blocked_load", None)
        if release is not None:
            release()
        session.close()


def capture(state, size=DEFAULT_SIZE):
    if state in UNRENDERABLE:
        raise KeyError("%s cannot be rendered yet: %s" % (state, UNRENDERABLE[state]))
    if state not in SCREENS:
        raise KeyError(
            "unknown state %r; known states: %s" % (state, ", ".join(sorted(SCREENS)))
        )
    return _capture(state, tuple(size))


def render(state, size=DEFAULT_SIZE, colour=False):
    row = _coloured_row if colour else _plain_row
    return "\n".join(row(strip) for strip in capture(state, size).strips)


def _parse_size(text):
    width, _, height = text.partition("x")
    return int(width), int(height)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tests/render.sh")
    parser.add_argument("state", nargs="?")
    parser.add_argument("--size", default="%dx%d" % DEFAULT_SIZE)
    parser.add_argument("--colour", action="store_true")
    args = parser.parse_args(argv)

    if not args.state:
        print("states this codebase can render:")
        for name in sorted(SCREENS):
            print("  %s" % name)
        print("\nstates the design names that this codebase cannot render yet:")
        for name in sorted(UNRENDERABLE):
            print("  %s - %s" % (name, UNRENDERABLE[name]))
        print("\nrender one with: bash tests/render.sh <state> [--size 100x30] [--colour]")
        return 0

    if args.state in UNRENDERABLE:
        print("%s cannot be rendered yet: %s" % (args.state, UNRENDERABLE[args.state]),
              file=sys.stderr)
        return 2

    if args.state not in SCREENS:
        print("unknown state %r" % args.state, file=sys.stderr)
        print("known states: %s" % ", ".join(sorted(SCREENS)), file=sys.stderr)
        return 2

    print(render(args.state, _parse_size(args.size), colour=args.colour))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
