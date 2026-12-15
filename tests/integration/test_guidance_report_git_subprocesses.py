import shutil
import tempfile
import time
import unittest
from unittest import mock

from lightcycle.adapters import gitio
from lightcycle.adapters.gitio import GitAdapter
from lightcycle.application.inspect.report_guidance import ReportGuidanceUseCase
from tests.integration.test_git_adapter import _clone_of_origin, _commit, _git
from tests.support.fake_fs import FakeFs
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.unit.test_doctor import FakeWorkflowBundle, FakeWorkflowSource
from tests.unit.test_report_guidance import _cfg
from tests.unit.test_select_guidance import _entry


class TestGuidanceReportGitSubprocesses(unittest.TestCase):
    def _repo(self, entries):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        _origin, clone = _clone_of_origin(tmp)
        for i in range(entries):
            _commit(clone, "entry-%d.md" % i, _entry().decode())
        _git(clone, "push", "-q", "origin", "main")
        _git(clone, "fetch", "-q", "origin")
        return clone

    def _count(self, clone):
        store = FakeStore()
        store.add_project("guidance", shortcode="GDN", local_path=clone)
        use = ReportGuidanceUseCase(
            store, FakeFs(dirs={clone: []}), GitAdapter(), FakeGitHub(), _cfg(),
            FakeWorkflowSource(), FakeWorkflowBundle())
        calls = []
        real = gitio.run_in_group

        def counting(argv, **kwargs):
            calls.append(argv)
            return real(argv, **kwargs)

        with mock.patch.object(gitio, "run_in_group", counting):
            report = use.execute(time.time())
        self.assertTrue(report.rows)
        for row in report.rows:
            self.assertEqual(row.approval.state, "known")
        return calls

    def test_report_starts_the_same_number_of_git_subprocesses_for_5_and_50_entries(self):
        small = self._count(self._repo(5))
        large = self._count(self._repo(50))

        self.assertEqual(len(small), len(large))
        self.assertEqual(sum(1 for argv in small if "log" in argv), 2)
        self.assertEqual(sum(1 for argv in large if "log" in argv), 2)
