import unittest

from lightcycle.domain.pool import CheckCancel, cancelled_check, check_label, ci_outcome, failing_checks, judged_checks, running_check_under_ceiling, timed_out_check, unfinished_runs
from lightcycle.ports.github import CheckAnnotation, CheckRun, WorkflowRun


def _run(name="build", status="completed", conclusion="success", started_at=0.0, completed_at=0.0):
    return CheckRun(
        name=name, status=status, conclusion=conclusion, started_at=started_at,
        completed_at=completed_at)


def _running(name, started_at):
    return _run(name=name, status="in_progress", conclusion=None, started_at=started_at)


_TIME_LIMIT = CheckAnnotation(
    "failure", ".github", "The job has exceeded the maximum execution time of 30m0s")
_CANCELED = CheckAnnotation("failure", ".github", "The operation was canceled.")
_SUPERSEDED = CheckAnnotation(
    "failure", ".github",
    "Canceling since a higher priority waiting request for app-refs/pull/1715/merge exists")


def _cancelled(*annotations, name="build", conclusion="cancelled"):
    return CheckRun(
        name=name, status="completed", conclusion=conclusion, annotations=annotations)


class TestCancelledWithAnnotations(unittest.TestCase):
    def test_a_cancel_at_the_job_time_limit_is_failure(self):
        checks = (_cancelled(_TIME_LIMIT, _CANCELED),)

        self.assertEqual(ci_outcome(checks), "failure")
        self.assertEqual(failing_checks(checks), checks)

    def test_a_cancel_after_a_failure_on_a_repository_file_is_failure(self):
        checks = (_cancelled(CheckAnnotation("failure", "tests/app.test.ts", "")),)

        self.assertEqual(ci_outcome(checks), "failure")
        self.assertEqual(failing_checks(checks), checks)

    def test_a_superseded_cancel_is_cancelled(self):
        checks = (_cancelled(_SUPERSEDED, _CANCELED),)

        self.assertEqual(ci_outcome(checks), "cancelled")
        self.assertEqual(failing_checks(checks), ())

    def test_a_warning_on_a_repository_file_does_not_fail_a_cancel(self):
        checks = (_cancelled(CheckAnnotation("warning", "tests/app.test.ts", "")),)

        self.assertEqual(ci_outcome(checks), "cancelled")

    def test_annotations_on_a_passing_check_do_not_fail_it(self):
        checks = (_cancelled(
            CheckAnnotation("failure", "tests/app.test.ts", ""), conclusion="success"),)

        self.assertEqual(ci_outcome(checks), "success")

    def test_only_the_failed_cancel_is_named_beside_a_superseded_one(self):
        timed = _cancelled(_TIME_LIMIT, name="app")
        checks = (_cancelled(_SUPERSEDED, name="lint"), timed)

        self.assertEqual(ci_outcome(checks), "failure")
        self.assertEqual(failing_checks(checks), (timed,))

    def test_a_time_limit_cancel_waits_for_a_running_check_under_the_ceiling(self):
        checks = (_cancelled(_TIME_LIMIT), _running("test", 1000.0))

        self.assertEqual(ci_outcome(checks, now=1100.0, ceiling=3600), "pending")

    def test_annotations_give_no_cancel_reason_unless_the_check_was_cancelled(self):
        annotations = (_TIME_LIMIT, CheckAnnotation("failure", "tests/app.test.ts", ""))

        for conclusion in ("failure", "success"):
            with self.subTest(conclusion=conclusion):
                cancel = CheckCancel(conclusion, annotations)

                self.assertFalse(cancel.is_failure)
                self.assertEqual(cancel.reason, "")


