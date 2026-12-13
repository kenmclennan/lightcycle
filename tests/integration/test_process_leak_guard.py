import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tests.support import process_leaks

REPO_ROOT = Path(__file__).resolve().parents[2]

_LEAKING = '''
import os
import subprocess
import tempfile


def test_leaks():
    script = os.path.join(tempfile.gettempdir(), "stubborn.sh")
    with open(script, "w") as f:
        f.write("#!/bin/sh\\ntrap '' TERM\\nwhile true; do sleep 1; done\\n")
    os.chmod(script, 0o755)
    proc = subprocess.Popen(["/bin/sh", script], start_new_session=True, env={"PATH": os.environ["PATH"]})
    with open(os.environ["LC_LEAK_PID_FILE"], "w") as f:
        f.write(str(proc.pid))
'''

_CLEAN = '''
import os
import subprocess
import tempfile


def test_cleans_up():
    proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
    proc.kill()
    proc.wait()
'''


def _run_inner(body, extra_env=None):
    with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryDirectory(dir="/tmp") as src:
        (Path(src) / "test_inner.py").write_text(body)
        env = {k: v for k, v in os.environ.items() if k != "PYTEST_XDIST_WORKER"}
        env["TMPDIR"] = scratch
        pid_file = os.path.join(scratch, "leak.pid")
        env["LC_LEAK_PID_FILE"] = pid_file
        env.update(extra_env or {})
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "tests.conftest",
             "-n", "0", "-q", "--rootdir", str(REPO_ROOT), str(Path(src) / "test_inner.py")],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300)
        pid = int(open(pid_file).read()) if os.path.exists(pid_file) else None
        return result, pid


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_a_run_that_leaves_a_process_behind_fails_and_kills_it():
    result, pid = _run_inner(_LEAKING, {process_leaks.SETTLE_ENV: "0.5"})

    assert pid is not None
    deadline = time.monotonic() + 10
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    still_alive = _alive(pid)
    if still_alive:
        os.kill(pid, 9)
    assert not still_alive
    assert result.returncode != 0
    assert "pid %d " % pid in result.stdout


def test_a_clean_inner_run_exits_zero_with_no_survivor_report():
    result, _ = _run_inner(_CLEAN)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "process leak guard" not in result.stdout
