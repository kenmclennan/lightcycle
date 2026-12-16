import copy
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from lightcycle import cli
from lightcycle.adapters.fsio import FsAdapter
from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter
from lightcycle.application.workflows.check_dir import DIR_ORIGIN, DIR_SHA, DirWorkflowSource
from lightcycle.domain.work import worker_permitted
from lightcycle.render import worker_refusal_message
from lightcycle.domain.workflows.contract import ENGINE_CONTRACT
from lightcycle.domain.workflows.identity import format_pin
from tests.support.fake_store import FakeStore
from tests.support.script_bundle import write_script_bundle

LIBRARY = Path(__file__).resolve().parents[1] / "support" / "library"
ENGINE_PROMPTS = Path(cli.__file__).resolve().parent / "prompts"


class _Config:
    def prompts_root(self):
        return str(ENGINE_PROMPTS)

    def workflow_retention(self):
        return 5

    def version(self):
        return "0.6.319"

    def data_root(self):
        return "/nonexistent-data-root"


class _Container:
    def __init__(self):
        self.store = FakeStore()
        self.config = _Config()
        self.fs = FsAdapter(self.config)
        self.workflow_bundle = WorkflowBundleAdapter()
        self.workflow_source = None


def _bundle(root, name="spec-driven"):
    shutil.copytree(LIBRARY / "steps", os.path.join(root, "steps"))
    for entry in os.scandir(os.path.join(root, "steps")):
        with open(entry.path) as f:
            text = f.read()
        head = text.split("---")[1] if text.startswith("---") else ""
        with open(entry.path, "w") as f:
            f.write("---%s---\nDo the step.\n" % head)
    os.makedirs(os.path.join(root, "workflows"))
    shutil.copy(LIBRARY / "workflows" / "spec-driven.md", os.path.join(root, "workflows", name + ".md"))
    with open(os.path.join(root, "source.toml"), "w") as f:
        f.write('name = "t"\ncontract = %d\n' % ENGINE_CONTRACT)
    return root


def _break(root):
    with open(os.path.join(root, "steps", "cleanup.md"), "a") as f:
        f.write("\n@include nonexistent-frag\n")


def _drop_disposition(root, name="spec-driven"):
    path = os.path.join(root, "workflows", name + ".md")
    with open(path) as f:
        text = f.read()
    with open(path, "w") as f:
        f.write(text.replace("  abandoned  abandoned\n", ""))
    with open(path) as f:
        return f.read()


def _line_of(root, needle, name="spec-driven"):
    with open(os.path.join(root, "workflows", name + ".md")) as f:
        for number, line in enumerate(f.read().splitlines(), start=1):
            if needle in line:
                return number
    raise AssertionError(needle)


def run_check(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.cmd_workflow(["check", *args])
    return rc, out.getvalue(), err.getvalue()


_LIFECYCLE_FRONT = (
    "---\nlifecycle:\n  install: scripts/install.sh\n  maintain: scripts/maintain.sh\n"
    "  cron: 0 3 * * *\nconfig:\n  api-token: required\nconfig-example:\n  api-token: x\n---\n")


class TestWorkflowCheckDirLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            body = f.read()
        with open(path, "w") as f:
            f.write(_LIFECYCLE_FRONT + body)
        with open(os.path.join(self.root, "source.toml"), "a") as f:
            f.write('requires-engine = ">=0.6.318"\n')
        os.makedirs(os.path.join(self.root, "scripts"))
        for name in ("install.sh", "maintain.sh"):
            script = os.path.join(self.root, "scripts", name)
            with open(script, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(script, 0o755)

    def test_a_sound_lifecycle_passes(self):
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_a_missing_script_is_listed(self):
        os.remove(os.path.join(self.root, "scripts", "maintain.sh"))
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("lifecycle maintain script scripts/maintain.sh does not exist", err)

    def test_a_non_executable_script_is_listed(self):
        os.chmod(os.path.join(self.root, "scripts", "install.sh"), 0o644)
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("scripts/install.sh is not executable", err)

    def test_a_lifecycle_without_requires_engine_is_listed(self):
        with open(os.path.join(self.root, "source.toml"), "w") as f:
            f.write('name = "t"\ncontract = %d\n' % ENGINE_CONTRACT)
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares lifecycle: but source.toml has no requires-engine", err)

    def test_a_bundle_without_a_lifecycle_gains_no_problem(self):
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        rc, _out, err = run_check("--dir", _bundle(other), "spec-driven")
        self.assertEqual(rc, 0, err)


class TestDispositionChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)
        self.assertNotIn("  abandoned  abandoned", _drop_disposition(self.root))

    def test_a_missing_disposition_fails_the_check_naming_workflow_and_outcome(self):
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        line = (
            "step 'code-await-merge': pr_close outcome 'abandoned' closes the item but "
            "declares no disposition")
        lines = [x for x in err.splitlines() if line in x]
        self.assertEqual(len(lines), 1, err)
        self.assertTrue(lines[0].startswith("spec-driven: " + line), err)

    def test_an_undeclared_edge_outcome_fails_the_check(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        self.assertIn("edges:\n", text)
        with open(path, "w") as f:
            f.write(text.replace("edges:\n", "edges:\n  cleanup  done\n", 1))
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("spec-driven: step 'cleanup': edge outcome 'done'", err)

    def test_json_lists_the_disposition_problem(self):
        rc, out, _err = run_check("--dir", self.root, "spec-driven", "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(
            [stage for stage, _message in json.loads(out)["disposition_problems"]],
            ["code-await-merge", "spec-await-merge"])


class TestWorkflowCheckDirRunCount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)

    def _declare(self, *lines):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path, "a") as f:
            f.write("\nrun-count:\n%s" % "".join("  %s\n" % line for line in lines))

    def _refused(self, *lines):
        self._declare(*lines)
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        return err

    def test_accepts_a_valid_run_count_block(self):
        self._declare("write-code  review-code rejected")

        rc, _out, err = run_check("--dir", self.root, "spec-driven")

        self.assertEqual(rc, 0, err)

    def test_refuses_a_run_count_for_an_unknown_stage(self):
        err = self._refused("nope  review-code rejected")

        self.assertIn("run-count: 'nope': stage is not one this workflow runs", err)

    def test_refuses_a_run_count_counting_an_unknown_stage(self):
        err = self._refused("write-code  nope rejected")

        self.assertIn("counted stage 'nope' is not one this workflow runs", err)

    def test_refuses_a_run_count_outcome_the_counted_stage_does_not_declare(self):
        err = self._refused("write-code  review-code bogus")

        self.assertIn("counted stage 'review-code' declares no outcome 'bogus'", err)

    def test_refuses_a_stage_declared_twice_in_run_count(self):
        err = self._refused("write-code  review-code rejected", "write-code  watch-ci ci-failed")

        self.assertIn("declares stage 'write-code' more than once", err)

    def test_json_lists_the_run_count_problem(self):
        self._declare("write-code  review-code bogus")

        rc, out, _err = run_check("--dir", self.root, "spec-driven", "--json")

        self.assertEqual(rc, 1)
        self.assertEqual(
            [stage for stage, _message in json.loads(out)["run_count_problems"]], ["write-code"])