class TestCiOutcome(unittest.TestCase):
    def test_in_progress_with_success_and_completed_at_is_success(self):
        checks = (_run(status="in_progress", conclusion="success", completed_at=100.0),)
        self.assertEqual(ci_outcome(checks), "success")

    def test_in_progress_with_failure_and_completed_at_is_failure(self):
        checks = (_run(status="in_progress", conclusion="failure", completed_at=100.0),)
        self.assertEqual(ci_outcome(checks), "failure")

    def test_in_progress_with_conclusion_but_no_completed_at_stays_pending(self):
        checks = (_run(status="in_progress", conclusion="success"),)
        self.assertEqual(ci_outcome(checks), "pending")

    def test_completed_with_no_conclusion_stays_pending(self):
        checks = (_run(status="completed", conclusion=None, completed_at=100.0),)
        self.assertEqual(ci_outcome(checks), "pending")

    def test_a_concluded_in_progress_check_does_not_time_out(self):
        checks = (_run(
            status="in_progress", conclusion="success", started_at=1.0, completed_at=100.0),)
        self.assertEqual(ci_outcome(checks, now=99999.0, ceiling=3600, since=1.0), "success")

    def test_all_completed_success_is_success(self):
        checks = (_run(conclusion="success"), _run(name="test", conclusion="success"))
        self.assertEqual(ci_outcome(checks), "success")

    def test_one_still_in_progress_is_pending(self):
        checks = (_run(conclusion="success"), _run(name="test", status="in_progress", conclusion=None))
        self.assertEqual(ci_outcome(checks), "pending")

    def test_one_failure_among_passing_is_failure(self):
        checks = (_run(conclusion="success"), _run(name="test", conclusion="failure"))
        self.assertEqual(ci_outcome(checks), "failure")

    def test_a_failed_check_beside_a_queued_one_is_failure(self):
        checks = (_run(conclusion="failure"), _run(name="test", status="queued", conclusion=None))
        self.assertEqual(ci_outcome(checks), "failure")

    def test_a_failed_check_beside_one_past_the_ceiling_is_failure_naming_the_failed_one(self):
        failed = _run(name="lint", conclusion="failure")
        checks = (failed, _running("test", 1.0))
        self.assertEqual(ci_outcome(checks, now=99999.0, ceiling=3600, since=1.0), "failure")
        self.assertEqual(failing_checks(checks), (failed,))

    def test_a_passing_check_beside_a_queued_one_is_pending(self):
        checks = (_run(conclusion="success"), _run(name="test", status="queued", conclusion=None))
        self.assertEqual(ci_outcome(checks), "pending")

    def test_a_cancelled_check_alone_is_cancelled(self):
        checks = (_run(conclusion="cancelled"),)
        self.assertEqual(ci_outcome(checks), "cancelled")

    def test_a_cancelled_check_beside_a_real_failure_is_failure(self):
        checks = (_run(conclusion="cancelled"), _run(name="test", conclusion="failure"))
        self.assertEqual(ci_outcome(checks), "failure")

    def test_a_cancelled_check_beside_passes_is_cancelled_not_success(self):
        checks = (_run(conclusion="success"), _run(name="lint", conclusion="cancelled"))
        self.assertEqual(ci_outcome(checks), "cancelled")

    def test_a_cancelled_check_beside_a_running_one_stays_pending(self):
        checks = (_run(conclusion="cancelled"), _run(name="test", status="in_progress", conclusion=None))
        self.assertEqual(ci_outcome(checks), "pending")

    def test_skipped_and_neutral_are_not_failing(self):
        checks = (
            _run(conclusion="success"),
            _run(name="lint", conclusion="skipped"),
            _run(name="docs", conclusion="neutral"),
        )
        self.assertEqual(ci_outcome(checks), "success")


class TestFailingChecks(unittest.TestCase):
    def test_names_every_failing_check(self):
        checks = (
            _run(name="lint", conclusion="failure"),
            _run(conclusion="success"),
            _run(name="test", conclusion="failure"),
        )
        self.assertEqual([c.name for c in failing_checks(checks)], ["lint", "test"])

    def test_a_cancelled_check_is_not_failing(self):
        self.assertEqual(failing_checks((_run(conclusion="cancelled"),)), ())

    def test_a_cancelled_check_beside_a_real_failure_names_the_failure(self):
        checks = (_run(conclusion="cancelled"), _run(name="test", conclusion="failure"))
        self.assertEqual([c.name for c in failing_checks(checks)], ["test"])

    def test_cancelled_check_names_the_cancelled_one(self):
        checks = (_run(conclusion="success"), _run(name="lint", conclusion="cancelled"))
        self.assertEqual(cancelled_check(checks).name, "lint")

    def test_empty_when_nothing_is_failing(self):
        checks = (_run(conclusion="success"), _run(name="lint", conclusion="skipped"))
        self.assertEqual(failing_checks(checks), ())


_REQUIRED = frozenset({"build", "test"})


