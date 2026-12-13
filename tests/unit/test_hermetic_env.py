import contextlib
import functools
import os
import socket
import sys
import tempfile

import pytest

from lightcycle.adapters.upgrade import UpgradeAdapter
from lightcycle.config import Config
from tests.support import hermetic_env
from tests.support.hermetic_env import REAL_HOME, RealHomeAccessError, expect_violations


def test_apply_points_home_at_a_fresh_directory_distinct_from_the_real_home():
    home = hermetic_env.apply()

    assert os.environ["HOME"] == home
    assert home != REAL_HOME
    assert os.path.isdir(home)
    assert os.environ["LC_TEST_REAL_HOME"] == REAL_HOME


def test_apply_writes_a_global_gitconfig_holding_only_use_config_only():
    home = hermetic_env.apply()

    path = os.environ["GIT_CONFIG_GLOBAL"]
    assert os.path.dirname(path) == home
    with open(path) as handle:
        assert handle.read() == "[user]\n\tuseConfigOnly = true\n"
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"


def test_apply_removes_every_ambient_git_identity_variable(monkeypatch):
    names = [
        "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE",
        "EMAIL", "GIT_CONFIG", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_3",
    ]
    for name in names:
        monkeypatch.setenv(name, "x")

    hermetic_env.apply()

    for name in names:
        assert name not in os.environ


def test_a_second_apply_returns_a_different_home():
    first = hermetic_env.apply()
    second = hermetic_env.apply()

    assert first != second
    assert not os.path.exists(first)


def test_guard_blocks_listing_and_reading_the_real_home_and_records_both():
    with expect_violations() as absorbed:
        with pytest.raises(RealHomeAccessError):
            os.listdir(REAL_HOME)
        with pytest.raises(RealHomeAccessError):
            open(os.path.join(REAL_HOME, ".lc987-probe"))

    assert len(absorbed) == 2


def test_a_violation_swallowed_by_the_code_under_test_still_fails_end_test(monkeypatch):
    hermetic_env.begin_test()
    try:
        os.listdir(REAL_HOME)
    except Exception:
        pass

    with pytest.raises(AssertionError):
        hermetic_env.end_test()

    hermetic_env.begin_test()


def test_guard_allows_the_repo_root_and_temp_paths():
    root = os.path.join(os.path.dirname(__file__), "..", "..", "pyproject.toml")
    with open(root):
        pass

    path = tempfile.mkdtemp()
    os.listdir(path)


def test_guard_reports_only_the_non_allowed_child_of_the_real_home(monkeypatch):
    base = os.path.realpath(tempfile.mkdtemp())
    allowed = os.path.join(base, "allowed")
    other = os.path.join(base, "other")
    os.mkdir(allowed)
    os.mkdir(other)
    monkeypatch.setattr(hermetic_env, "REAL_HOME", base)
    monkeypatch.setattr(hermetic_env, "_allowed_roots", lambda: [os.path.realpath(allowed)])

    with expect_violations() as absorbed:
        os.listdir(allowed)
        with pytest.raises(RealHomeAccessError):
            os.listdir(other)

    assert [path for _, path in absorbed] == [os.path.realpath(other)]


def _fresh_roots_cache(monkeypatch):
    computed = []
    compute = hermetic_env._allowed_roots.__wrapped__

    def counting():
        computed.append(True)
        return compute()

    monkeypatch.setattr(hermetic_env, "_allowed_roots", functools.cache(counting))
    return computed


def test_allowed_roots_are_computed_once_across_many_violation_checks(monkeypatch):
    base = os.path.realpath(tempfile.mkdtemp())
    monkeypatch.setattr(hermetic_env, "REAL_HOME", base)
    computed = _fresh_roots_cache(monkeypatch)

    for n in range(100):
        hermetic_env._is_violation(os.path.join(base, str(n)))

    assert len(computed) == 1


def test_installing_the_guard_computes_the_allowed_roots_before_any_test_can_patch_them(monkeypatch):
    computed = _fresh_roots_cache(monkeypatch)
    monkeypatch.setattr(hermetic_env._State, "installed", False)
    monkeypatch.setattr(sys, "addaudithook", lambda hook: None)

    hermetic_env.install_guard()

    assert len(computed) == 1


def test_guard_allows_a_sibling_workflows_checkout_but_not_another_sibling(monkeypatch, tmp_path):
    repo = tmp_path / "lightcycle" / ".worktrees" / "x"
    repo.mkdir(parents=True)
    (tmp_path / "lightcycle-workflows").mkdir()
    (tmp_path / "other-repo").mkdir()
    monkeypatch.setattr(hermetic_env, "_REPO_ROOT", str(repo))

    roots = hermetic_env._sibling_checkouts()

    assert roots == [str(tmp_path / "lightcycle-workflows")]


def test_sibling_checkouts_is_empty_when_no_workflows_checkout_exists(monkeypatch, tmp_path):
    repo = tmp_path / "lightcycle"
    repo.mkdir()
    monkeypatch.setattr(hermetic_env, "_REPO_ROOT", str(repo))

    assert hermetic_env._sibling_checkouts() == []


def test_guard_allows_worktree_and_mutants_paths_under_the_real_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    worktree = home / "ws" / "lightcycle" / ".worktrees" / "LC-1-change"
    mutants = worktree / "mutants"
    (mutants / "tests").mkdir(parents=True)
    live = home / ".lightcycle"
    live.mkdir()
    monkeypatch.setattr(hermetic_env, "REAL_HOME", os.path.realpath(home))
    monkeypatch.setattr(hermetic_env, "_REPO_ROOT", os.path.realpath(mutants))
    monkeypatch.setattr(hermetic_env, "_allowed_roots", lambda: [os.path.realpath(mutants)])

    with expect_violations() as absorbed:
        os.listdir(mutants / "tests")
        with pytest.raises(RealHomeAccessError):
            os.listdir(live)

    assert [path for _, path in absorbed] == [os.path.realpath(live)]


@pytest.mark.parametrize(
    "reach",
    [
        lambda: socket.getaddrinfo("example.invalid", 443),
        lambda: socket.socket().connect(("192.0.2.1", 443)),
    ],
    ids=["dns", "connect"],
)
def test_reaching_the_network_is_blocked_and_recorded(reach):
    with expect_violations() as absorbed:
        with pytest.raises(OSError, match="reached outside the test run"):
            reach()

    assert len(absorbed) == 1


def test_a_swallowed_network_attempt_still_fails_end_test():
    hermetic_env.begin_test()
    with contextlib.suppress(OSError):
        socket.getaddrinfo("example.invalid", 443)

    with pytest.raises(AssertionError, match="example.invalid"):
        hermetic_env.end_test()


def test_loopback_stays_reachable():
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen()
        client.connect(server.getsockname())


def test_git_may_only_use_the_file_protocol():
    hermetic_env.apply()

    assert os.environ["GIT_ALLOW_PROTOCOL"] == "file"


def test_the_upgrade_check_reads_a_local_stand_in_for_the_remote_version():
    assert UpgradeAdapter(Config()).fetch_remote_version() == "0.0.0"