class TestWorkflowCheckDirUnknownHook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)

    def test_a_misspelled_hook_fails_naming_the_file_line_and_hook_once(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        self.assertIn("hooks:\n", text)
        with open(path, "w") as f:
            f.write(text.replace("hooks:\n", "hooks:\n  on_pr_mrege  code-await-merge  merged\n", 1))
        rc, out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1, err)
        self.assertIn("spec-driven: FAILED", out)
        message = "workflows/spec-driven.md line %d: unknown hook 'on_pr_mrege'" % _line_of(
            self.root, "on_pr_mrege")
        self.assertEqual(err.count(message), 1, err)


class TestWorkflowCheckDirUnknownHeading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)

    def test_a_misspelled_hooks_heading_fails_naming_the_file_line_and_heading_once(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        self.assertIn("\nhooks:\n", text)
        with open(path, "w") as f:
            f.write(text.replace("\nhooks:\n", "\nhook:\n", 1))
        rc, out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1, err)
        self.assertIn("spec-driven: FAILED", out)
        line = _line_of(self.root, "hook:")
        message = "workflows/spec-driven.md line %d: unknown section heading 'hook:'" % line
        self.assertEqual(err.count(message), 1, err)


class TestWorkflowCheckDirUnknownFrontMatterKey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)

    def test_a_misspelled_schedule_key_fails_naming_the_file_line_and_key_once(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write("---\nschedul:\n  every: 1h\n---\n" + text)
        rc, out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1, err)
        self.assertIn("spec-driven: FAILED", out)
        message = (
            "workflows/spec-driven.md line 2: unknown front-matter key 'schedul' "
            "(did you mean 'schedule:'?)")
        self.assertEqual(err.count(message), 1, err)


class TestPinnedCheckNamesEveryProblem(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = _bundle(self.tmp)
        container = _Container()
        container.workflow_source = DirWorkflowSource(self.root)
        cli.set_container(container)
        self.pin = format_pin(DIR_ORIGIN, "spec-driven", DIR_SHA)

    def _edit(self, relative, old, new):
        path = os.path.join(self.root, relative)
        with open(path) as f:
            text = f.read()
        self.assertIn(old, text)
        with open(path, "w") as f:
            f.write(text.replace(old, new, 1))

    def _add_hook(self, line):
        self._edit("workflows/spec-driven.md", "hooks:\n", "hooks:\n  %s\n" % line)

    def _assert_named(self, prefix, key):
        rc, out, err = run_check(self.pin)
        self.assertEqual(rc, 1, err)
        self.assertIn("FAILED", out)
        self.assertTrue(any(x.startswith(prefix) for x in err.splitlines()), err)
        rc, out, _err = run_check(self.pin, "--json")
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(out)[key], out)

    def test_an_unknown_heading_is_named_with_file_and_line(self):
        self._edit("workflows/spec-driven.md", "\nhooks:\n", "\nhook:\n")
        line = _line_of(self.root, "hook:")
        self._assert_named(
            "workflows/spec-driven.md line %d: unknown section heading 'hook:'" % line,
            "unknown_headings")

    def test_an_unknown_front_matter_key_is_named_with_file_and_line(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write("---\nschedul: x\n---\n" + text)
        self._assert_named(
            "workflows/spec-driven.md line 2: unknown front-matter key 'schedul'",
            "unknown_front_matter_keys")

    def test_a_colonless_scalar_key_is_named_with_file_line_and_fix(self):
        self._edit("workflows/spec-driven.md", "\nhooks:\n", "\nrequires repo\n\nhooks:\n")
        line = _line_of(self.root, "requires repo")
        self._assert_named(
            "workflows/spec-driven.md line %d: 'requires repo' has no colon "
            "(did you mean `requires: repo`?)" % line,
            "colonless_keys")

    def test_an_unknown_hook_is_named_with_file_and_line(self):
        self._add_hook("on_pr_mrege  code-await-merge  merged")
        line = _line_of(self.root, "on_pr_mrege")
        self._assert_named(
            "workflows/spec-driven.md line %d: unknown hook 'on_pr_mrege'" % line,
            "unknown_hooks")

    def test_a_presents_problem_is_named(self):
        self._edit("steps/write-code.md", "---\n", "---\npresents: pr\n")
        self._assert_named(
            "step 'write-code': presents is only for human steps", "presents_problems")

    def test_a_detail_problem_is_named(self):
        self._edit("steps/write-code.md", "---\n", "---\ndetail: [nonsense]\n")
        self._assert_named(
            "step 'write-code': detail 'nonsense' is not a known name", "detail_problems")

    def test_a_principal_output_problem_is_named_for_its_step(self):
        self._edit("steps/write-code.md", "---\n", "---\nprincipal-output: NOT_VALID\n")
        self._assert_named(
            "step 'write-code': principal-output 'NOT_VALID' must match",
            "principal_output_problems")

    def test_a_principal_output_problem_of_a_phase_is_named_without_a_step(self):
        self._edit(
            "workflows/spec-driven.md", "hooks:\n",
            "phase:\n  write-code  code\n  code-open-pr  code\n\nhooks:\n")
        rc, _out, err = run_check(self.pin)
        self.assertEqual(rc, 1)
        self.assertTrue(
            any(x.startswith("phase 'code' carries a PR") for x in err.splitlines()), err)

    def test_a_feedback_route_problem_is_named(self):
        self._add_hook("pr_feedback_route  write-code  nope  changes")
        self._assert_named(
            "step 'write-code': pr_feedback_route 'nope': ", "feedback_route_problems")

    def test_a_malformed_hook_is_named(self):
        self._add_hook("pr_feedback_route  write-code")
        self._assert_named(
            "step 'write-code': pr_feedback_route has 1 token(s), needs at least",
            "malformed_hook_occurrences")


class TestDispositionValueChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        self.assertIn("  abandoned  abandoned", text)
        with open(path, "w") as f:
            f.write(text.replace("  abandoned  abandoned", "  abandoned  dropped"))

    def test_an_unknown_value_fails_the_check_naming_workflow_outcome_and_value(self):
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1)
        line = "outcome 'abandoned': disposition 'dropped' is not one of: completed, abandoned"
        self.assertEqual(
            [x for x in err.splitlines() if line in x], ["spec-driven: " + line], err)

    def test_json_lists_the_unknown_value(self):
        rc, out, _err = run_check("--dir", self.root, "spec-driven", "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(
            [outcome for outcome, _message in json.loads(out)["disposition_value_problems"]],
            ["abandoned"])


