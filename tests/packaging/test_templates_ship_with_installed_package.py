import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_NAMES = ("source.toml", "CLAUDE.md", "simulate.yml", "README.md")
READ_TEMPLATES = (
    "import json, sys, lightcycle; "
    "from lightcycle.adapters.scaffold import ScaffoldAdapter; "
    "json.dump({'package': lightcycle.__file__, "
    "'templates': {n: ScaffoldAdapter().read_template(n) for n in sys.argv[1:]}}, sys.stdout)"
)


class TestTemplatesShipWithInstalledPackage(unittest.TestCase):
    def test_read_template_matches_checkout_from_installed_wheel(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_dir = Path(tmp) / "dist"
            venv_dir = Path(tmp) / "venv"

            subprocess.run(
                [sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(dist_dir)],
                cwd=str(REPO_ROOT), check=True, capture_output=True, text=True,
            )
            wheels = list(dist_dir.glob("*.whl"))
            self.assertEqual(len(wheels), 1, "expected exactly one built wheel")

            subprocess.run(
                ["uv", "venv", "--python", sys.executable, str(venv_dir)],
                check=True, capture_output=True, text=True,
            )
            venv_python = venv_dir / "bin" / "python"
            subprocess.run(
                ["uv", "pip", "install", "--no-index", "--no-deps",
                 "--python", str(venv_python), str(wheels[0])],
                check=True, capture_output=True, text=True,
            )

            result = subprocess.run(
                [str(venv_python), "-I", "-c", READ_TEMPLATES, *TEMPLATE_NAMES],
                check=True, capture_output=True, text=True,
            )
            read = json.loads(result.stdout)

            self.assertIn(venv_dir.resolve(), Path(read["package"]).resolve().parents)
            for name in TEMPLATE_NAMES:
                expected = (REPO_ROOT / "lightcycle" / "templates" / "origin" / name).read_text()
                self.assertEqual(read["templates"][name], expected, name)


if __name__ == "__main__":
    unittest.main()
