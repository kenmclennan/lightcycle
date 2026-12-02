import unittest

from lightcycle.domain.work import Artifact, default_kind_for, type_label
from lightcycle.domain.work.artifact import provided_path


class TestArtifact(unittest.TestCase):
    def test_from_dict_as_dict_round_trip_with_label(self):
        d = {"type": "pr", "value": "https://gh/9", "label": "PR 9"}
        self.assertEqual(Artifact.from_dict(d).as_dict(), d)

    def test_as_dict_omits_absent_label(self):
        self.assertEqual(
            Artifact(type="spec", value="s.md").as_dict(), {"type": "spec", "value": "s.md"}
        )

    def test_attribute_access(self):
        a = Artifact.from_dict({"type": "branch", "value": "feat/x"})
        self.assertEqual(a.type, "branch")
        self.assertEqual(a.value, "feat/x")
        self.assertIsNone(a.label)

    def test_internal_defaults_false_and_kind_defaults_none(self):
        a = Artifact(type="pr", value="x")
        self.assertFalse(a.internal)
        self.assertIsNone(a.kind)

    def test_explicit_kind_round_trips_through_as_dict_from_dict(self):
        d = {"type": "pr", "value": "x", "kind": "something-explicit"}
        self.assertEqual(Artifact.from_dict(d).as_dict(), d)

    def test_internal_round_trips_through_as_dict_from_dict(self):
        d = {"type": "pr", "value": "x", "internal": True}
        self.assertEqual(Artifact.from_dict(d).as_dict(), d)


class TestDefaultKindFor(unittest.TestCase):
    def test_pr_defaults_to_url(self):
        self.assertEqual(default_kind_for("pr"), "url")

    def test_spec_defaults_to_text_without_context_types(self):
        self.assertEqual(default_kind_for("spec"), "text")

    def test_spec_resolves_to_filepath_as_a_context_type(self):
        self.assertEqual(default_kind_for("spec", context_types={"spec"}), "filepath")

    def test_a_retired_type_falls_back_to_text(self):
        self.assertEqual(default_kind_for("brief"), "text")

    def test_repo_and_branch_default_to_text(self):
        self.assertEqual(default_kind_for("repo"), "text")
        self.assertEqual(default_kind_for("branch"), "text")

    def test_unlisted_type_defaults_to_text(self):
        self.assertEqual(default_kind_for("resolves"), "text")


class TestTypeLabel(unittest.TestCase):
    def test_type_alone_when_no_label(self):
        self.assertEqual(type_label(Artifact(type="repo", value="x")), "repo")

    def test_type_and_label_when_label_present(self):
        a = Artifact(type="pr", value="x", label="spec")
        self.assertEqual(type_label(a), "pr (spec)")


if __name__ == "__main__":
    unittest.main()


class TestProvidedPath(unittest.TestCase):
    def test_a_filepath_of_a_type_not_provided_is_skipped(self):
        artifacts = [
            Artifact(type="brief", value="x-brief.md", kind="filepath"),
            Artifact(type="spec", value="x.md", kind="filepath"),
        ]
        self.assertEqual(provided_path(artifacts, {"spec"}), "x.md")

    def test_a_provided_type_of_text_kind_is_not_a_path(self):
        artifacts = [Artifact(type="spec", value="x.md", kind="text")]
        self.assertIsNone(provided_path(artifacts, {"spec"}))

    def test_nothing_provided_matches_nothing(self):
        artifacts = [Artifact(type="spec", value="x.md", kind="filepath")]
        self.assertIsNone(provided_path(artifacts, frozenset()))
