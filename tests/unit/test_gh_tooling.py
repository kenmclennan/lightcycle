import unittest

from lightcycle.application.inspect.doctor import DoctorInput, DoctorUseCase
from lightcycle.domain.health.gh_tooling import (
    GhTooling,
    gh_tooling_problems,
    parse_gh_version,
)
from tests.support.fake_callout_preflight import FakeCalloutPreflight
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from tests.support.fake_fs import FakeFs
from tests.support.fake_store import FakeStore
from tests.unit.test_doctor import (
    _ALL_KEYS,
    FakeConfigReloadStatus,
    FakeGit,
    FakeGithubBudget,
    FakeGuidanceSyncStatus,
    FakeLock,
    FakeWorkflowBundle,
    FakeWorkflowSource,
    _cfg,
    _Worktrees,
)
from tests.support.fake_machine import FakeMachine


class TestGhToolingDomain(unittest.TestCase):
    def test_version_table(self):
        for text, expected in (
            ("gh version 2.103.3 (2026-01-01)\nhttps://x", (2, 103)),
            ("gh version 2.89.9", (2, 89)),
            ("gh version 2.90.0", (2, 90)),
            ("gh version 3.0.0", (3, 0)),
            ("", None),
            ("garbage", None),
            (None, None),
        ):
            self.assertEqual(parse_gh_version(text), expected, text)

    def test_gh_present_with_no_extension_is_healthy(self):
        self.assertEqual(gh_tooling_problems(GhTooling("gh version 2.103.3")), [])

    def test_an_old_gh_version_is_healthy(self):
        self.assertEqual(gh_tooling_problems(GhTooling("gh version 2.89.9")), [])

    def test_gh_absent_is_one_problem_without_stack_wording(self):
        problems = gh_tooling_problems(GhTooling(None))
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0].category, "github")
        self.assertNotIn("stack", problems[0].message.lower())


class TestDoctorReportsGhTooling(unittest.TestCase):
    def _problems(self, machine):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        report = DoctorUseCase(
            FakeStore(), source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), FakeFs(), machine,
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(),
            FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0
        ).execute(DoctorInput())
        return report.problems["github"]

    def test_a_healthy_default_reports_nothing(self):
        self.assertEqual(self._problems(FakeMachine()), [])

    def test_gh_present_with_no_extension_reports_nothing(self):
        self.assertEqual(self._problems(FakeMachine(gh_tooling=GhTooling("gh version 2.103.3"))), [])

    def test_a_missing_gh_is_reported_in_the_github_section(self):
        problems = self._problems(FakeMachine(gh_tooling=GhTooling(None)))
        self.assertEqual(len(problems), 1)
        self.assertIn("cli.github.com", problems[0].fix)
