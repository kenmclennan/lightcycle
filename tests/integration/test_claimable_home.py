import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support.claimable_home import ClaimableHome, LiveHomeRefused

ROOT = Path(__file__).resolve().parents[2]
ENTRY = str(ROOT / "tests" / "support" / "claimable_home.py")
LC = str(ROOT / "bin" / "lc")


def _tmp(test):
    path = os.path.realpath(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


def _build(test, **kwargs):
    root = _tmp(test)
    return ClaimableHome.build(os.path.join(root, "h"), **kwargs)


class TestClaimableHome(unittest.TestCase):
    def test_claim_returns_the_entry_step_of_a_filed_item(self):
        home = _build(self)
        self.assertEqual(home.file_item("t"), "DM-1")
        r = home.lc("claim", "agent")
        self.assertEqual(r.returncode, 0, r.stderr)
        step = json.loads(r.stdout)
        self.assertEqual(step["item"], "DM-1")
        self.assertEqual(step["stage"], "spec-writer")

    def test_unactivated_item_is_not_claimable(self):
        home = _build(self)
        made = home.lc(
            "new", "item", "t", "--description", "x",
            "--workflow", "lightcycle/spec-driven", "--repo", "acme/demo",
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        r = home.lc("claim", "agent")
        self.assertNotIn('"item"', r.stdout)

    def test_caller_lc_variables_do_not_reach_the_built_environment(self):
        other = _tmp(self)
        leaked = {
            "LC_HOME": other,
            "LC_CONFIG": os.path.join(other, "config"),
            "LC_WORKER": "1",
            "LC_ROLE": "write-code",
            "LC_SPAWNID": "s",
            "LC_MAX_AGENTS": "99",
        }
        with mock.patch.dict(os.environ, leaked):
            home = _build(self)
        self.assertEqual({k for k in home.env if k.startswith("LC_")}, {"LC_HOME"})
        self.assertEqual(home.env["LC_HOME"], home.home)
        self.assertNotEqual(home.home, other)
        self.assertEqual(os.listdir(other), [])
        home.file_item("t")
        self.assertEqual(json.loads(home.lc("claim", "agent").stdout)["stage"], "spec-writer")

    def test_refuses_a_target_inside_the_live_home(self):
        live = os.path.join(_tmp(self), "live")
        os.makedirs(live)
        with mock.patch.dict(os.environ, {"LC_HOME": live}):
            with self.assertRaises(LiveHomeRefused):
                ClaimableHome.build(os.path.join(live, "sub"))
        self.assertEqual(os.listdir(live), [])

    def test_refuses_a_target_containing_the_live_home(self):
        parent = _tmp(self)
        live = os.path.join(parent, "live")
        os.makedirs(live)
        with mock.patch.dict(os.environ, {"LC_HOME": live}):
            with self.assertRaises(LiveHomeRefused):
                ClaimableHome.build(parent)
        self.assertEqual(os.listdir(parent), ["live"])
        self.assertEqual(os.listdir(live), [])

    def test_refuses_the_default_data_root(self):
        real = _tmp(self)
        data_root = os.path.join(real, ".lightcycle")
        os.makedirs(data_root)
        with mock.patch.dict(os.environ, {"LC_TEST_REAL_HOME": real}):
            with self.assertRaises(LiveHomeRefused):
                ClaimableHome.build(data_root)
        self.assertEqual(os.listdir(data_root), [])

    def test_custom_bundle_directory_is_pinned(self):
        bundle = os.path.join(_tmp(self), "bundle")
        shutil.copytree(ROOT / "tests" / "support" / "library", bundle)
        wf = os.path.join(bundle, "workflows")
        keep = "spec-driven.md"
        for name in os.listdir(wf):
            if name != keep:
                os.remove(os.path.join(wf, name))
        home = _build(self, bundle=bundle)
        listing = home.lc("workflow", "list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn("spec-driven", listing.stdout)
        with self.assertRaises(AssertionError):
            home.file_item("t", workflow="lightcycle/nope")
        self.assertTrue(home.file_item("t", workflow="lightcycle/spec-driven").startswith("DM-"))


class TestEntryPoint(unittest.TestCase):
    def _run(self, *args, extra=None):
        env = {"PATH": "/usr/bin:/bin", "HOME": _tmp(self), **(extra or {})}
        return subprocess.run(
            [sys.executable, ENTRY, *args], env=env, capture_output=True, text=True,
            cwd=str(ROOT),
        )

    def _parse(self, stdout):
        exports, unsets = {}, []
        for line in stdout.splitlines():
            parts = shlex.split(line)
            if parts[0] == "export":
                k, _, v = parts[1].partition("=")
                exports[k] = v
            elif parts[0] == "unset":
                unsets.extend(parts[1:])
        return exports, unsets

    def test_entry_point_runs_with_no_git_identity(self):
        r = self._run(extra={"LC_WORKER": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        exports, unsets = self._parse(r.stdout)
        self.addCleanup(
            shutil.rmtree, os.path.dirname(exports["LC_HOME"]), ignore_errors=True
        )
        self.assertIn("LC_WORKER", unsets)

        def run(*a):
            return subprocess.run(
                [sys.executable, LC, *a], env=exports, capture_output=True, text=True
            )

        made = run(
            "new", "item", "t", "--description", "x",
            "--workflow", "lightcycle/spec-driven", "--repo", "acme/demo",
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(run("set", "DM-1", "--state", "active").returncode, 0)
        claimed = run("claim", "agent")
        self.assertEqual(json.loads(claimed.stdout)["stage"], "spec-writer")

    def test_entry_point_refuses_a_live_home_target(self):
        live = os.path.join(_tmp(self), "live")
        os.makedirs(live)
        r = self._run("--root", os.path.join(live, "sub"), extra={"LC_HOME": live})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        self.assertIn(live, r.stderr)
        self.assertEqual(os.listdir(live), [])


if __name__ == "__main__":
    unittest.main()
