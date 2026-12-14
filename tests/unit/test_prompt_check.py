import unittest
from pathlib import Path
from types import SimpleNamespace

from lightcycle.adapters.fsio import FsAdapter
from lightcycle.application.workflows.bundle_check import check_prompts, check_step_structure_for
from lightcycle.application.workflows.prompt_check import (
    EngineFragments,
    check_prompt_commands,
    check_step_outcomes,
    engine_sources,
)
from lightcycle.application.workflows.prompt_commands import json_field_reads, lc_calls
from lightcycle.cli_commands import Arg, CommandSpec, flags_by_verb
from lightcycle.domain.contracts.json_surface import json_surface

_COMMANDS = {
    "set": CommandSpec(prog="lc set", args=(
        Arg("--title"), Arg("--state"), Arg("--needs"), Arg("--reason"),
        Arg("--backlog", action="append"),
    )),
    "specs-dir": CommandSpec(prog="lc specs-dir"),
}

_SURFACE = flags_by_verb(_COMMANDS)
_JSON_KEYS = {"id", "item", "stage", "item_artifacts"}
_LIBRARY_STEPS = Path(__file__).resolve().parents[1] / "support" / "library" / "steps"


class TestCliSurface(unittest.TestCase):
    def test_flags_come_from_declared_args(self):
        self.assertEqual(_SURFACE["set"], {"title", "state", "needs", "reason", "backlog"})

    def test_a_hyphenated_verb_keeps_its_hyphen(self):
        self.assertIn("specs-dir", _SURFACE)


class TestJsonSurface(unittest.TestCase):
    def test_keys_come_from_the_real_read_surface_classes(self):
        keys = json_surface()
        self.assertIn("id", keys)
        self.assertIn("item", keys)
        self.assertIn("item_artifacts", keys)


class TestExtractingCallsFromProse(unittest.TestCase):
    def test_only_backticked_commands_count(self):
        text = "lc already created the worktree; run `lc set X --title y`"
        self.assertEqual([c["verb"] for c in lc_calls(text)], ["set"])

    def test_a_flag_inside_a_quoted_argument_is_not_a_flag(self):
        text = '`lc set X --needs "run gh pr list --head BRANCH"`'
        self.assertEqual(lc_calls(text)[0]["flags"], {"needs"})

    def test_a_file_extension_is_not_a_field_read(self):
        text = "the merged `.feature` scenarios are frozen"
        self.assertEqual(json_field_reads(text), [])

    def test_a_dot_directory_name_is_not_a_field_read(self):
        text = "Test `.github` paths, not `.worktrees`, `.git` or `.venv`"
        self.assertEqual(json_field_reads(text), [])

    def test_a_claim_field_beside_a_dot_directory_is_still_read(self):
        self.assertEqual(
            [r["field"] for r in json_field_reads("skip `.github`, take `.artifacts`")],
            ["artifacts"],
        )

    def test_a_field_read_is_found(self):
        self.assertEqual(
            [r["field"] for r in json_field_reads("take `.parent` as ITEM")], ["parent"]
        )


class TestWrappedCalls(unittest.TestCase):
    def _check(self, text):
        return check_prompt_commands({"s.md": text}, _SURFACE, _JSON_KEYS).get("s.md", [])

    def _outcome_messages(self, text):
        outcomes = {"s.md": [("write-code", ["done"])]}
        return check_step_outcomes({"s.md": text}, outcomes).get("s.md", [])

    def test_a_call_wrapped_over_two_lines_is_checked(self):
        messages = self._check("run `lc set X\n--branch b` now")
        self.assertEqual(len(messages), 1)
        self.assertIn("line 1", messages[0])
        self.assertIn("does not accept --branch", messages[0])

    def test_a_wrapped_span_does_not_hide_the_call_after_it(self):
        messages = self._check("a `foo\nbar` then `lc set X --branch b`")
        self.assertEqual(len(messages), 1)
        self.assertIn("line 2", messages[0])

    def test_a_wrapped_outcome_is_judged(self):
        messages = self._outcome_messages("close `lc done STEP\nci-failed`")
        self.assertEqual(len(messages), 1)
        self.assertIn("outcome ci-failed is not declared", messages[0])

    def test_a_trailing_backslash_does_not_hide_the_outcome(self):
        calls = lc_calls("`lc done STEP \\\nci-failed`")
        self.assertEqual([c["outcome"] for c in calls], ["ci-failed"])

    def test_a_wrapped_call_in_a_blockquote_is_read(self):
        calls = lc_calls("> `lc done STEP\n> ci-failed`")
        self.assertEqual([c["outcome"] for c in calls], ["ci-failed"])

    def test_a_stray_backtick_does_not_hide_a_one_line_call(self):
        calls = lc_calls("a ` stray\nrun `lc set X --branch b`")
        self.assertEqual([c["line"] for c in calls], [2])

    def test_a_stray_backtick_does_not_reach_the_next_list_item(self):
        calls = lc_calls("1. a ` stray\n2. run `lc set X\n--branch b`")
        self.assertEqual([c["line"] for c in calls], [2])

    def test_a_span_does_not_cross_a_blank_line(self):
        self.assertEqual(len(lc_calls("`lc set X\n--branch b`")), 1)
        self.assertEqual(lc_calls("`lc set X\n\n--branch b`"), [])

    def test_a_wrapped_call_after_a_list_item_fence_is_checked(self):
        messages = self._check("- ```\n  x\n  ```\nrun `lc set X\n--branch b` now")
        self.assertEqual(len(messages), 1)
        self.assertIn("line 4", messages[0])
        self.assertIn("does not accept --branch", messages[0])

    def test_identical_calls_on_a_line_are_both_read(self):
        self.assertEqual(len(lc_calls("`lc done` or `lc done`")), 2)

    def test_text_between_a_wrapped_span_and_the_next_is_not_a_call(self):
        self.assertEqual(lc_calls("see `foo\nbar` lc made it; see `x`"), [])

    def test_the_library_fixture_wrapped_calls_are_read(self):
        def calls(name):
            return lc_calls((_LIBRARY_STEPS / name).read_text())

        self.assertTrue(any(
            c["text"].startswith("lc done WATCHED changes --note")
            for c in calls("handle-feedback.md")))
        self.assertIn(
            "lc set STEP --state ready", [c["text"] for c in calls("review-ci.md")])
        self.assertIn("ci-failed", [c["outcome"] for c in calls("watch-ci.md")])


