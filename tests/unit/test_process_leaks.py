from tests.support import process_leaks as pl
from tests.support.process_leaks import KillPlan, Row

MARK = "lc-run-abc"


def test_survivors_are_the_marked_processes_and_groups():
    rows = [
        Row(1, 0, 1, "/sbin/launchd"),
        Row(100, 1, 50, "pytest %s" % MARK),
        Row(200, 1, 300, "/bin/sh /tmp/%s/stubborn.sh" % MARK),
        Row(201, 200, 300, "sleep 300"),
        Row(400, 1, 400, "unrelated"),
    ]

    survivors, plan = pl.select_survivors(rows, MARK, 100)

    assert survivors == [rows[2], rows[3]]
    assert plan == KillPlan([200, 201], [300])


def test_a_marked_process_in_the_controllers_group_selects_only_itself():
    rows = [
        Row(100, 1, 50, "pytest"),
        Row(200, 1, 50, "child %s" % MARK),
        Row(300, 1, 50, "mate"),
    ]

    survivors, plan = pl.select_survivors(rows, MARK, 100)

    assert survivors == [rows[1]]
    assert plan == KillPlan([200], [])


def test_the_controllers_ancestors_and_their_groups_are_never_selected():
    rows = [
        Row(100, 90, 50, "pytest %s" % MARK),
        Row(90, 80, 70, "worker %s" % MARK),
        Row(80, 1, 70, "agent %s" % MARK),
        Row(85, 1, 70, "mate"),
        Row(95, 2, 70, "marked %s" % MARK),
    ]

    survivors, plan = pl.select_survivors(rows, MARK, 100)

    assert survivors == [rows[4]]
    assert plan == KillPlan([95], [])


def test_a_scan_that_cannot_read_is_a_failure_not_a_clean_run():
    outcome = pl.sweep(lambda: None, MARK, 1)

    assert outcome.failed
    assert "scanned" in outcome.lines[0]


def test_the_sweep_polls_until_clear_and_reports_what_remains():
    row = Row(200, 1, 300, "x %s" % MARK)
    scans = iter([[row], []])
    clean = pl.sweep(lambda: next(scans), MARK, 1, clock=lambda: 0.0, sleep=lambda s: None)
    ticks = iter(range(0, 100, 4))
    stuck = pl.sweep(lambda: [row], MARK, 1, clock=lambda: float(next(ticks)), sleep=lambda s: None)

    assert not clean.failed
    assert stuck.failed
    assert "pid 200" in stuck.lines[0]
    assert stuck.plan == KillPlan([200], [300])


def test_ps_output_is_parsed_into_rows():
    text = "    1     0     1 /sbin/launchd\n  333     1   333 /Applications/My App/x --a LC=1\nbad line\n"

    assert pl.parse_ps(text) == [
        Row(1, 0, 1, "/sbin/launchd"),
        Row(333, 1, 333, "/Applications/My App/x --a LC=1"),
    ]


def test_workers_never_sweep():
    assert pl.should_sweep({}) is True
    assert pl.should_sweep({"PYTEST_XDIST_WORKER": "gw0"}) is False


def test_the_settle_time_defaults_and_can_be_overridden_by_the_environment():
    assert pl.settle_seconds({}) == pl.SETTLE_SECONDS
    assert pl.settle_seconds({pl.SETTLE_ENV: "0.5"}) == 0.5


def test_the_sweep_gives_up_once_the_given_settle_time_has_passed():
    row = Row(200, 1, 300, "x %s" % MARK)
    ticks = iter([0.0, 0.4, 0.6])
    sleeps = []

    outcome = pl.sweep(
        lambda: [row], MARK, 1, clock=lambda: next(ticks), sleep=sleeps.append, settle=0.5)

    assert outcome.failed
    assert len(sleeps) == 1
