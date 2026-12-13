import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.support import hermetic_env

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_a_populated_global_gitconfig_and_author_variables_are_invisible_to_the_session():
    home = tempfile.mkdtemp()
    gitconfig = Path(home, ".gitconfig")
    gitconfig.write_text("[user]\n\tname = real\n\temail = real@real\n")
    env = dict(os.environ)
    env.pop("LC_TEST_REAL_HOME", None)
    env.update({
        "HOME": home,
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_AUTHOR_NAME": "real",
        "GIT_AUTHOR_EMAIL": "real@real",
        "EMAIL": "real@real",
    })

    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:xdist",
            "-o", "python_files=hermetic_probe.py", "tests/support/hermetic_probe.py",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_a_child_python_that_reaches_the_network_is_blocked_and_reported_to_the_test():
    with hermetic_env.expect_violations() as absorbed:
        result = subprocess.run(
            [sys.executable, "-c", "import socket; socket.getaddrinfo('example.invalid', 443)"],
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert result.returncode != 0
    assert "OutboundAccessError" in result.stderr
    assert [detail for _, detail in absorbed] == ["example.invalid"]


def test_apply_puts_the_fake_gh_first_on_path():
    hermetic_env.apply()

    assert shutil.which("gh") == os.path.join(hermetic_env.FAKE_GH_DIR, "gh")
    assert subprocess.run(["gh", "api", "user"], capture_output=True).returncode != 0


def test_running_the_real_gh_is_blocked_and_recorded(monkeypatch, tmp_path):
    real = tmp_path / "gh"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    monkeypatch.setenv("LC_TEST_REAL_GH", os.path.realpath(real))

    with hermetic_env.expect_violations() as absorbed:
        with pytest.raises(OSError, match="reached outside the test run"):
            subprocess.run([str(real), "api", "user"])
        with pytest.raises(OSError, match="reached outside the test run"):
            subprocess.run(["gh", "api", "user"], env={"PATH": str(tmp_path)})

    assert len(absorbed) == 2
