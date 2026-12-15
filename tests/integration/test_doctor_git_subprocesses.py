import shutil
import tempfile
import unittest
from unittest import mock

from lightcycle.adapters import gitio
from lightcycle.adapters.gitio import GitAdapter
from lightcycle.application.inspect import DoctorInput, DoctorUseCase
from lightcycle.domain.guidance.conventions import CONVENTIONS_VERSION
from tests.integration.test_git_adapter import _clone_of_origin, _commit, _git
from tests.support.fake_callout_preflight import FakeCalloutPreflight
from tests.support.fake_fs import FakeFs
from tests.support.fake_github_budget import FakeGithubBudget
from tests.support.fake_machine import FakeMachine
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import FakeConfigReloadStatus, FakeGuidanceSyncStatus, FakeLock
from tests.unit.test_doctor import (
    _ALL_KEYS, FakeWorkflowBundle, FakeWorkflowSource, _Worktrees, _cfg,
)
from tests.unit.test_select_guidance import _entry


class TestDoctorGitSubprocesses(unittest.TestCase):
    def _repo(self, entries):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        _origin, clone = _clone_of_origin(tmp)
        _commit(clone, "CONVENTIONS.md", "# Conventions\n\nConventions version: %d\n" % CONVENTIONS_VERSION)
        _commit(clone, "kotlin.md", "# kotlin\n")
        for i in range(entries):
            _commit(clone, "entry-%d.md" % i, _entry(facets=["kotlin"]).decode())
        _git(clone, "push", "-q", "origin", "main")
        _git(clone, "fetch", "-q", "origin")
        return clone

    def _count(self, clone):
        store = FakeStore()
        store.add_project("guidance", shortcode="GDN", local_path=clone)
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        doctor = DoctorUseCase(
            store, source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), FakeFs(dirs={clone: []}),
            FakeMachine(), _Worktrees(), GitAdapter(), FakeGuidanceSyncStatus(),
            FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(),
            lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)
        calls = []
        real = gitio.run_in_group

        def counting(argv, **kwargs):
            calls.append(argv)
            return real(argv, **kwargs)

        with mock.patch.object(gitio, "run_in_group", counting):
            report = doctor.execute(DoctorInput())
        self.assertEqual(report.problems["guidance"], [])
        return len(calls)

    def test_guidance_checks_start_the_same_number_of_git_subprocesses_for_5_and_50_entries(self):
        small = self._count(self._repo(5))
        large = self._count(self._repo(50))

        self.assertGreaterEqual(small, 3)
        self.assertEqual(small, large)
        self.assertLessEqual(large, 7)
