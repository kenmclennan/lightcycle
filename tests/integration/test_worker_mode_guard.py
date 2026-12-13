import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support.isolation import engine_lc_outside_any_worktree

ROOT = Path(__file__).resolve().parents[2]
LC = str(ROOT / "bin" / "lc")

LC_OUTSIDE_WORKTREE = engine_lc_outside_any_worktree()


def run_worker_against_live_home(*args):
    env = {"PATH": "/usr/bin:/bin", "HOME": tempfile.mkdtemp(), "LC_WORKER": "1"}
    return subprocess.run(
        [sys.executable, LC_OUTSIDE_WORKTREE, *args], capture_output=True, text=True, env=env
    )


def run_worker_against_temp_store(*args):
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_HOME": tempfile.mkdtemp(),
        "LC_WORKER": "1",
        "LC_ROLE": "write-code",
        "LC_SPAWNID": "1",
    }
    return subprocess.run(
        [sys.executable, LC, *args], capture_output=True, text=True, env=env
    )


class TestWorkerModeGuard(unittest.TestCase):
    def test_worker_environment_reaches_the_gate_through_the_real_entry_point(self):
        r = run_worker_against_live_home("rm", "X")
        self.assertEqual(r.returncode, 1)
        self.assertIn("workers may not run 'rm'", r.stderr)

    def test_worker_against_temp_store_is_not_gated_through_the_real_entry_point(self):
        r = run_worker_against_temp_store("rm", "X")
        self.assertNotIn("workers may not run", r.stderr)

if __name__ == "__main__":
    unittest.main()
