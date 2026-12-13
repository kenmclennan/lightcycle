import os
import shutil
import tempfile
import uuid
from pathlib import Path

os.environ["TEXTUAL_ANIMATIONS"] = "none"

import pytest
import textual
import textual._wait

from lightcycle.adapters import upgrade as upgrade_adapter
from tests.support import hermetic_env, process_leaks


def _shorten_idle_wait(wait_module):
    shortened = {"SLEEP_GRANULARITY": 0.002, "SLEEP_IDLE": 0.0001}
    missing = [name for name in shortened if not hasattr(wait_module, name)]
    if missing:
        raise RuntimeError(
            "textual %s has no textual._wait.%s, so the test session cannot shorten its idle wait"
            % (textual.__version__, ", textual._wait.".join(missing))
        )
    for name, seconds in shortened.items():
        setattr(wait_module, name, seconds)


_shorten_idle_wait(textual._wait)

upgrade_adapter._REMOTE_INIT_URL = (Path(__file__).parent / "support" / "remote_version.txt").as_uri()

_LIVE_HOME = os.path.realpath(os.path.join(hermetic_env.REAL_HOME, ".lightcycle"))


_WORKER_ENV = ("LC_WORKER", "LC_SPAWNID", "LC_ROLE")

_made_homes = []


def _remove_made_homes():
    while _made_homes:
        shutil.rmtree(_made_homes.pop(), ignore_errors=True)


def _fresh_test_home():
    hermetic_env.apply()
    _remove_made_homes()
    home = tempfile.mkdtemp(prefix="lc-test-home-")
    _made_homes.append(home)
    if os.path.realpath(home) == _LIVE_HOME:
        raise RuntimeError("test store home resolved to the live store; aborting")
    os.environ["LC_HOME"] = home
    os.environ.pop("LC_CONFIG", None)
    for var in _WORKER_ENV:
        os.environ.pop(var, None)


_sandbox = {}


def _ensure_run_marker():
    if process_leaks.should_sweep(os.environ) or not os.environ.get(process_leaks.MARKER_ENV):
        os.environ[process_leaks.MARKER_ENV] = "lc-run-" + uuid.uuid4().hex
    return os.environ[process_leaks.MARKER_ENV]


def _enter_tmp_sandbox():
    path = tempfile.mkdtemp(prefix="lc-test-tmp-%s-" % _ensure_run_marker())
    _sandbox["path"] = path
    _sandbox["env"] = os.environ.get("TMPDIR")
    _sandbox["tempdir"] = tempfile.tempdir
    os.environ["TMPDIR"] = path
    tempfile.tempdir = path


def _leave_tmp_sandbox():
    path = _sandbox.pop("path", None)
    if path is None:
        return
    previous_env = _sandbox.pop("env")
    if previous_env is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = previous_env
    tempfile.tempdir = _sandbox.pop("tempdir")
    shutil.rmtree(path, ignore_errors=True)


def pytest_configure(config):
    _enter_tmp_sandbox()
    _fresh_test_home()


def pytest_sessionfinish(session, exitstatus):
    if not process_leaks.should_sweep(os.environ):
        return
    marker = os.environ.get(process_leaks.MARKER_ENV)
    if not marker:
        return
    own_pid = os.getpid()
    outcome = process_leaks.sweep(
        lambda: process_leaks.scan_processes(own_pid), marker, own_pid,
        settle=process_leaks.settle_seconds(os.environ))
    if outcome.plan.pids or outcome.plan.pgids:
        process_leaks.kill(outcome.plan)
    if not outcome.failed:
        return
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for line in outcome.lines:
        if reporter is not None:
            reporter.write_line(line, red=True)
        else:
            print(line)


def pytest_unconfigure(config):
    _remove_made_homes()
    hermetic_env.cleanup()
    _leave_tmp_sandbox()


@pytest.fixture(autouse=True)
def _isolate_store_home():
    _fresh_test_home()
    hermetic_env.begin_test()
    yield
    hermetic_env.end_test()


@pytest.fixture(autouse=True)
def _cleanup_tui_harness_temp_dirs():
    yield
    from tests.support.tui_harness import _sweep_temp_roots

    _sweep_temp_roots()