class TestCheckRefusals(unittest.TestCase):
    def _check(self, text):
        return check_prompt_commands({"s.md": text}, _SURFACE, _JSON_KEYS).get("s.md", [])

    def test_an_unknown_flag_is_refused(self):
        self.assertIn("does not accept --branch", self._check("`lc set X --branch b`")[0])

    def test_a_step_reading_the_claim_rebase_retried_list_passes(self):
        texts = {"s.md": "read `.rebase_retried` from the claim"}
        self.assertEqual(check_prompt_commands(texts, *engine_sources()), {})

    def test_an_unknown_verb_is_refused(self):
        self.assertIn("is not a command", self._check("`lc frobnicate X`")[0])

    def test_a_state_missing_its_required_flag_is_refused(self):
        msgs = self._check('`lc set X --state waiting --needs "a"`')
        self.assertTrue(any("requires --reason" in m for m in msgs), msgs)

    def test_a_field_the_engine_does_not_emit_is_refused(self):
        self.assertIn("emits no `.parent`", self._check("take `.parent` as ITEM")[0])

    def test_a_correct_prompt_is_accepted(self):
        text = 'take `.item` as ITEM, then `lc set X --state waiting --needs "a" --reason "b"`'
        self.assertEqual(self._check(text), [])


class TestCheckPromptsLineNumbers(unittest.TestCase):
    def _check(self, text):
        bundle = SimpleNamespace(steps={"s": text}, workflows={}, fragments={})
        return check_prompts(bundle, {}, _SURFACE, _JSON_KEYS).get("steps/s.md", [])

    def test_a_bad_call_reports_its_line_in_the_raw_file(self):
        text = "---\nname: s\nphase: x\n---\n\n\nintro\n`lc set X --branch b`\n"
        self.assertIn("line 8", self._check(text)[0])

    def test_an_unknown_field_reports_its_line_in_the_raw_file(self):
        text = "---\nname: s\n---\n\nintro\ntake `.parent` as ITEM\n"
        self.assertIn("line 6", self._check(text)[0])

    def test_a_span_inside_the_frontmatter_is_not_checked(self):
        text = "---\ndescription: `lc set X --branch b`\n---\n\nprose\n"
        self.assertEqual(self._check(text), [])

    def test_a_file_without_frontmatter_keeps_its_line_numbers(self):
        text = "intro\n\n`lc set X --branch b`\n"
        self.assertIn("line 3", self._check(text)[0])

    def test_a_file_that_is_only_frontmatter_has_no_entry(self):
        self.assertEqual(self._check("---\nname: s\n---\n"), [])


class TestCheckPromptsFragments(unittest.TestCase):
    def test_a_problem_in_an_engine_fragment_is_reported_as_an_engine_fragment(self):
        bundle = SimpleNamespace(
            steps={"s": "@include x\n"}, workflows={}, fragments={})
        problems = check_prompts(
            bundle, {"x": "`lc set X --branch b`\n"}, _SURFACE, _JSON_KEYS)
        self.assertEqual(list(problems), ["engine fragments/x.md"])

    def test_a_layout_problem_in_an_engine_fragment_is_reported_as_an_engine_fragment(self):
        bundle = SimpleNamespace(
            steps={"s": "@include x\n"}, workflows={}, fragments={})
        problems = check_step_structure_for(
            bundle, {"x": "a\n\n  @include y\n", "y": "local\n"})
        self.assertEqual(list(problems), ["engine fragments/x.md"])

    def test_the_shipped_engine_fragments_pass(self):
        fragments = EngineFragments(FsAdapter(None)).read()
        self.assertTrue(fragments)
        bundle = SimpleNamespace(
            steps={"s": "".join("@include %s\n\n" % name for name in sorted(fragments))},
            workflows={}, fragments={})
        self.assertEqual(check_prompts(bundle, fragments, *engine_sources()), {})
        self.assertEqual(check_step_structure_for(bundle, fragments), {})


if __name__ == "__main__":
    unittest.main()