def _outcome(checks, required=_REQUIRED):
    return ci_outcome(checks, required, 10000.0, 3600)


class TestRequiredAndCeiling(unittest.TestCase):
    def test_non_required_check_in_progress_is_not_judged(self):
        checks = (_run("build"), _run("test"), _running("codacy", 1000.0))
        self.assertEqual(_outcome(checks), "success")

    def test_required_check_in_progress_under_ceiling_is_pending(self):
        checks = (_running("build", 9000.0), _run("test"), _run("codacy"))
        self.assertEqual(_outcome(checks), "pending")

    def test_required_check_exactly_at_ceiling_is_pending(self):
        self.assertEqual(_outcome((_running("build", 6400.0),)), "pending")

    def test_required_check_over_ceiling_is_timeout(self):
        checks = (_running("build", 6399.0),)
        self.assertEqual(_outcome(checks), "timeout")
        self.assertEqual(timed_out_check(checks, 10000.0, 3600).name, "build")

    def test_queued_check_past_the_ceiling_is_pending_while_a_runner_is_busy(self):
        checks = (_run(name="build", status="queued", conclusion=None, started_at=6399.0),)
        self.assertEqual(_outcome(checks), "pending")
        self.assertIsNone(timed_out_check(checks, 10000.0, 3600))

    def test_running_check_that_left_a_long_queue_is_pending_until_its_own_ceiling(self):
        checks = (_run(name="build", status="in_progress", conclusion=None, started_at=10000.0 - 1200.0),)
        self.assertEqual(_outcome(checks), "pending")
        self.assertIsNone(timed_out_check(checks, 10000.0, 3600))

    def test_queued_check_past_six_times_the_ceiling_is_timeout(self):
        checks = (_run(name="build", status="queued", conclusion=None, started_at=1.0),)
        self.assertEqual(timed_out_check(checks, 3600.0 * 6 + 2, 3600).name, "build")
        self.assertIsNone(timed_out_check(checks, 3600.0 * 6, 3600))

    def test_no_required_set_judges_all_so_a_hung_check_times_out(self):
        self.assertEqual(_outcome((_running("codacy", 1000.0),), required=None), "timeout")

    def test_nothing_matching_the_set_is_pending_on_the_absent_checks(self):
        self.assertEqual(_outcome((_run("codacy"),), required=frozenset({"build"})), "pending")

    def test_one_of_two_required_reported_is_pending(self):
        self.assertEqual(ci_outcome((_run("a"),), frozenset({"a", "b"}), 10000.0, 3600, 10000.0), "pending")

    def test_both_required_reported_green_is_success(self):
        self.assertEqual(ci_outcome((_run("a"), _run("b")), frozenset({"a", "b"}), 10000.0, 3600, 10000.0), "success")

    def test_absent_required_past_the_ceiling_is_timeout_naming_it(self):
        checks = (_run("b"),)
        required = frozenset({"a", "b"})
        self.assertEqual(ci_outcome(checks, required, 10000.0, 3600, 6399.0), "timeout")
        self.assertEqual(timed_out_check(judged_checks(checks, required, 6399.0), 10000.0, 3600).name, "a")

    def test_required_failure_with_others_in_progress_is_failure(self):
        checks = (_run("build", conclusion="failure"), _run("test"), _running("codacy", 9900.0))
        self.assertEqual(_outcome(checks), "failure")

    def test_running_required_check_under_the_ceiling_defers_a_failure(self):
        checks = (_run("build", conclusion="failure"), _running("test", 9900.0))
        self.assertEqual(_outcome(checks), "pending")

    def test_a_failure_beside_a_running_check_exactly_at_the_ceiling_is_pending(self):
        checks = (_run("build", conclusion="failure"), _running("test", 6400.0))
        self.assertEqual(_outcome(checks), "pending")

    def test_a_failure_beside_a_running_check_one_second_past_the_ceiling_is_failure(self):
        checks = (_run("build", conclusion="failure"), _running("test", 6399.0))
        self.assertEqual(_outcome(checks), "failure")

    def test_a_failure_is_not_deferred_by_a_check_that_has_not_started(self):
        for status in ("queued", "waiting", "pending", "requested"):
            with self.subTest(status=status):
                waiting = _run("test", status=status, conclusion=None, started_at=9999.0)

                self.assertEqual(_outcome((_run("build", conclusion="failure"), waiting)), "failure")
                self.assertEqual(_outcome((_run("build"), waiting)), "pending")

        self.assertEqual(
            ci_outcome((_run("build", conclusion="failure"),), _REQUIRED, 10000.0, 3600, 9999.0), "failure")
        self.assertEqual(ci_outcome((_run("build"),), _REQUIRED, 10000.0, 3600, 9999.0), "pending")

    def test_a_failure_is_not_deferred_when_the_running_check_has_no_measurable_wait(self):
        failed = _run("build", conclusion="failure")

        self.assertEqual(ci_outcome((failed, _running("test", 9900.0)), _REQUIRED, 10000.0, None), "failure")
        self.assertEqual(ci_outcome((failed, _running("test", 0.0)), _REQUIRED, 10000.0, 3600, 0.0), "failure")
        self.assertEqual(ci_outcome((failed, _running("test", 0.0)), _REQUIRED, 10000.0, 3600, 9000.0), "pending")

    def test_running_check_under_ceiling_names_the_running_check(self):
        queued = _run("lint", status="queued", conclusion=None, started_at=9900.0)
        running = _running("test", 9900.0)

        self.assertEqual(running_check_under_ceiling((queued, running), 10000.0, 3600), running)

    def test_running_check_under_ceiling_is_none_past_the_ceiling(self):
        self.assertIsNone(running_check_under_ceiling((_running("test", 6399.0),), 10000.0, 3600))

    def test_failing_non_required_check_is_not_judged(self):
        checks = (_run("build"), _run("test"), _run("codacy", conclusion="failure"))
        self.assertEqual(_outcome(checks), "success")

    def test_unknown_start_never_times_out(self):
        self.assertIsNone(timed_out_check((_running("build", 0.0),), 10000.0, 3600))

    def test_no_ceiling_disables_timeout(self):
        self.assertIsNone(timed_out_check((_running("build", 1.0),), 10000.0, None))

    def test_judged_checks_with_no_set_is_everything(self):
        checks = (_run("build"), _run("codacy"))
        self.assertEqual(judged_checks(checks, None), checks)


