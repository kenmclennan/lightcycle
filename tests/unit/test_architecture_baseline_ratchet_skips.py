import pathlib
import tempfile
import unittest
from unittest import mock

from tests.integration import test_architecture_baseline_ratchet as ratchet


class TestMissingBaselineDoesNotHideLaterGrowth(unittest.TestCase):
    def test_a_grown_baseline_after_a_missing_one_still_fails(self):
        with tempfile.TemporaryDirectory() as root:
            (pathlib.Path(root) / "new.txt").write_text("a.py: 1\n")
            (pathlib.Path(root) / "grown.txt").write_text("b.py: 2\n")
            on_main = {"new.txt": None, "grown.txt": "b.py: 1\n"}
            case = ratchet.TestBaselineCountsHaveNotGrown(
                "test_committed_baselines_do_not_exceed_origin_main"
            )
            result = unittest.TestResult()

            with (
                mock.patch.object(ratchet, "REPO_ROOT", pathlib.Path(root)),
                mock.patch.object(ratchet, "BASELINE_FILES", list(on_main)),
                mock.patch.object(ratchet, "read_at_ref", lambda _, path: on_main[path]),
            ):
                case.run(result)

        self.assertEqual(len(result.failures), 1)
        self.assertIn("grown.txt grew past origin/main", result.failures[0][1])
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("new.txt", result.skipped[0][1])


if __name__ == "__main__":
    unittest.main()