class TestWorkflowCheckDirNamesEachProblemOnce(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.root = _bundle(self.tmp)

    def _edit(self, relative, old, new):
        path = os.path.join(self.root, relative)
        with open(path) as f:
            text = f.read()
        self.assertIn(old, text)
        with open(path, "w") as f:
            f.write(text.replace(old, new, 1))

    def _add_hook(self, line):
        self._edit("workflows/spec-driven.md", "hooks:\n", "hooks:\n  %s\n" % line)

    def _assert_named_once(self, fragment):
        for extra in ((), ("--graph",)):
            rc, _out, err = run_check("--dir", self.root, "spec-driven", *extra)
            self.assertEqual(rc, 1, err)
            lines = [x for x in err.splitlines() if fragment in x]
            self.assertEqual(len(lines), 1, err)
            self.assertTrue(lines[0].startswith("spec-driven: "), err)

    def test_a_presents_problem(self):
        self._edit("steps/write-code.md", "---\n", "---\npresents: pr\n")
        self._assert_named_once("presents is only for human steps")

    def test_a_detail_problem(self):
        self._edit("steps/write-code.md", "---\n", "---\ndetail: [nonsense]\n")
        self._assert_named_once("detail 'nonsense' is not a known name")

    def test_a_principal_output_problem(self):
        self._edit("steps/write-code.md", "---\n", "---\nprincipal-output: NOT_VALID\n")
        self._assert_named_once("principal-output 'NOT_VALID' must match")

    def test_a_feedback_route_problem(self):
        self._add_hook("pr_feedback_route  write-code  nope  changes")
        self._assert_named_once("nope is not an outcome of write-code")

    def test_a_malformed_hook(self):
        self._add_hook("pr_feedback_route  write-code")
        self._assert_named_once("has 1 token(s), needs at least")

    def test_a_graph_that_does_not_parse(self):
        self._edit("workflows/spec-driven.md", "edges:\n", "edges:\n  lonely\n")
        self._assert_named_once("lonely")

    def _assert_include_named_once(self, name, location):
        for extra in ((), ("--graph",)):
            rc, _out, err = run_check("--dir", self.root, "spec-driven", *extra)
            self.assertEqual(rc, 1, err)
            lines = [x for x in err.splitlines() if re.search(r"(@include |fragment ')%s\b" % name, x)]
            self.assertEqual(len(lines), 1, err)
            self.assertIn(location, lines[0])

    def test_a_missing_step_include(self):
        _break(self.root)
        self._assert_include_named_once("nonexistent-frag", "steps/cleanup.md line")

    def _add_fragment(self, name, body):
        os.makedirs(os.path.join(self.root, "fragments"), exist_ok=True)
        with open(os.path.join(self.root, "fragments", "%s.md" % name), "w") as f:
            f.write(body)

    def _include_from_cleanup(self, name):
        with open(os.path.join(self.root, "steps", "cleanup.md"), "a") as f:
            f.write("\n@include %s\n" % name)

    def test_a_missing_nested_include(self):
        self._include_from_cleanup("outer")
        self._add_fragment("outer", "a\n\n@include gone\n")
        self._assert_include_named_once("gone", "fragments/outer.md line 3")

    def test_an_include_cycle(self):
        self._include_from_cleanup("first")
        self._add_fragment("first", "@include second\n")
        self._add_fragment("second", "@include first\n")
        self._assert_include_named_once("first", "fragments/second.md line 1")

    def test_a_composition_problem_is_still_named(self):
        self._edit("steps/write-code.md", "accepts:\n", "accepts:\n  nonsense: required\n")
        rc, _out, err = run_check("--dir", self.root, "spec-driven")
        self.assertEqual(rc, 1, err)
        self.assertEqual(
            len([x for x in err.splitlines() if x.startswith("composition: ")]), 1, err)

    def test_each_workflow_of_a_bundle_names_its_own_problem_once(self):
        shutil.copy(
            os.path.join(self.root, "workflows", "spec-driven.md"),
            os.path.join(self.root, "workflows", "other.md"),
        )
        self._edit("steps/write-code.md", "---\n", "---\npresents: pr\n")
        rc, _out, err = run_check("--dir", self.root)
        self.assertEqual(rc, 1, err)
        lines = [x for x in err.splitlines() if "presents is only for human steps" in x]
        self.assertEqual(
            [x.split(":")[0] for x in lines], ["other", "spec-driven"], err)


class TestWorkflowCheckDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.container = _Container()
        cli.set_container(self.container)

    def test_the_support_library_passes_as_written(self):
        rc, _out, err = run_check("--dir", str(LIBRARY))
        self.assertEqual(rc, 0, err)

    def test_valid_bundle_passes(self):
        rc, _out, err = run_check("--dir", _bundle(self.tmp), "spec-driven")
        self.assertEqual(rc, 0, err)

    def _require(self, requirement):
        root = _bundle(self.tmp)
        with open(os.path.join(root, "source.toml"), "a") as f:
            f.write('requires-engine = "%s"\n' % requirement)
        return root

    def test_unmet_engine_requirement_is_listed_among_the_problems(self):
        rc, _out, err = run_check("--dir", self._require(">=0.7.0"), "spec-driven")
        self.assertNotEqual(rc, 0)
        self.assertIn(">=0.7.0", err)
        self.assertIn("0.6.319", err)

    def test_met_engine_requirement_passes(self):
        rc, _out, err = run_check("--dir", self._require(">=0.6.318,<0.7.0"), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_missing_fragment_fails_with_the_does_not_resolve_message(self):
        _bundle(self.tmp)
        _break(self.tmp)
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("steps/cleanup.md line 4: @include nonexistent-frag does not resolve", err)

    def _write_binary_fragment(self, name):
        os.makedirs(os.path.join(self.tmp, "fragments"), exist_ok=True)
        with open(os.path.join(self.tmp, "fragments", "%s.md" % name), "wb") as f:
            f.write(b"\xff not utf-8\n")

    def test_a_non_utf8_fragment_is_reported_and_the_rest_is_still_checked(self):
        _bundle(self.tmp)
        _break(self.tmp)
        self._write_binary_fragment("unused")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("fragments/unused.md: could not decode as UTF-8", err)
        self.assertIn("can't decode byte 0xff", err)
        self.assertIn("steps/cleanup.md line 4: @include nonexistent-frag does not resolve", err)

    def test_an_included_non_utf8_fragment_is_reported_without_a_traceback(self):
        self._set_step("Do it.\n\n@include binary\n")
        self._write_binary_fragment("binary")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("fragments/binary.md: could not decode as UTF-8", err)
        self.assertNotIn("does not resolve", err)

    def _write_binary(self, *parts):
        with open(os.path.join(self.tmp, *parts), "wb") as f:
            f.write(b"\xff not utf-8\n")

    def _assert_reported_once(self, path, *args):
        rc, _out, err = run_check("--dir", self.tmp, *args)
        self.assertEqual(rc, 1)
        self.assertIn("%s: could not decode as UTF-8" % path, err)
        self.assertEqual(err.count("can't decode byte 0xff"), 1, err)
        return err

    def test_a_non_utf8_source_toml_is_reported_without_a_traceback(self):
        _bundle(self.tmp)
        self._write_binary("source.toml")
        self._assert_reported_once("source.toml", "spec-driven")

    def test_a_non_utf8_step_is_reported_without_a_traceback(self):
        _bundle(self.tmp)
        self._write_binary("steps", "cleanup.md")
        self._assert_reported_once("steps/cleanup.md", "spec-driven")

    def test_a_non_utf8_workflow_is_reported_and_the_rest_is_still_checked(self):
        _bundle(self.tmp)
        _break(self.tmp)
        self._write_binary("workflows", "binary.md")
        rc, out, err = run_check("--dir", self.tmp)
        self.assertEqual(rc, 1)
        self.assertIn("workflows/binary.md: could not decode as UTF-8", err)
        self.assertIn("steps/cleanup.md line 4: @include nonexistent-frag does not resolve", err)
        self.assertIn("spec-driven: FAILED", out)

    def test_naming_a_non_utf8_workflow_reports_it_as_unreadable_not_missing(self):
        _bundle(self.tmp)
        self._write_binary("workflows", "spec-driven.md")
        err = self._assert_reported_once("workflows/spec-driven.md", "spec-driven")
        self.assertNotIn("not found", err)

    def test_every_unreadable_file_is_reported_when_source_toml_is_one_of_them(self):
        _bundle(self.tmp)
        self._write_binary("source.toml")
        self._write_binary("steps", "cleanup.md")
        self._write_binary("workflows", "spec-driven.md")
        rc, _out, err = run_check("--dir", self.tmp)
        self.assertEqual(rc, 1)
        for path in ("source.toml", "steps/cleanup.md", "workflows/spec-driven.md"):
            self.assertIn("%s: could not decode as UTF-8" % path, err)

    def _set_step(self, body, role="cleanup"):
        _bundle(self.tmp)
        path = os.path.join(self.tmp, "steps", "%s.md" % role)
        with open(path) as f:
            text = f.read()
        head = text.split("---")[1]
        with open(path, "w") as f:
            f.write("---%s---\n%s" % (head, body))

    def test_restarted_list_fails_naming_file_and_line(self):
        self._set_step("1. a\n2. b\n\n1. c\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("steps/cleanup.md line 5: top-level list item 1 follows 2", err)

    def test_indented_include_fails_naming_file_and_line(self):
        self._set_step("Do it.\n  @include plain-language\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("steps/cleanup.md line 3: @include plain-language is indented", err)

    def test_unresolvable_include_fails_naming_file_and_line(self):
        self._set_step("Do it.\n\n@include nonexistent-frag\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("steps/cleanup.md line 4: @include nonexistent-frag does not resolve", err)

    def test_sound_include_and_nested_list_pass(self):
        self._set_step("1. a\n  1. nested\n2. b\n\n@include plain-language\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_an_undeclared_done_outcome_fails_naming_file_line_outcome_and_declared(self):
        self._set_step("Do it.\n\nRun `lc done STEP nope`.\n", role="write-code")
        with open(os.path.join(self.tmp, "steps", "write-code.md")) as f:
            lines = f.read().splitlines()
        line = next(n for n, text in enumerate(lines, 1) if "lc done STEP nope" in text)
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn(
            "steps/write-code.md line %d: outcome nope is not declared "
            "(spec-driven/write-code declares done): lc done STEP nope" % line, err)

    def test_a_shared_step_outcome_missing_at_one_stage_fails(self):
        self._set_step("Run `lc done STEP merged`.\n", role="await-merge")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("spec-driven/spec-await-merge declares changes, spec-merged", err)
        self.assertNotIn("code-await-merge", err)

    def test_a_shared_step_outcome_every_stage_declares_passes(self):
        self._set_step("Run `lc done STEP changes`.\n", role="await-merge")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_done_calls_that_are_not_step_outcomes_are_not_judged(self):
        self._set_step(
            "Run `lc done STEP <outcome>`, `lc done ITEM abandoned`, "
            "`lc done WATCHED nope` or `lc done <id> nope`.\n", role="write-code")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_a_stage_that_declares_no_outcomes_accepts_any(self):
        self._set_step("Run `lc done STEP anything`.\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def _add_fragment(self, name, body="local\n"):
        os.makedirs(os.path.join(self.tmp, "fragments"), exist_ok=True)
        with open(os.path.join(self.tmp, "fragments", "%s.md" % name), "w") as f:
            f.write(body)

    def _check_fails(self):
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        return err

    def _check_fragment(self, body, **others):
        self._set_step("Do it.\n\n@include x\n", role="write-code")
        self._add_fragment("x", body)
        for name, text in others.items():
            self._add_fragment(name, text)
        return run_check("--dir", self.tmp, "spec-driven")

    def test_an_indented_include_in_a_fragment_names_the_fragment_file_and_line(self):
        rc, _out, err = self._check_fragment("a\n\n  @include plain-language\n")
        self.assertEqual(rc, 1)
        self.assertIn("fragments/x.md line 3: @include plain-language is indented", err)

    def test_a_mid_line_include_in_a_nested_fragment_fails(self):
        rc, _out, err = self._check_fragment("@include y\n", y="text @include plain-language\n")
        self.assertEqual(rc, 1)
        self.assertIn("fragments/y.md line 1: @include plain-language is mid-line", err)

    def test_text_directly_above_an_include_in_a_fragment_fails(self):
        rc, _out, err = self._check_fragment(
            "---\nk: v\n---\n\nintro\n@include plain-language\n")
        self.assertEqual(rc, 1)
        self.assertIn(
            "fragments/x.md line 6: @include plain-language has text directly above it", err)

    def test_an_include_on_the_first_body_line_of_a_fragment_passes(self):
        rc, _out, err = self._check_fragment("---\nk: v\n---\n@include plain-language\n")
        self.assertEqual(rc, 0, err)

    def test_list_numbering_is_not_checked_in_a_fragment(self):
        rc, _out, err = self._check_fragment("2. a\n5. b\n")
        self.assertEqual(rc, 0, err)

    def test_a_fenced_include_layout_in_a_fragment_passes(self):
        rc, _out, err = self._check_fragment(
            "```\nintro\n@include plain-language\n  @include plain-language\n"
            "text @include plain-language\n```\n")
        self.assertEqual(rc, 0, err)

    def test_include_layout_in_an_unreached_fragment_is_not_checked(self):
        self._set_step("Do it.\n", role="write-code")
        self._add_fragment("x", "a\n\n  @include plain-language\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_a_fragments_layout_and_include_problems_print_once_in_line_order(self):
        rc, _out, err = self._check_fragment("  @include plain-language\n\n@include gone\n")
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("fragments/x.md line 3: @include gone does not resolve"), 1)
        self.assertLess(
            err.index("fragments/x.md line 1: @include plain-language is indented"),
            err.index("fragments/x.md line 3: @include gone"))

    def test_a_bad_call_in_a_fragment_names_the_fragment_file_and_line(self):
        self._set_step("Do it.\n\n@include x\n", role="write-code")
        self._add_fragment(
            "x", "---\nname: x\nphase: p\n---\n\nintro\n`lc set STEP --branch b`\n")
        self.assertIn("fragments/x.md line 7", self._check_fails())

    def test_an_unknown_field_in_a_nested_fragment_fails(self):
        self._set_step("Do it.\n\n@include x\n")
        self._add_fragment("x", "@include y\n")
        self._add_fragment("y", "Take `.parent` as ITEM.\n")
        self.assertIn("fragments/y.md line 1", self._check_fails())

    def test_an_outcome_in_a_fragment_is_judged_against_every_step_that_includes_it(self):
        self._set_step("Do it.\n\n@include x\n", role="write-code")
        path = os.path.join(self.tmp, "steps", "await-merge.md")
        with open(path, "a") as f:
            f.write("\n@include x\n")
        self._add_fragment("x", "Run `lc done STEP changes`.\n")
        err = self._check_fails()
        self.assertIn("fragments/x.md line 1", err)
        self.assertIn("spec-driven/write-code declares done", err)

    def test_a_fragment_no_step_includes_is_not_checked(self):
        self._set_step("Do it.\n")
        self._add_fragment("x", "`lc set STEP --branch b`\n")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_an_origin_fragment_is_checked_in_place_of_the_engine_one(self):
        self._set_step("Do it.\n\n@include plain-language\n")
        self._add_fragment("plain-language", "`lc set STEP --branch b`\n")
        err = self._check_fails()
        self.assertIn("fragments/plain-language.md line 1", err)
        self.assertNotIn("engine fragments/", err)

    def test_a_missing_nested_include_names_the_fragment_line(self):
        self._set_step("Do it.\n\n@include x\n")
        self._add_fragment("x", "a\n\n@include gone\n")
        self.assertIn(
            "fragments/x.md line 3: @include gone does not resolve", self._check_fails())

    def test_a_nested_include_cycle_names_the_fragment_line(self):
        self._set_step("Do it.\n\n@include x\n")
        self._add_fragment("x", "@include y\n")
        self._add_fragment("y", "@include x\n")
        self.assertIn(
            "fragments/y.md line 1: @include x forms a cycle: x -> y -> x",
            self._check_fails())

    def test_origin_fragment_resolves(self):
        self._set_step("Do it.\n\n@include x\n")
        self._add_fragment("x")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_include_in_neither_place_names_both_sources(self):
        self._set_step("Do it.\n@include y\n")
        self._add_fragment("x")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("@include y does not resolve in a pinned bundle", err)
        self.assertIn("available fragments: plain-language, x", err)

    def test_mixed_includes_report_only_the_missing_one(self):
        self._set_step("Do it.\n\n@include x\n@include y\n")
        self._add_fragment("x")
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("@include y does not resolve", err)
        self.assertNotIn("@include x does not resolve", err)

    def test_missing_source_toml_refuses_naming_it(self):
        _bundle(self.tmp)
        os.remove(os.path.join(self.tmp, "source.toml"))
        rc, _out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("source.toml", err)

    def test_missing_workflows_dir_refuses_naming_it(self):
        _bundle(self.tmp)
        shutil.rmtree(os.path.join(self.tmp, "workflows"))
        rc, _out, err = run_check("--dir", self.tmp)
        self.assertEqual(rc, 1)
        self.assertIn("workflows", err)

    def test_qualified_name_with_dir_refuses(self):
        rc, _out, err = run_check("--dir", _bundle(self.tmp), "origin/spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("bare name", err)

    def test_neither_workflow_nor_dir_refuses(self):
        rc, _out, err = run_check()
        self.assertEqual(rc, 1)
        self.assertIn("--dir", err)

    def test_omitting_the_name_checks_every_workflow_and_reports_the_failing_one(self):
        _bundle(self.tmp)
        shutil.copy(
            os.path.join(self.tmp, "workflows", "spec-driven.md"),
            os.path.join(self.tmp, "workflows", "broken.md"),
        )
        with open(os.path.join(self.tmp, "workflows", "broken.md"), "a") as f:
            f.write("\nnodes:\n  ghost-node  no-such-step-file\n")
        rc, out, err = run_check("--dir", self.tmp)
        self.assertEqual(rc, 1, err)
        self.assertIn("spec-driven: ok", out)
        self.assertIn("broken: FAILED", out)

    def test_omitting_the_name_passes_when_every_workflow_is_valid(self):
        rc, out, err = run_check("--dir", _bundle(self.tmp))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("FAILED", out)

    def test_a_passing_check_prints_only_the_result_line(self):
        rc, out, err = run_check("--dir", _bundle(self.tmp), "spec-driven")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "spec-driven: ok\n")

    def test_a_passing_check_of_several_workflows_prints_one_line_each(self):
        _bundle(self.tmp)
        shutil.copy(
            os.path.join(self.tmp, "workflows", "spec-driven.md"),
            os.path.join(self.tmp, "workflows", "other.md"),
        )
        rc, out, err = run_check("--dir", self.tmp)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "other: ok\nspec-driven: ok\n")

    def test_graph_prints_the_graph(self):
        rc, out, err = run_check("--dir", _bundle(self.tmp), "spec-driven", "--graph")
        self.assertEqual(rc, 0, err)
        self.assertIn("entry steps:", out)
        self.assertIn("-> ", out)
        self.assertNotIn("spec-driven: ok", out)

    def test_graph_of_several_workflows_prints_headers_and_results(self):
        _bundle(self.tmp)
        shutil.copy(
            os.path.join(self.tmp, "workflows", "spec-driven.md"),
            os.path.join(self.tmp, "workflows", "other.md"),
        )
        rc, out, err = run_check("--dir", self.tmp, "--graph")
        self.assertEqual(rc, 0, err)
        self.assertIn("== other ==", out)
        self.assertIn("entry steps:", out)
        self.assertIn("spec-driven: ok", out)

    def test_a_bundle_problem_fails_the_result_line_and_is_written_to_stderr(self):
        _break(_bundle(self.tmp))
        rc, out, err = run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "spec-driven: FAILED\n")
        self.assertIn("nonexistent-frag", err)

    def test_a_bundle_problem_fails_every_result_line_under_graph(self):
        self._require(">=0.7.0")
        shutil.copy(
            os.path.join(self.tmp, "workflows", "spec-driven.md"),
            os.path.join(self.tmp, "workflows", "other.md"),
        )
        rc, out, err = run_check("--dir", self.tmp, "--graph")
        self.assertEqual(rc, 1)
        self.assertIn("other: FAILED", out)
        self.assertIn("spec-driven: FAILED", out)
        self.assertNotIn(": ok", out)
        self.assertIn(">=0.7.0", err)

    def test_json_for_one_workflow_keeps_the_pinned_shape(self):
        rc, out, _err = run_check("--dir", _bundle(self.tmp), "spec-driven", "--json")
        self.assertEqual(rc, 0)
        self.assertIn("owner", json.loads(out))

    def test_json_for_several_workflows_is_keyed_by_name(self):
        _bundle(self.tmp)
        shutil.copy(
            os.path.join(self.tmp, "workflows", "spec-driven.md"),
            os.path.join(self.tmp, "workflows", "other.md"),
        )
        rc, out, _err = run_check("--dir", self.tmp, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(json.loads(out)), ["other", "spec-driven"])

    def test_writes_nothing_to_the_store(self):
        _bundle(self.tmp)
        before = copy.deepcopy(vars(self.container.store))
        run_check("--dir", self.tmp, "spec-driven")
        self.assertEqual(vars(self.container.store), before)


class TestWorkerMayCheckDir(unittest.TestCase):
    def test_only_check_with_dir_is_permitted(self):
        self.assertTrue(worker_permitted("workflow", cli._workflow_flags(["check", "--dir", "."])))
        self.assertTrue(worker_permitted(
            "workflow", cli._workflow_flags(["check", "spec-driven", "--dir", "."])))

    def test_every_other_workflow_form_is_refused(self):
        for args in (
            ["check", "o/spec-driven"], ["add", "url"], ["upgrade"], ["rm", "o"],
            ["init", "n"], ["describe", "o/n"], ["simulate", "o/n"], [],
        ):
            self.assertFalse(worker_permitted("workflow", cli._workflow_flags(args)), args)

    def test_workflow_list_is_permitted(self):
        self.assertTrue(worker_permitted("workflow", cli._workflow_flags(["list"])))

    def test_unparseable_workflow_args_are_refused(self):
        with redirect_stderr(io.StringIO()):
            flags = cli._workflow_flags(["bogus"])
        self.assertFalse(worker_permitted("workflow", flags))

    def test_refusal_message_names_the_permitted_form(self):
        self.assertIn("workflow check --dir", worker_refusal_message("rm"))


class TestWorkflowCheckDirRetiredStackShapeHook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())
        self.addCleanup(cli.set_container, None)
        self.root = _bundle(self.tmp)

    def test_a_bundle_declaring_the_retired_stack_shape_hook_passes(self):
        path = os.path.join(self.root, "workflows", "spec-driven.md")
        with open(path) as f:
            body = f.read()
        body = body.replace(
            "edges:\n", "edges:\n  code-await-merge  stack-shape  review-conflict\n", 1)
        body = body.replace(
            "hooks:\n", "hooks:\n  pr_stack_shape  code-await-merge  stack-shape\n", 1)
        self.assertIn("code-await-merge  stack-shape  review-conflict", body)
        self.assertIn("pr_stack_shape  code-await-merge  stack-shape", body)
        with open(path, "w") as f:
            f.write(body)

        rc, out, err = run_check("--dir", self.root)

        self.assertEqual(rc, 0, err)
        self.assertIn("spec-driven: ok", out)

if __name__ == "__main__":
    unittest.main()


class TestScheduleNeedsRequiresEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _build(self, schedule, requires):
        root = _bundle(self.tmp)
        wf = os.path.join(root, "workflows", "spec-driven.md")
        if schedule:
            with open(wf) as f:
                text = f.read()
            with open(wf, "w") as f:
                f.write("---\nschedule:\n  cron: 0 9 * * 1\n  guard: materials-changed\n---\n" + text)
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_a_schedule_without_requires_engine_is_reported(self):
        rc, _out, err = run_check("--dir", self._build(True, False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn(
            "workflow spec-driven declares schedule: but source.toml has no requires-engine; "
            "older engines would ignore it", err)

    def test_a_schedule_with_requires_engine_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build(True, True), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_no_schedule_and_no_requires_engine_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build(False, False), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_requires_engine_without_a_schedule_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build(False, True), "spec-driven")
        self.assertEqual(rc, 0, err)


class TestGithubKeyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _build(self, value, requires):
        root = _bundle(self.tmp)
        step = os.path.join(root, "steps", "write-code.md")
        with open(step) as f:
            text = f.read()
        with open(step, "w") as f:
            f.write(text.replace("---\n", "---\ngithub: %s\n" % value, 1))
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_heavy_with_requires_engine_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build("heavy", True), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_any_other_value_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("heavey", True), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares github: 'heavey'; the only accepted value is heavy", err)

    def test_the_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("heavy", False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares github: but source.toml has no requires-engine", err)

    def test_the_support_library_bundle_has_no_github_key(self):
        rc, _out, err = run_check("--dir", _bundle(self.tmp), "spec-driven")
        self.assertEqual(rc, 0, err)


class TestAlwaysRunKeyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _build(self, value, requires):
        root = _bundle(self.tmp)
        step = os.path.join(root, "steps", "write-code.md")
        with open(step) as f:
            text = f.read()
        with open(step, "w") as f:
            f.write(text.replace("---\n", "---\nalways-run: %s\n" % value, 1))
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_true_with_requires_engine_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build("true", True), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_any_other_value_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("yes", True), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares always-run: 'yes'; the only accepted value is true", err)

    def test_the_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("true", False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares always-run: but source.toml has no requires-engine", err)


class TestEffortKeyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _build(self, value, requires=True, model=True):
        root = _bundle(self.tmp)
        step = os.path.join(root, "steps", "write-code.md")
        with open(step) as f:
            text = f.read()
        if not model:
            text = text.replace("model: sonnet\n", "")
        with open(step, "w") as f:
            f.write(text.replace("---\n", "---\neffort: %s\n" % value, 1))
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_a_valid_level_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build("low"), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_an_invalid_level_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("extreme"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares effort: 'extreme'", err)

    def test_a_step_without_model_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("low", model=False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares effort: but has no model:", err)

    def test_the_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("low", requires=False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares effort: but source.toml has no requires-engine", err)


class TestPrincipalOutputKeyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _declare(self, root, stages_values):
        for stage, value in stages_values.items():
            step = os.path.join(root, "steps", stage + ".md")
            with open(step) as f:
                text = f.read()
            with open(step, "w") as f:
                f.write(text.replace("---\n", "---\nprincipal-output: %s\n" % value, 1))

    def _phase(self, root):
        spec = ("spec-writer", "spec-open-pr", "spec-await-merge")
        code = (
            "write-code", "code-open-pr", "watch-ci", "review-code", "code-await-merge",
            "resolve-conflict", "handle-feedback", "cleanup", "review-ci")
        block = "\nphase:\n" + "".join(
            "  %s  %s\n" % (stage, name)
            for name, stages in (("spec", spec), ("code", code)) for stage in stages)
        path = os.path.join(root, "workflows", "spec-driven.md")
        with open(path) as f:
            text = f.read()
        text = text.replace("  pr_feedback           spec-await-merge  handle-feedback\n", "")
        with open(path, "w") as f:
            f.write(text + block)

    def _build(self, stages_values, requires=True):
        root = _bundle(self.tmp)
        self._phase(root)
        self._declare(root, stages_values)
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_the_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build({"write-code": "code"}, requires=False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares principal-output: but source.toml has no requires-engine", err)

    def test_a_bundle_declaring_nothing_is_refused_naming_the_stages(self):
        rc, _out, err = run_check("--dir", self._build({}), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("none of its stages declares principal-output", err)
        self.assertIn("write-code", err)

    def test_a_pr_phase_with_two_different_values_names_both_stages(self):
        root = self._build({"write-code": "code", "review-code": "spec"})
        rc, _out, err = run_check("--dir", root, "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("disagree on principal-output", err)
        self.assertIn("write-code: code", err)
        self.assertIn("review-code: spec", err)


class TestStepConfigKeyChecks(TestAlwaysRunKeyChecks):
    def _build(self, value, requires):
        root = _bundle(self.tmp)
        step = os.path.join(root, "steps", "write-code.md")
        with open(step) as f:
            text = f.read()
        with open(step, "w") as f:
            f.write(text.replace("---\n", "---\nconfig: %s\n" % value, 1))
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_true_with_requires_engine_reports_nothing(self):
        rc, _out, err = run_check("--dir", self._build("[]", True), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_any_other_value_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("[ghost]", True), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("lists config key 'ghost'", err)

    def test_the_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("[]", False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares config: but source.toml has no requires-engine", err)


class TestOutcomeMarkerKeyChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._count = iter(range(100))
        cli.set_container(_Container())

    def _build(self, step_file, line, requires=True):
        root = _bundle(os.path.join(self.tmp, str(next(self._count))))
        step = os.path.join(root, "steps", step_file + ".md")
        with open(step) as f:
            text = f.read()
        if text.startswith("---\n"):
            text = text.replace("---\n", "---\n%s\n" % line, 1)
        else:
            text = "---\n%s\n---\n%s" % (line, text)
        with open(step, "w") as f:
            f.write(text)
        if requires:
            with open(os.path.join(root, "source.toml"), "a") as f:
                f.write('requires-engine = ">=0.6.0"\n')
        return root

    def test_a_review_outcome_the_stage_can_emit_reports_nothing(self):
        rc, _out, err = run_check(
            "--dir", self._build("review-code", "review: done"), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_several_review_outcomes_the_stage_can_emit_report_nothing(self):
        rc, _out, err = run_check(
            "--dir", self._build("review-code", "review: done, rejected"), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_an_unbound_outcome_among_several_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build("review-code", "review: done, nope"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares review: nope, which is not an outcome", err)
        self.assertNotIn("review: done,", err)

    def test_a_terminal_outcome_written_without_a_target_counts(self):
        rc, _out, err = run_check(
            "--dir", self._build("await-merge", "sends-back: changes, merged"), "spec-driven")
        self.assertEqual(rc, 0, err)

    def test_an_empty_review_value_is_reported(self):
        rc, _out, err = run_check("--dir", self._build("review-code", "review:"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("step review-code declares an empty review:", err)

    def test_an_empty_sends_back_value_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build("await-merge", "sends-back:"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("step await-merge declares an empty sends-back:", err)

    def test_a_review_outcome_no_bound_stage_emits_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build("review-code", "review: approved"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares review: approved, which is not an outcome", err)

    def test_a_sends_back_outcome_no_bound_stage_emits_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build("await-merge", "sends-back: changes, nope"), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares sends-back: nope, which is not an outcome", err)

    def test_either_key_without_requires_engine_is_reported(self):
        rc, _out, err = run_check(
            "--dir", self._build("review-code", "review: done", requires=False), "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares review: but source.toml has no requires-engine", err)
        rc, _out, err = run_check(
            "--dir", self._build("await-merge", "sends-back: changes", requires=False),
            "spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("declares sends-back: but source.toml has no requires-engine", err)


class TestWorkflowCheckDirScriptStages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cli.set_container(_Container())

    def _check(self, **kwargs):
        write_script_bundle(self.tmp, **kwargs)
        return run_check("--dir", self.tmp, "build")

    def test_a_correct_script_stage_passes(self):
        rc, _out, err = self._check()
        self.assertEqual((rc, err), (0, ""))

    def test_a_missing_fixture_fails_naming_it(self):
        rc, _out, err = self._check(stage_fixture=None)
        self.assertNotEqual(rc, 0)
        self.assertIn("fixtures/poll.sh.json", err)

    def test_a_non_executable_script_fails_naming_it(self):
        rc, _out, err = self._check(poll_executable=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("not executable", err)

    def _include_plain_language(self):
        path = os.path.join(self.tmp, "steps", "poll.md")
        with open(path, "a") as f:
            f.write("\n@include plain-language\n")

    def test_a_missing_fixture_is_found_when_a_step_includes_an_engine_fragment(self):
        write_script_bundle(self.tmp, stage_fixture=None)
        self._include_plain_language()
        rc, _out, err = run_check("--dir", self.tmp, "build")
        self.assertNotEqual(rc, 0)
        self.assertIn("fixtures/poll.sh.json", err)

    def test_a_step_with_an_unknown_include_is_reported_naming_the_fragment(self):
        write_script_bundle(self.tmp)
        with open(os.path.join(self.tmp, "steps", "poll.md"), "a") as f:
            f.write("\n@include no-such-fragment\n")
        rc, _out, err = run_check("--dir", self.tmp, "build")
        self.assertNotEqual(rc, 0)
        self.assertIn("no-such-fragment", err)