def _empty(elapsed, runs=0, expected=("ci.yml",), now=10000.0, since=None):
    since = now - elapsed if since is None else since
    return ci_outcome(
        (), None, now, 3600, since, runs=runs, expected=expected, start_window=600, quiet_wait=60)


class TestEmptyCheckSet(unittest.TestCase):
    def test_a_fresh_head_with_no_runs_read_is_pending_not_success(self):
        self.assertEqual(ci_outcome((), None, 10000.0, 3600, 9999.0), "pending")

    def test_unread_runs_are_pending_whatever_the_elapsed_time(self):
        self.assertEqual(_empty(700, runs=None), "pending")

    def test_unclassified_expectation_is_pending(self):
        self.assertEqual(_empty(5000, expected=None), "pending")

    def test_unknown_since_is_pending(self):
        self.assertEqual(_empty(0, since=0.0), "pending")

    def test_expected_workflow_inside_the_start_window_is_pending(self):
        self.assertEqual(_empty(1), "pending")

    def test_exactly_on_the_start_window_is_pending(self):
        self.assertEqual(_empty(600), "pending")

    def test_past_the_start_window_with_an_expected_workflow_is_stalled(self):
        self.assertEqual(_empty(601), "stalled")

    def test_no_expected_workflow_exactly_on_the_quiet_wait_is_pending(self):
        self.assertEqual(_empty(60, expected=()), "pending")

    def test_no_expected_workflow_past_the_quiet_wait_is_success(self):
        self.assertEqual(_empty(61, expected=()), "success")

    def test_a_listed_run_exactly_on_the_ceiling_is_pending(self):
        self.assertEqual(_empty(3600, runs=1), "pending")

    def test_a_listed_run_past_the_ceiling_is_timeout(self):
        self.assertEqual(_empty(3601, runs=1), "timeout")

    def test_a_listed_run_is_never_stalled_or_success(self):
        for elapsed in (1, 601, 3000):
            self.assertEqual(_empty(elapsed, runs=1), "pending")
            self.assertEqual(_empty(elapsed, runs=1, expected=()), "pending")


