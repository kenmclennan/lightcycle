import json
import pathlib
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

PROBE = """
import json
import sys

before = set(sys.modules)
import lightcycle.cli

loaded = set(sys.modules) - before
print(json.dumps({
    "third_party": sorted(
        name for name in loaded
        if name.split(".")[0] not in sys.stdlib_module_names | {"lightcycle"}
    ),
    "lightcycle": sorted(name for name in loaded if name.split(".")[0] == "lightcycle"),
}))
"""


class TestUnattendedImports(unittest.TestCase):
    def test_importing_the_cli_loads_only_the_stdlib_and_lightcycle(self):
        result = subprocess.run(
            [sys.executable, "-c", PROBE], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        loaded = json.loads(result.stdout)
        self.assertIn("lightcycle.adapters.tui.kitty_health_icon", loaded["lightcycle"])
        self.assertEqual(loaded["third_party"], [])


if __name__ == "__main__":
    unittest.main()
