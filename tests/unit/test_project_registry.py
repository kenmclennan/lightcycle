import unittest

from lightcycle.application.setup import ProjectRegistry
from lightcycle.application.setup.project_registry import ProjectCatalog
from lightcycle.ports.store import ProjectNotRegisteredError, ProjectResolutionError
from tests.support.fake_store import FakeStore


class TestProjectRegistry(unittest.TestCase):
    def test_resolve_path_passes_through_an_absolute_ref_without_a_lookup(self):
        s = FakeStore()
        self.assertEqual(ProjectRegistry(s).resolve_path("/elsewhere/app"), "/elsewhere/app")

    def test_resolve_path_matches_the_exact_owner_slash_name_identity(self):
        s = FakeStore()
        s.add_project("acme/horde", local_path="/p/horde")
        self.assertEqual(ProjectRegistry(s).resolve_path("acme/horde"), "/p/horde")

    def test_resolve_path_matches_an_unambiguous_bare_name(self):
        s = FakeStore()
        s.add_project("acme/horde", local_path="/p/horde")
        self.assertEqual(ProjectRegistry(s).resolve_path("horde"), "/p/horde")

    def test_resolve_path_raises_on_an_unregistered_ref(self):
        s = FakeStore()
        with self.assertRaises(ProjectResolutionError):
            ProjectRegistry(s).resolve_path("ghost")

    def test_resolve_path_raises_on_an_ambiguous_bare_name(self):
        s = FakeStore()
        s.add_project("acme/app", local_path="/p/acme-app")
        s.add_project("other/app", local_path="/p/other-app")
        with self.assertRaises(ProjectResolutionError):
            ProjectRegistry(s).resolve_path("app")

    def test_resolve_path_raises_when_registered_without_a_local_checkout(self):
        s = FakeStore()
        s.add_project("acme/horde", shortcode="HORDE")
        with self.assertRaises(ProjectResolutionError) as ctx:
            ProjectRegistry(s).resolve_path("horde")
        self.assertIn("activate the item to clone it automatically", str(ctx.exception))

    def test_find_matches_the_exact_owner_slash_name_identity(self):
        s = FakeStore()
        s.add_project("acme/horde", local_path="/p/horde")
        self.assertEqual(ProjectRegistry(s).find("acme/horde").identity, "acme/horde")

    def test_find_matches_an_unambiguous_bare_name(self):
        s = FakeStore()
        s.add_project("acme/horde", local_path="/p/horde")
        self.assertEqual(ProjectRegistry(s).find("horde").identity, "acme/horde")

    def test_find_raises_on_an_unregistered_ref(self):
        s = FakeStore()
        with self.assertRaises(ProjectResolutionError):
            ProjectRegistry(s).find("ghost")

    def test_find_raises_on_an_ambiguous_bare_name(self):
        s = FakeStore()
        s.add_project("acme/app", local_path="/p/acme-app")
        s.add_project("other/app", local_path="/p/other-app")
        with self.assertRaises(ProjectResolutionError):
            ProjectRegistry(s).find("app")

    def test_find_returns_the_entry_with_a_null_local_path_without_raising(self):
        s = FakeStore()
        s.add_project("acme/horde", shortcode="HORDE")
        project = ProjectRegistry(s).find("horde")
        self.assertEqual(project.identity, "acme/horde")
        self.assertIsNone(project.local_path)


if __name__ == "__main__":
    unittest.main()


class _CountingStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.list_projects_calls = 0

    def list_projects(self):
        self.list_projects_calls += 1
        return super().list_projects()


class TestProjectCatalog(unittest.TestCase):
    def _catalog(self):
        s = FakeStore()
        s.add_project("acme/horde", local_path="/p/horde")
        s.add_project("acme/app", local_path="/p/acme-app")
        s.add_project("other/app", local_path="/p/other-app")
        return ProjectRegistry(s).catalog()

    def test_find_matches_a_full_identity(self):
        self.assertEqual(self._catalog().find("acme/horde").identity, "acme/horde")

    def test_find_matches_an_unambiguous_short_name(self):
        self.assertEqual(self._catalog().find("horde").identity, "acme/horde")

    def test_find_raises_the_registry_message_for_an_unknown_ref(self):
        with self.assertRaises(ProjectNotRegisteredError) as ctx:
            self._catalog().find("ghost")
        self.assertEqual(
            str(ctx.exception),
            "project 'ghost' is not registered - run `lc project add <owner/name> --path <dir>`")

    def test_find_raises_the_registry_message_for_an_ambiguous_short_name(self):
        with self.assertRaises(ProjectResolutionError) as ctx:
            self._catalog().find("app")
        self.assertEqual(
            str(ctx.exception),
            "project name 'app' is ambiguous - matches acme/app, other/app; "
            "use the full owner/name identity")

    def test_an_empty_catalog_raises_not_registered_for_any_ref(self):
        with self.assertRaises(ProjectNotRegisteredError):
            ProjectCatalog([]).find("acme/horde")

    def test_a_catalog_reads_the_project_table_once(self):
        s = _CountingStore()
        s.add_project("acme/horde")
        catalog = ProjectRegistry(s).catalog()
        for ref in ("acme/horde", "horde", "acme/horde"):
            catalog.find(ref)
        self.assertEqual(s.list_projects_calls, 1)


class _Cfg:
    def __init__(self, path):
        self._path = path

    def config_path(self):
        return self._path

    def guidance_shortcode(self):
        return "GDN"


class TestAddProjectReservedShortcode(unittest.TestCase):
    def _uc(self, store):
        from tests.support.fake_fs import FakeFs
        from tests.support.fake_git import FakeGit
        from lightcycle.application.setup import AddProjectUseCase

        return AddProjectUseCase(store, FakeGit(), _Cfg(__file__), FakeFs(files={__file__: b""}))

    def test_a_product_project_cannot_take_the_guidance_shortcode(self):
        from lightcycle.application.errors import UseCaseError
        from lightcycle.application.setup import AddProjectInput

        s = FakeStore()
        with self.assertRaisesRegex(UseCaseError, "guidance project"):
            self._uc(s).execute(AddProjectInput(identity="acme/app", shortcode="gdn"))
        with self.assertRaisesRegex(UseCaseError, "guidance project"):
            self._uc(s).execute(AddProjectInput(identity="acme/gdn"))

    def test_explicit_shortcode_g_is_accepted(self):
        from lightcycle.application.setup import AddProjectInput

        s = FakeStore()
        r = self._uc(s).execute(AddProjectInput(identity="acme/app", shortcode="g"))
        self.assertEqual(r.shortcode.upper(), "G")
        self.assertEqual(s.get_project("acme/app").shortcode.upper(), "G")

    def test_a_repo_whose_default_is_g_keeps_it(self):
        from lightcycle.application.setup import AddProjectInput

        s = FakeStore()
        r = self._uc(s).execute(AddProjectInput(identity="acme/g"))
        self.assertEqual(r.shortcode, "G")
        self.assertEqual(s.get_project("acme/g").shortcode, "G")