class TestEveryNonCompletedStatusTimesOut(unittest.TestCase):
    def test_queued_past_six_times_the_ceiling_from_started_at_is_timeout(self):
        checks = (_run("build", status="queued", conclusion=None, started_at=1.0),)
        self.assertEqual(ci_outcome(checks, _REQUIRED, 21602.0, 3600), "timeout")
        self.assertEqual(timed_out_check(checks, 21602.0, 3600).name, "build")

    def test_queued_exactly_on_six_times_the_ceiling_is_pending(self):
        checks = (_run("build", status="queued", conclusion=None, started_at=1.0),)
        self.assertEqual(ci_outcome(checks, _REQUIRED, 21601.0, 3600), "pending")

    def test_other_statuses_time_out_like_in_progress(self):
        for status in ("waiting", "pending", "requested"):
            checks = (_run("build", status=status, conclusion=None, started_at=6399.0),)
            self.assertEqual(_outcome(checks), "timeout", status)

    def test_unknown_start_times_out_from_since(self):
        checks = (_run("build", status="queued", conclusion=None),)
        self.assertEqual(ci_outcome(checks, None, 30000.0, 3600, 8398.0), "timeout")
        self.assertEqual(ci_outcome(checks, None, 30000.0, 3600, 8400.0), "pending")
        self.assertEqual(ci_outcome(checks, None, 30000.0, 3600, 0.0), "pending")

    def test_a_completed_check_never_times_out(self):
        self.assertIsNone(timed_out_check((_run("build", started_at=1.0),), 10000.0, 3600))


class TestCheckLabel(unittest.TestCase):
    def test_label_joins_workflow_and_job(self):
        self.assertEqual(check_label(CheckRun(name="job", status="queued", conclusion=None, workflow="wf")), "wf / job")

    def test_label_is_the_bare_name_without_a_workflow(self):
        self.assertEqual(check_label(CheckRun(name="job", status="queued", conclusion=None)), "job")

    def test_required_matching_ignores_workflow(self):
        checks = (
            CheckRun(name="test (3.13)", status="completed", conclusion="success", workflow="a"),
            CheckRun(name="test (3.13)", status="queued", conclusion=None, workflow="b"),
        )
        self.assertEqual(judged_checks(checks, frozenset({"test (3.13)"})), checks)


class TestAwakeTime(unittest.TestCase):
    def test_ceiling_counts_awake_time(self):
        checks = (_running("build", 1000.0),)

        self.assertEqual(ci_outcome(checks, None, 5000.0, 3600), "timeout")
        self.assertEqual(
            ci_outcome(checks, None, 5000.0, 3600, sleeps=((1000.0, 4990.0),)), "pending")
        self.assertIsNone(timed_out_check(checks, 5000.0, 3600, sleeps=((1000.0, 4990.0),)))

    def test_the_wait_after_a_failure_counts_awake_time(self):
        checks = (_run("build", conclusion="failure"), _running("test", 1000.0))

        self.assertEqual(ci_outcome(checks, None, 10000.0, 3600), "failure")
        self.assertEqual(ci_outcome(checks, None, 10000.0, 3600, sleeps=((1000.0, 9000.0),)), "pending")

    def test_start_window_counts_awake_time(self):
        kwargs = dict(since=1000.0, runs=0, expected=("ci.yml",), start_window=600)

        self.assertEqual(ci_outcome((), now=5000.0, **kwargs), "stalled")
        self.assertEqual(
            ci_outcome((), now=5000.0, sleeps=((1000.0, 4990.0),), **kwargs), "pending")

    def test_no_workflows_wait_counts_awake_time(self):
        kwargs = dict(since=1000.0, runs=0, expected=(), quiet_wait=60)

        self.assertEqual(ci_outcome((), now=5000.0, **kwargs), "success")
        self.assertEqual(
            ci_outcome((), now=5000.0, sleeps=((1000.0, 4990.0),), **kwargs), "pending")


class TestUnfinishedRuns(unittest.TestCase):
    def test_keeps_every_status_but_completed(self):
        statuses = ("queued", "pending", "waiting", "requested", "in_progress", "", "completed")
        runs = tuple(WorkflowRun("w%d" % i, "w%d.yml" % i, status) for i, status in enumerate(statuses))

        self.assertEqual(unfinished_runs(runs), runs[:-1])

    def test_no_runs_is_empty(self):
        self.assertEqual(unfinished_runs(()), ())
