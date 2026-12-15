import unittest

from pathlib import Path

from lightcycle.adapters.workflow_bundle import parse_step, step_roles, workflow_text
from lightcycle.application.workflows.bundle_check import undeclared_target_message
from lightcycle.domain.contracts import ArtifactRequirement, FlowContracts, StepContract
from lightcycle.ports.workflow_bundle import StepPrompt
from lightcycle.domain.flow import Flow
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.workflows.front_matter_keys import WORKFLOW_KEYS
from lightcycle.domain.flow.hooks import (
    CI_FAILED_CAP,
    CI_FAILURE,
    CI_SUCCESS,
    HOOK_MIN_ARITY,
    MENTION_TOKEN,
    PR_CLOSE,
    PR_CONFLICT,
    PR_CONFLICT_CAP,
    PR_HEAD_MOVED,
    PR_CONFLICT_ESCALATE,
    PR_FEEDBACK,
    PR_MERGE,
    RETIRED_HOOKS,
    REVIEW_ROUNDS_CAP,
)
from tests.support.fake_fs import graph_text_from_metas

_ROOT = str(Path(__file__).resolve().parents[1] / "support" / "library")

CONTRACT_METAS = {
    "coder": {
        "step": "build",
        "accepts": {"spec": "required", "branch": "optional"},
        "produces": {"branch": "required"},
        "routes": {"done": "review"},
    },
    "reviewer": {
        "step": "review",
        "accepts": {"spec": "required", "branch": "required"},
        "routes": {"done": "open-pr", "rejected": "build"},
    },
    "pr-watcher": {
        "step": "open-pr",
        "accepts": {"branch": "required"},
        "produces": {"pr": "required"},
        "routes": {"done": "ready-merge", "ci-failed": "build"},
    },
}


def contracts(metas, provides=("spec",), disposition=None):
    graph = parse_graph(
        graph_text_from_metas(metas, provides=provides, disposition=disposition))
    return FlowContracts(Flow.from_graph(graph, metas), graph, metas)


class TestArtifactRequirement(unittest.TestCase):
    def test_from_block_required_is_the_default(self):
        reqs = ArtifactRequirement.from_block({"spec": "required", "branch": "optional"})
        self.assertEqual({(r.type, r.required) for r in reqs}, {("spec", True), ("branch", False)})

    def test_non_dict_block_is_empty(self):
        self.assertEqual(ArtifactRequirement.from_block(None), [])


class TestStepContract(unittest.TestCase):
    def test_required_optional_split(self):
        c = StepContract.from_meta({"accepts": {"spec": "required", "branch": "optional"}})
        self.assertEqual(c.required_inputs(), {"spec"})
        self.assertEqual(c.optional_inputs(), {"branch"})

    def test_produces(self):
        c = StepContract.from_meta({"produces": {"branch": "required"}})
        self.assertEqual(c.required_outputs(), {"branch"})

    def test_no_block_is_empty(self):
        self.assertEqual(StepContract.from_meta({}).required_inputs(), set())

    def test_missing_inputs(self):
        c = StepContract.from_meta({"accepts": {"spec": "required", "branch": "required"}})
        self.assertEqual(c.missing_inputs({"spec"}), {"branch"})

    def test_missing_outputs_required_by_target(self):
        c = StepContract.from_meta({"produces": {"pr": "required"}})
        target = StepContract.from_meta({"accepts": {"pr": "required"}})
        self.assertEqual(c.missing_outputs(set(), target), {"pr"})
        self.assertEqual(c.missing_outputs({"pr"}, target), set())

    def test_missing_outputs_no_target_demands_nothing(self):
        c = StepContract.from_meta({"produces": {"pr": "required"}})
        self.assertEqual(c.missing_outputs(set(), None), set())

    def test_missing_outputs_target_not_requiring_demands_nothing(self):
        c = StepContract.from_meta({"produces": {"pr": "required"}})
        target = StepContract.from_meta({})
        self.assertEqual(c.missing_outputs(set(), target), set())


class TestFlowContracts(unittest.TestCase):
    def test_well_formed_flow_is_ok(self):
        a = contracts(CONTRACT_METAS)
        self.assertTrue(a.ok())
        self.assertEqual(a.entries(), ["build"])
        self.assertIn("ready-merge", a.terminals())
        self.assertEqual(a.missing(), {})

    def test_entry_guarantee_satisfies_downstream_required_input(self):
        a = contracts(CONTRACT_METAS)
        d = a.as_dict()
        self.assertIn("spec", d["req"]["build"])
        self.assertEqual(d["missing"], {})

    def test_broken_composition_flagged(self):
        metas = {k: dict(v) for k, v in CONTRACT_METAS.items()}
        metas["reviewer"] = dict(
            metas["reviewer"], accepts={"spec": "required", "design": "required"}
        )
        a = contracts(metas)
        self.assertFalse(a.ok())
        self.assertIn("design", a.missing().get("review", []))

    def test_stage_named_audit_is_accepted(self):
        metas = {"audit": {"step": "audit", "routes": {"done": "next"}}}
        a = contracts(metas)
        self.assertTrue(a.ok())
        self.assertEqual(a.as_dict()["ok"], True)

def _hook_graph(*lines):
    text = "entry: build\n\nhooks:\n" + "".join("  %s\n" % line for line in lines)
    return parse_graph(text)


def _hook_contracts(graph, metas):
    return FlowContracts(Flow.from_graph(graph, metas), graph, metas)


_HOOK_METAS = {"build": {"step": "build", "model": "x"}}


class TestUnknownHooks(unittest.TestCase):
    def test_only_the_names_neither_known_nor_retired_are_listed_with_their_lines(self):
        graph = _hook_graph(
            "pr_merge  build  merged",
            "on_pr_mrege  build  merged",
            "review_bot_allowlist  build  bot",
            "pr_stack_shape  build  shape",
            "nonsense",
        )
        a = _hook_contracts(graph, _HOOK_METAS)
        expected = [[5, "on_pr_mrege"], [8, "nonsense"]]
        self.assertEqual(a.unknown_hooks(), expected)
        self.assertEqual(a.as_dict()["unknown_hooks"], expected)
        self.assertFalse(a.ok())

    def test_every_known_and_retired_name_is_accepted(self):
        lines = ["%s  build  1  1  1" % name for name in [*HOOK_MIN_ARITY, *RETIRED_HOOKS]]
        a = _hook_contracts(_hook_graph(*lines), _HOOK_METAS)
        self.assertEqual(a.unknown_hooks(), [])

    def test_a_graph_with_an_unknown_hook_still_loads(self):
        graph = _hook_graph("on_pr_mrege  build  merged")
        flow = Flow.from_graph(graph, _HOOK_METAS)
        self.assertIsNone(flow.step_def("build").pr_merge)
        self.assertIn("on_pr_mrege", graph.hooks)


class TestUnknownHeadings(unittest.TestCase):
    _BASE = "entry: build\n\nnodes:\n  build  coder\n\nedges:\n  build  done  next\n\n%s\n  pr_merge  build  merged\n"

    def _contracts(self, text):
        graph = parse_graph(text)
        return _hook_contracts(graph, _HOOK_METAS)

    def test_misspelled_missing_colon_and_miscased_headings_are_listed_with_their_lines(self):
        for heading, hint in (("hook:", False), ("hooks", True), ("Hooks:", True)):
            text = self._BASE % heading
            line = text.splitlines().index(heading) + 1
            a = self._contracts(text)
            self.assertEqual(a.unknown_headings(), [[line, heading]])
            self.assertEqual(a.as_dict()["unknown_headings"], [[line, heading]])
            self.assertFalse(a.ok())
            message = FlowContracts.unknown_heading_message("w", line, heading)
            self.assertTrue(message.startswith(
                "workflows/w.md line %d: unknown section heading '%s'" % (line, heading)))
            self.assertEqual("did you mean 'hooks:'?" in message, hint)

    def test_a_text_with_some_unknown_and_some_valid_headings_lists_only_the_unknown(self):
        text = (
            "entry: build\n\nnodes:\n  build  coder\n\nedge:\n  build  done  next\n\n"
            "edges:\n  build  done  next\n\nhook:\n  pr_merge  build  merged\n"
        )
        lines = text.splitlines()
        a = self._contracts(text)
        self.assertEqual(
            a.unknown_headings(),
            [[lines.index("edge:") + 1, "edge:"], [lines.index("hook:") + 1, "hook:"]],
        )

    def test_front_matter_prose_and_fences_are_not_headings(self):
        text = (
            "---\nsummary: x\nschedule:\n  every 1h\n---\n"
            "entry: build\n\nNote:\n  indented prose\n\nA sentence here.\n  more\n\n"
            "```\nhook:\n  pr_merge  build  merged\n```\n\n"
            "hooks:\n  pr_merge  build  merged\n"
        )
        self.assertIn("schedule:\n  every", text)
        self.assertIn("```\nhook:\n  pr_merge", text)
        a = self._contracts(text)
        self.assertEqual(a.unknown_headings(), [])

    def test_the_committed_test_library_and_every_exact_heading_are_clean(self):
        text = (Path(_ROOT) / "workflows" / "spec-driven.md").read_text()
        self.assertIn("hooks:\n", text)
        graph = parse_graph(text)
        self.assertEqual(graph.heading_lines, ())
        self.assertEqual(
            parse_graph("entry: a\n\nnodes:\n  a  b\n\npass-end:\n  a done\n").heading_lines, ())

    def test_a_graph_with_an_unknown_heading_still_loads(self):
        graph = parse_graph(self._BASE % "hook:")
        flow = Flow.from_graph(graph, _HOOK_METAS)
        self.assertEqual(dict(graph.hooks), {})
        self.assertTrue(graph.nodes)
        self.assertIsNotNone(flow)


class TestUnknownFrontMatterKeys(unittest.TestCase):
    _BODY = "entry: build\n\nnodes:\n  build  coder\n\nedges:\n  build  done  next\n\nhooks:\n  pr_merge  build  merged\n"

    def _contracts(self, text):
        return _hook_contracts(parse_graph(text), _HOOK_METAS)

    def test_misspelled_miscased_and_colonless_keys_are_listed_with_their_lines_and_hints(self):
        for bad in ("schedul: x", "Schedule: x", "schedule"):
            text = "---\nsummary: x\n%s\n---\n" % bad + self._BODY
            self.assertIn("\n%s\n" % bad, text)
            a = self._contracts(text)
            key = bad.split(":")[0]
            self.assertEqual(a.unknown_front_matter_keys(), [[3, key]])
            self.assertEqual(a.as_dict()["unknown_front_matter_keys"], [[3, key]])
            self.assertFalse(a.ok())
            message = FlowContracts.unknown_front_matter_key_message("w", 3, key)
            self.assertEqual(
                message,
                "workflows/w.md line 3: unknown front-matter key '%s' (did you mean 'schedule:'?)" % key)
        self.assertEqual(
            FlowContracts.unknown_front_matter_key_message("w", 2, "name"),
            "workflows/w.md line 2: unknown front-matter key 'name'")

    def test_a_text_with_some_unknown_and_some_known_keys_lists_only_the_unknown(self):
        text = "---\nsummary: x\nlifecycles: y\nconfig: z\nwhen_to_use: w\n---\n" + self._BODY
        self.assertEqual(
            self._contracts(text).unknown_front_matter_keys(),
            [[3, "lifecycles"], [5, "when_to_use"]])

    def test_indented_comment_list_and_blank_lines_and_a_file_without_a_closing_marker_are_not_keys(self):
        text = "---\nschedule:\n  foo: 1\n# note: x\n- item: y\n\nsummary: x\n---\n" + self._BODY
        for fragment in ("  foo: 1", "# note: x", "- item: y", "\n\n"):
            self.assertIn(fragment, text)
        self.assertEqual(self._contracts(text).unknown_front_matter_keys(), [])
        unclosed = "---\nschedul: x\n" + self._BODY
        self.assertIn("schedul: x", unclosed)
        self.assertEqual(self._contracts(unclosed).unknown_front_matter_keys(), [])

    def test_the_committed_test_library_and_every_known_key_are_clean(self):
        text = (Path(_ROOT) / "workflows" / "spec-driven.md").read_text()
        self.assertEqual(parse_graph(text).front_matter_key_lines, ())
        self.assertEqual(len(WORKFLOW_KEYS), 6)
        every = "---\n" + "".join("%s: x\n" % k for k in WORKFLOW_KEYS) + "---\n" + self._BODY
        a = self._contracts(every)
        self.assertEqual(a.unknown_front_matter_keys(), [])
        self.assertEqual(parse_graph(every).front_matter_key_lines, ())

    def test_a_graph_with_an_unknown_key_still_loads(self):
        graph = parse_graph("---\nschedul: x\n---\n" + self._BODY)
        flow = Flow.from_graph(graph, _HOOK_METAS)
        self.assertTrue(graph.nodes)
        self.assertTrue(graph.edges)
        self.assertIsNotNone(flow)


class TestColonlessScalarKeys(unittest.TestCase):
    _TAIL = "nodes:\n  build  coder\n\nedges:\n  build  done  next\n"

    def _found(self, text):
        return parse_graph(text).colonless_key_lines

    def test_a_standalone_colonless_key_line_is_listed_for_each_scalar_key(self):
        for word in ("entry", "requires", "provides", "workspace"):
            text = "entry: build\n\n%s repo\n\n" % word + self._TAIL
            self.assertEqual(self._found(text), ((3, "%s repo" % word),), word)

    def test_a_key_word_inside_a_prose_paragraph_is_not_listed(self):
        text = "entry: build\n\nrequires a lot of care\nand more prose\n\n" + self._TAIL
        self.assertEqual(self._found(text), ())
        text = "entry: build\n\nprose above\nrequires repo\n\n" + self._TAIL
        self.assertEqual(self._found(text), ())
        text = "entry: build\n\nrequires repo\nprose below\n\n" + self._TAIL
        self.assertEqual(self._found(text), ())

    def test_adjacent_key_lines_the_body_edges_and_front_matter_are_handled(self):
        text = "entry build\nrequires repo\n\n" + self._TAIL
        self.assertEqual(self._found(text), ((1, "entry build"), (2, "requires repo")))
        text = "---\nsummary: x\n---\nentry build\n\n" + self._TAIL
        self.assertEqual(self._found(text), ((4, "entry build"),))
        text = "entry: build\n\n" + self._TAIL + "\nprovides repo"
        self.assertEqual(self._found(text), ((len(text.splitlines()), "provides repo"),))

    def test_lines_with_a_colon_indented_lines_and_fenced_lines_are_not_listed(self):
        text = "entry: build\n\nrequires: repo\n\n```\nrequires repo\n```\n\n" + self._TAIL
        self.assertEqual(self._found(text), ())
        text = "entry: build\n\nnodes:\n  requires repo\n\n"
        self.assertEqual(self._found(text), ())

    def test_message_names_file_line_and_fix_and_fails_ok(self):
        text = "entry: build\n\nrequires repo\n\n" + self._TAIL
        a = _hook_contracts(parse_graph(text), _HOOK_METAS)
        self.assertEqual(a.colonless_keys(), [[3, "requires repo"]])
        self.assertEqual(a.as_dict()["colonless_keys"], [[3, "requires repo"]])
        self.assertFalse(a.ok())
        self.assertEqual(
            FlowContracts.colonless_key_message("w", 3, "requires repo"),
            "workflows/w.md line 3: 'requires repo' has no colon (did you mean `requires: repo`?)")

    def test_a_graph_with_a_colonless_key_still_loads(self):
        graph = parse_graph("entry: build\n\nrequires repo\n\n" + self._TAIL)
        self.assertTrue(graph.nodes)
        self.assertIsNotNone(Flow.from_graph(graph, _HOOK_METAS))


class TestUnresolvedSteps(unittest.TestCase):
    def test_destination_only_fileless_target_is_not_unresolved(self):
        metas = {"coder": {"step": "build", "routes": {"done": "review-conflict"}}}
        graph = parse_graph(graph_text_from_metas(metas))
        flow = Flow.from_graph(graph, metas)
        self.assertEqual(FlowContracts(flow, graph, metas).unresolved_steps(), [])

    def test_entry_without_a_step_file_is_unresolved(self):
        graph = parse_graph("entry: missing\n")
        flow = Flow.from_graph(graph, {})
        self.assertEqual(FlowContracts(flow, graph, {}).unresolved_steps(), ["missing"])

    def test_edge_source_without_a_step_file_is_unresolved(self):
        text = "entry: build\n\nedges:\n  build  done  next\n  next  done  build\n"
        graph = parse_graph(text)
        metas = {"build": {"step": "build", "model": "x"}}
        flow = Flow.from_graph(graph, metas)
        self.assertEqual(FlowContracts(flow, graph, metas).unresolved_steps(), ["next"])


class TestPhaseContracts(unittest.TestCase):
    def test_phase_gap_is_refused(self):
        metas = {
            "coder": {"step": "build", "phase": "code"},
            "reviewer": {"step": "review"},
        }
        a = contracts(metas)
        self.assertEqual(a.phase_gaps(), ["review"])
        self.assertFalse(a.ok())

    def test_unknown_phase_stage_is_refused(self):
        text = "entry: build\n\nnodes:\n  build  coder\n\nphase:\n  build  code\n  ghost  code\n"
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unknown_phases(), ["ghost"])
        self.assertFalse(a.ok())

    def test_phase_spanning_two_workspaces_is_refused(self):
        text = (
            "entry: build\n\n"
            "nodes:\n  build  coder\n  review  reviewer\n\n"
            "edges:\n  build  done  review\n\n"
            "workspace:\n  build  specs\n\n"
            "phase:\n  build  code\n  review  code\n"
        )
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}, "reviewer": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.phase_conflicts(), {"code": ["project", "specs"]})
        self.assertFalse(a.ok())

    def test_fully_phased_flow_is_ok(self):
        metas = {k: dict(v) for k, v in CONTRACT_METAS.items()}
        metas["coder"]["phase"] = "code"
        metas["reviewer"]["phase"] = "code"
        metas["pr-watcher"]["phase"] = "code"
        metas["coder"]["principal-output"] = "code"
        a = contracts(metas)
        self.assertEqual(a.phase_gaps(), [])
        self.assertEqual(a.unknown_phases(), [])
        self.assertEqual(a.phase_conflicts(), {})
        self.assertTrue(a.ok())

    def test_no_phase_block_is_ok(self):
        a = contracts(CONTRACT_METAS)
        self.assertEqual(a.phase_gaps(), [])
        self.assertEqual(a.unknown_phases(), [])
        self.assertEqual(a.phase_conflicts(), {})


class TestHookPhaseMismatches(unittest.TestCase):
    def test_pr_feedback_across_phases_is_flagged(self):
        metas = {
            "gate": {"step": "gate", "phase": "spec", "on_pr_feedback": "target"},
            "target": {"step": "target", "phase": "code"},
        }
        a = contracts(metas)
        self.assertEqual(
            a.hook_phase_mismatches(), [("pr_feedback", "gate", "spec", "target", "code")]
        )
        self.assertFalse(a.ok())

    def test_pr_feedback_same_phase_is_not_flagged(self):
        metas = {
            "gate": {"step": "gate", "phase": "spec", "on_pr_feedback": "target"},
            "target": {"step": "target", "phase": "spec"},
        }
        a = contracts(metas)
        self.assertEqual(a.hook_phase_mismatches(), [])
        self.assertTrue(a.ok())

    def test_ci_failed_cap_across_phases_is_flagged(self):
        text = (
            "entry: gate\n\n"
            "hooks:\n  ci_failed_cap  gate  ci-failed  3  target\n\n"
            "phase:\n  gate  spec\n  target  code\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(
            a.hook_phase_mismatches(), [("ci_failed_cap", "gate", "spec", "target", "code")]
        )
        self.assertFalse(a.ok())

    def test_ci_failed_cap_same_phase_is_not_flagged(self):
        text = (
            "entry: gate\n\n"
            "hooks:\n  ci_failed_cap  gate  ci-failed  3  target\n\n"
            "phase:\n  gate  spec\n  target  spec\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.hook_phase_mismatches(), [])
        self.assertTrue(a.ok())

    def test_review_rounds_cap_across_phases_is_flagged(self):
        text = (
            "entry: gate\n\n"
            "hooks:\n  review_rounds_cap  gate  rejected  target\n\n"
            "phase:\n  gate  spec\n  target  code\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(
            a.hook_phase_mismatches(), [("review_rounds_cap", "gate", "spec", "target", "code")]
        )
        self.assertFalse(a.ok())

    def test_review_rounds_cap_same_phase_is_not_flagged(self):
        text = (
            "entry: gate\n\n"
            "hooks:\n  review_rounds_cap  gate  rejected  target\n\n"
            "phase:\n  gate  spec\n  target  spec\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.hook_phase_mismatches(), [])
        self.assertTrue(a.ok())

    def test_mixed_gates_flags_only_the_mismatched_pair(self):
        metas = {
            "gate1": {"step": "gate1", "phase": "spec", "on_pr_feedback": "target1"},
            "target1": {"step": "target1", "phase": "spec"},
            "gate2": {"step": "gate2", "phase": "spec", "on_pr_feedback": "target2"},
            "target2": {"step": "target2", "phase": "code"},
        }
        a = contracts(metas)
        self.assertEqual(
            a.hook_phase_mismatches(), [("pr_feedback", "gate2", "spec", "target2", "code")]
        )

    def test_pr_conflict_escalate_is_not_treated_as_a_direct_stage_reference(self):
        metas = {
            "gate": {
                "step": "gate", "phase": "spec",
                "on_pr_conflict_escalate": "escalate", "routes": {"escalate": "target"},
            },
            "target": {"step": "target", "phase": "code"},
        }
        a = contracts(metas)
        self.assertEqual(a.hook_phase_mismatches(), [])

    def test_pr_merge_crossing_phases_via_edges_is_not_flagged(self):
        metas = {
            "gate": {
                "step": "gate", "phase": "spec",
                "on_pr_merge": "merged", "routes": {"merged": "target"},
            },
            "target": {"step": "target", "phase": "code"},
        }
        a = contracts(metas)
        self.assertEqual(a.hook_phase_mismatches(), [])

    def test_fileless_terminal_target_is_exempt_from_the_phase_check(self):
        metas = {"gate": {"step": "gate", "phase": "spec", "on_pr_feedback": "review-conflict"}}
        a = contracts(metas)
        self.assertEqual(a.hook_phase_mismatches(), [])

    def test_no_phase_block_at_all_produces_no_mismatches(self):
        metas = {
            "gate": {"step": "gate", "on_pr_feedback": "target"},
            "target": {"step": "target"},
        }
        a = contracts(metas)
        self.assertEqual(a.hook_phase_mismatches(), [])

    def test_as_dict_includes_hook_phase_mismatches(self):
        metas = {
            "gate": {"step": "gate", "phase": "spec", "on_pr_feedback": "target"},
            "target": {"step": "target", "phase": "code"},
        }
        a = contracts(metas)
        self.assertEqual(a.as_dict()["hook_phase_mismatches"], a.hook_phase_mismatches())


class TestUnresolvedHookTargets(unittest.TestCase):
    def test_pr_feedback_target_with_no_meta_at_all_is_flagged(self):
        metas = {"gate": {"step": "gate", "on_pr_feedback": "target"}}
        a = contracts(metas)
        self.assertEqual(a.unresolved_hook_targets(), [("pr_feedback", "gate", "target")])
        self.assertFalse(a.ok())

    def test_pr_feedback_target_that_is_owned_is_not_flagged(self):
        metas = {
            "gate": {"step": "gate", "on_pr_feedback": "target"},
            "target": {"step": "target"},
        }
        a = contracts(metas)
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertTrue(a.ok())

    def test_pr_feedback_target_reachable_only_via_edges_is_still_flagged(self):
        metas = {
            "gate": {"step": "gate", "on_pr_feedback": "target"},
            "other": {"step": "other", "routes": {"done": "target"}},
        }
        a = contracts(metas)
        self.assertEqual(a.unresolved_hook_targets(), [("pr_feedback", "gate", "target")])
        self.assertFalse(a.ok())

    def test_ci_failed_cap_target_with_no_meta_at_all_is_flagged(self):
        text = "entry: gate\n\nhooks:\n  ci_failed_cap  gate  ci-failed  3  target\n"
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [("ci_failed_cap", "gate", "target")])
        self.assertFalse(a.ok())

    def test_ci_failed_cap_target_that_is_owned_is_not_flagged(self):
        text = "entry: gate\n\nhooks:\n  ci_failed_cap  gate  ci-failed  3  target\n"
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertTrue(a.ok())

    def test_ci_failed_cap_target_reachable_only_via_edges_is_exempt(self):
        text = (
            "entry: gate\n\n"
            "edges:\n  other  done  target\n\ndisplay:\n  target  Target\n\n"
            "hooks:\n  ci_failed_cap  gate  ci-failed  3  target\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "other": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertTrue(a.ok())

    def test_review_rounds_cap_target_with_no_meta_at_all_is_flagged(self):
        text = "entry: gate\n\nhooks:\n  review_rounds_cap  gate  rejected  target\n"
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [("review_rounds_cap", "gate", "target")])
        self.assertFalse(a.ok())

    def test_review_rounds_cap_target_that_is_owned_is_not_flagged(self):
        text = "entry: gate\n\nhooks:\n  review_rounds_cap  gate  rejected  target\n"
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertTrue(a.ok())

    def test_review_rounds_cap_target_reachable_only_via_edges_is_exempt(self):
        text = (
            "entry: gate\n\n"
            "edges:\n  other  done  target\n\ndisplay:\n  target  Target\n\n"
            "hooks:\n  review_rounds_cap  gate  rejected  target\n"
        )
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "other": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertTrue(a.ok())

    def test_mixed_gates_flags_only_the_unresolved_pair(self):
        metas = {
            "gate1": {"step": "gate1", "on_pr_feedback": "target1"},
            "target1": {"step": "target1"},
            "gate2": {"step": "gate2", "on_pr_feedback": "target2"},
        }
        a = contracts(metas)
        self.assertEqual(a.unresolved_hook_targets(), [("pr_feedback", "gate2", "target2")])

    def test_outcome_shaped_hooks_are_never_flagged(self):
        metas = {
            "gate": {
                "step": "gate",
                "on_pr_merge": "ghost1",
                "on_pr_close": "ghost2",
                "on_pr_conflict": "ghost3",
                "on_pr_conflict_cap": 3,
                "on_pr_conflict_escalate": "ghost4",
                "on_mention_token": "@bot",
                "on_review_bot_allowlist": ["bot-a", "bot-b"],
            },
        }
        a = contracts(metas)
        self.assertEqual(a.unresolved_hook_targets(), [])

    def test_as_dict_includes_unresolved_hook_targets(self):
        metas = {"gate": {"step": "gate", "on_pr_feedback": "target"}}
        a = contracts(metas)
        self.assertEqual(a.as_dict()["unresolved_hook_targets"], a.unresolved_hook_targets())


_ARITY_2_OUTCOME_HOOKS = (
    PR_MERGE, PR_CLOSE, PR_CONFLICT, PR_HEAD_MOVED, PR_CONFLICT_CAP, PR_CONFLICT_ESCALATE,
    CI_SUCCESS, CI_FAILURE, MENTION_TOKEN,
)


class TestMalformedHookOccurrences(unittest.TestCase):
    def test_below_minimum_outcome_hook_is_flagged(self):
        for hook in _ARITY_2_OUTCOME_HOOKS:
            with self.subTest(hook=hook):
                metas = {"gate": {"step": "gate", "on_%s" % hook: True}}
                a = contracts(metas)
                self.assertEqual(a.malformed_hook_occurrences(), [(hook, "gate", 1, 2)])
                self.assertFalse(a.ok())

    def test_at_minimum_outcome_hook_is_not_flagged(self):
        for hook in _ARITY_2_OUTCOME_HOOKS:
            with self.subTest(hook=hook):
                value = 3 if hook == PR_CONFLICT_CAP else "value"
                metas = {"gate": {"step": "gate", "on_%s" % hook: value}}
                a = contracts(metas, disposition={"value": "completed"})
                self.assertEqual(a.malformed_hook_occurrences(), [])
                self.assertTrue(a.ok())

    def test_below_minimum_pr_feedback_is_flagged_and_its_target_is_not_checked(self):
        metas = {"gate": {"step": "gate", "on_pr_feedback": True}}
        a = contracts(metas)
        self.assertEqual(a.malformed_hook_occurrences(), [(PR_FEEDBACK, "gate", 1, 2)])
        self.assertEqual(a.unresolved_hook_targets(), [])
        self.assertFalse(a.ok())

    def test_at_minimum_pr_feedback_with_a_resolved_target_is_not_flagged(self):
        metas = {
            "gate": {"step": "gate", "on_pr_feedback": "target"},
            "target": {"step": "target"},
        }
        a = contracts(metas)
        self.assertEqual(a.malformed_hook_occurrences(), [])
        self.assertTrue(a.ok())

    def _ci_failed_cap_contracts(self, occurrence):
        text = "entry: gate\n\nhooks:\n  ci_failed_cap  %s\n" % occurrence
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        return FlowContracts(flow, graph, metas)

    def test_ci_failed_cap_below_minimum_is_flagged(self):
        cases = {"gate": 1, "gate  ci-failed": 2, "gate  ci-failed  3": 3}
        for occurrence, length in cases.items():
            with self.subTest(occurrence=occurrence):
                a = self._ci_failed_cap_contracts(occurrence)
                self.assertEqual(
                    a.malformed_hook_occurrences(), [(CI_FAILED_CAP, "gate", length, 4)]
                )
                self.assertFalse(a.ok())

    def test_ci_failed_cap_at_minimum_is_not_flagged(self):
        a = self._ci_failed_cap_contracts("gate  ci-failed  3  target")
        self.assertEqual(a.malformed_hook_occurrences(), [])
        self.assertTrue(a.ok())

    def _review_rounds_cap_contracts(self, occurrence):
        text = "entry: gate\n\nhooks:\n  review_rounds_cap  %s\n" % occurrence
        graph = parse_graph(text)
        metas = {"gate": {"model": "x"}, "target": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        return FlowContracts(flow, graph, metas)

    def test_review_rounds_cap_below_minimum_is_flagged(self):
        cases = {"gate": 1, "gate  rejected": 2}
        for occurrence, length in cases.items():
            with self.subTest(occurrence=occurrence):
                a = self._review_rounds_cap_contracts(occurrence)
                self.assertEqual(
                    a.malformed_hook_occurrences(), [(REVIEW_ROUNDS_CAP, "gate", length, 3)]
                )
                self.assertFalse(a.ok())

    def test_review_rounds_cap_at_minimum_is_not_flagged(self):
        a = self._review_rounds_cap_contracts("gate  rejected  target")
        self.assertEqual(a.malformed_hook_occurrences(), [])
        self.assertTrue(a.ok())

    def test_as_dict_includes_malformed_hook_occurrences(self):
        graph = parse_graph("entry: gate\n\nhooks:\n  ci_failed_cap  gate\n")
        metas = {"gate": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(
            a.as_dict()["malformed_hook_occurrences"], a.malformed_hook_occurrences()
        )


class TestDispositionProblems(unittest.TestCase):
    def _message(self, hook, outcome):
        return (
            "%s outcome '%s' closes the item but declares no disposition; "
            "add '%s completed' or '%s abandoned' under disposition:"
            % (hook, outcome, outcome, outcome))

    def test_a_pr_close_outcome_with_no_edge_is_a_problem(self):
        a = contracts({"gate": {"step": "gate", "on_pr_close": "abandoned"}})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._message(PR_CLOSE, "abandoned"))])
        self.assertFalse(a.ok())

    def test_a_pr_merge_outcome_whose_edge_has_no_target_is_a_problem(self):
        a = contracts({
            "gate": {"step": "gate", "on_pr_merge": "merged", "routes": {"merged": ""}}})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._message(PR_MERGE, "merged"))])

    def test_a_pr_merge_outcome_routed_to_a_target_with_no_step_file_is_a_problem(self):
        a = contracts({
            "gate": {"step": "gate", "on_pr_merge": "merged", "routes": {"merged": "nowhere"}}})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._message(PR_MERGE, "merged"))])

    def test_a_pr_merge_outcome_routed_to_an_owned_stage_needs_no_disposition(self):
        metas = {
            "gate": {"step": "gate", "on_pr_merge": "merged", "routes": {"merged": "next"}},
            "next": {"step": "next", "model": "x"},
        }
        a = contracts(metas)
        self.assertEqual(a._flow.step_def("gate").pr_merge, "merged")
        self.assertEqual(a.disposition_problems(), [])

    def test_only_the_undeclared_terminal_outcome_is_listed(self):
        metas = {
            "first": {"step": "first", "on_pr_merge": "merged"},
            "second": {"step": "second", "on_pr_close": "abandoned"},
        }
        a = contracts(metas, disposition={"merged": "completed"})
        self.assertEqual(
            a.disposition_problems(), [("second", self._message(PR_CLOSE, "abandoned"))])

    def test_a_declared_terminal_outcome_is_not_a_problem(self):
        a = contracts(
            {"gate": {"step": "gate", "on_pr_close": "abandoned"}},
            disposition={"abandoned": "abandoned"})
        self.assertEqual(a._flow.step_def("gate").pr_close, "abandoned")
        self.assertEqual(a.disposition_problems(), [])

    def _edge_message(self, outcome):
        return (
            "edge outcome '%s' can close the item but declares no disposition; "
            "add '%s completed' or '%s abandoned' under disposition:"
            % (outcome, outcome, outcome))

    def test_an_edge_outcome_with_no_target_is_a_problem(self):
        a = contracts({"gate": {"step": "gate", "model": "x", "routes": {"abandoned": ""}}})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._edge_message("abandoned"))])
        self.assertFalse(a.ok())

    def test_an_edge_outcome_routed_to_an_owned_stage_needs_no_disposition(self):
        a = contracts({
            "gate": {"step": "gate", "model": "x", "routes": {"done": "next"}},
            "next": {"step": "next", "model": "x"},
        })
        self.assertEqual(a._flow.step_def("gate").routes, {"done": "next"})
        self.assertEqual(a.disposition_problems(), [])

    def test_an_edge_outcome_routed_to_a_stage_with_no_step_file_needs_no_disposition(self):
        a = contracts({"gate": {"step": "gate", "model": "x", "routes": {"gave-up": "nowhere"}}})
        self.assertEqual(a._flow.step_def("gate").routes, {"gave-up": "nowhere"})
        self.assertEqual(a.disposition_problems(), [])

    def test_only_the_undeclared_edge_outcome_is_listed(self):
        a = contracts(
            {"gate": {"step": "gate", "model": "x", "routes": {"done": "", "abandoned": ""}}},
            disposition={"done": "completed"})
        self.assertEqual(set(a._flow.step_def("gate").routes), {"done", "abandoned"})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._edge_message("abandoned"))])

    def test_an_outcome_that_is_both_an_edge_and_a_pr_hook_is_listed_once_as_the_hook(self):
        a = contracts({"gate": {
            "step": "gate", "model": "x", "on_pr_close": "abandoned",
            "routes": {"abandoned": ""}}})
        self.assertEqual(set(a._flow.step_def("gate").routes), {"abandoned"})
        self.assertEqual(
            a.disposition_problems(), [("gate", self._message(PR_CLOSE, "abandoned"))])

    def test_as_dict_carries_the_problems(self):
        a = contracts({"gate": {"step": "gate", "on_pr_close": "abandoned"}})
        self.assertTrue(a.disposition_problems())
        self.assertEqual(a.as_dict()["disposition_problems"], a.disposition_problems())


class TestDispositionValueProblems(unittest.TestCase):
    def test_an_unknown_value_is_a_problem_naming_the_outcome_and_value(self):
        a = contracts({"gate": {"step": "gate"}}, disposition={"abandoned": "dropped"})
        self.assertEqual(a.disposition_value_problems(), [(
            "abandoned",
            "disposition 'dropped' is not one of: completed, abandoned")])
        self.assertFalse(a.ok())

    def test_both_known_values_are_not_a_problem(self):
        a = contracts(
            {"gate": {"step": "gate"}},
            disposition={"merged": "completed", "abandoned": "abandoned"})
        self.assertEqual(a.disposition_value_problems(), [])
        self.assertTrue(a.ok())

    def test_every_unknown_entry_is_listed_in_outcome_order(self):
        a = contracts(
            {"gate": {"step": "gate"}}, disposition={"z": "done", "a": "aborted"})
        self.assertEqual(
            [outcome for outcome, _message in a.disposition_value_problems()], ["a", "z"])

    def test_as_dict_carries_the_problems(self):
        a = contracts({"gate": {"step": "gate"}}, disposition={"abandoned": "dropped"})
        self.assertTrue(a.disposition_value_problems())
        self.assertEqual(
            a.as_dict()["disposition_value_problems"], a.disposition_value_problems())


class TestDisplayContracts(unittest.TestCase):
    def test_display_for_destination_only_fileless_target_is_not_unknown(self):
        text = (
            "entry: build\n\n"
            "nodes:\n  build  coder\n\n"
            "edges:\n  build  done  review-conflict\n\n"
            "display:\n  review-conflict  Resolve conflict\n"
        )
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unknown_display(), [])

    def test_unknown_display_stage_is_refused(self):
        text = "entry: build\n\nnodes:\n  build  coder\n\ndisplay:\n  build  Build it\n  ghost  Ghost it\n"
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.unknown_display(), ["ghost"])
        self.assertFalse(a.ok())

    def test_as_dict_includes_unknown_display(self):
        text = "entry: build\n\nnodes:\n  build  coder\n\ndisplay:\n  ghost  Ghost it\n"
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}}
        flow = Flow.from_graph(graph, metas)
        a = FlowContracts(flow, graph, metas)
        self.assertEqual(a.as_dict()["unknown_display"], a.unknown_display())


class TestUndeclaredEdgeTargets(unittest.TestCase):
    def _contracts(self, edges):
        text = (
            "entry: build\n\nnodes:\n  build  coder\n\nedges:\n%s\n" % edges
        )
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}}
        return FlowContracts(Flow.from_graph(graph, metas), graph, metas)

    def test_target_declared_as_edge_source_is_accepted(self):
        a = self._contracts("  build  done  ship\n  ship  done\n")
        self.assertEqual(a.undeclared_edge_targets(), [])

    def test_target_with_its_own_step_file_is_accepted(self):
        text = "entry: build\n\nnodes:\n  build  coder\n\nedges:\n  build  done  gate\n"
        graph = parse_graph(text)
        metas = {"coder": {"model": "x"}, "gate": {}}
        a = FlowContracts(Flow.from_graph(graph, metas), graph, metas)
        self.assertEqual(a.undeclared_edge_targets(), [])

    def test_terminal_edge_with_no_target_is_accepted(self):
        a = self._contracts("  build  done\n")
        self.assertEqual(a.undeclared_edge_targets(), [])

    def test_primary_in_target_column_is_refused(self):
        a = self._contracts("  build  done  primary\n")
        self.assertEqual(a.undeclared_edge_targets(), [("build", "done", "primary")])
        self.assertFalse(a.ok())

    def test_undeclared_stage_name_is_refused(self):
        a = self._contracts("  build  done  ghost\n")
        self.assertEqual(a.undeclared_edge_targets(), [("build", "done", "ghost")])

    def test_message_for_primary_names_the_fourth_column(self):
        message = undeclared_target_message("build", "done", "primary")
        self.assertIn("build done primary", message)
        self.assertIn("fourth column", message)
        self.assertIn("no target", message)

    def test_message_for_other_target_omits_the_primary_hint(self):
        message = undeclared_target_message("build", "done", "ghost")
        self.assertIn("'ghost'", message)
        self.assertNotIn("fourth column", message)


class TestRealStepsFlowComposition(unittest.TestCase):
    def _graph_flow(self):
        step_metas = {
            role: (parse_step(_ROOT, role) or StepPrompt(meta={}, body="")).meta
            for role in step_roles(_ROOT)
        }
        graph = parse_graph(workflow_text(_ROOT, "spec-driven"))
        return graph, Flow.from_graph(graph, step_metas), step_metas

    def test_real_steps_flow_is_ok(self):
        graph, flow, step_metas = self._graph_flow()
        result = FlowContracts(flow, graph, step_metas).as_dict()
        self.assertTrue(result["ok"],
                        msg="Flow composition error - missing inputs: %s" % result.get("missing", {}))

    def test_spec_writer_is_the_entry_and_sources_the_specs_repo(self):
        graph, _, _ = self._graph_flow()
        self.assertEqual(graph.entry, "spec-writer")
        self.assertEqual(graph.requires, {"repo"})
        self.assertEqual(graph.workspace_for("spec-writer"), "specs")
        self.assertEqual(graph.workspace_for("write-code"), "project")

    def test_spec_phase_reuses_open_pr_and_the_pr_watch(self):
        graph, flow, _ = self._graph_flow()
        self.assertEqual(graph.file_for("spec-open-pr"), "open-pr")
        self.assertEqual(graph.target("spec-open-pr", "done"), "spec-await-merge")
        self.assertEqual(graph.target("spec-await-merge", "changes"), "spec-writer")
        self.assertEqual(flow.step_def("spec-await-merge").pr_merge, "spec-merged")
        self.assertEqual(flow.step_def("spec-await-merge").pr_close, "abandoned")
        self.assertEqual(flow.step_def("spec-await-merge").mention_token, "/lc")

    def test_spec_merge_continues_into_the_code_phase(self):
        graph, flow, _ = self._graph_flow()
        self.assertEqual(graph.target("spec-await-merge", "spec-merged"), "write-code")
        self.assertEqual(flow.step_def("code-await-merge").pr_merge, "merged")

    def test_spec_writer_step_accepts_nothing_and_produces_spec(self):
        meta = (parse_step(_ROOT, "spec-writer") or StepPrompt(meta={}, body="")).meta
        self.assertIsNone(meta.get("accepts"))
        self.assertEqual(meta.get("produces"), {"spec": "required"})

    def test_ci_failed_cap_escalates_to_review_ci_after_three(self):
        graph, flow, _ = self._graph_flow()
        cap = flow.step_def("watch-ci").caps["ci_failed_cap"]
        self.assertEqual(cap.limit, 3)
        self.assertEqual(cap.escalate_stage, "review-ci")
        self.assertEqual(flow.step_def("review-ci").owner, "human")
        self.assertEqual(sorted(flow.step_def("review-ci").routes.keys()), [])


if __name__ == "__main__":
    unittest.main()


class TestPassEndContracts(unittest.TestCase):
    def _contracts(self, graph_text):
        graph = parse_graph(graph_text)
        flow = Flow.from_graph(graph, CONTRACT_METAS)
        return FlowContracts(flow, graph, CONTRACT_METAS)

    _BASE = (
        "entry: build\n\n"
        "nodes:\n  build  coder\n  review  reviewer\n\n"
        "edges:\n  build   done  review\n  review  done\n"
    )

    def test_a_pass_end_naming_an_unreferenced_stage_is_a_problem(self):
        c = self._contracts(self._BASE + "\npass-end:\n  nowhere  done\n")
        self.assertEqual(c.unknown_pass_ends(), ["nowhere done"])

    def test_a_pass_end_naming_an_outcome_the_stage_cannot_emit_is_a_problem(self):
        c = self._contracts(self._BASE + "\npass-end:\n  build  nonsense\n")
        self.assertEqual(c.unreachable_pass_ends(), ["build nonsense"])

    def test_a_pass_end_on_a_real_stage_and_outcome_is_accepted(self):
        c = self._contracts(self._BASE + "\npass-end:\n  build  done\n")
        self.assertEqual(c.unknown_pass_ends(), [])
        self.assertEqual(c.unreachable_pass_ends(), [])

    def test_no_pass_end_at_all_is_accepted(self):
        c = self._contracts(self._BASE)
        self.assertEqual(c.unknown_pass_ends(), [])
        self.assertEqual(c.unreachable_pass_ends(), [])


def _principal_metas(coder=None, reviewer=None, watcher=None):
    metas = {k: dict(v, phase="code") for k, v in CONTRACT_METAS.items()}
    for role, value in (("coder", coder), ("reviewer", reviewer), ("pr-watcher", watcher)):
        if value is not None:
            metas[role]["principal-output"] = value
    return metas


class TestPrincipalOutputProblems(unittest.TestCase):
    def test_principal_output_problems_accepts_one_declaration_in_a_pr_phase(self):
        a = contracts(_principal_metas(coder="code"))
        self.assertEqual(a.principal_output_problems(), [])
        self.assertTrue(a.ok())

    def test_principal_output_problems_accepts_two_stages_with_one_value(self):
        a = contracts(_principal_metas(coder="code", reviewer="code"))
        self.assertEqual(a.principal_output_problems(), [])

    def test_principal_output_problems_refuses_a_workflow_declaring_nothing_naming_stages(self):
        a = contracts(_principal_metas())
        (phase, message), = a.principal_output_problems()
        self.assertEqual(phase, "code")
        self.assertIn("phase 'code' carries a PR (stage open-pr produces pr)", message)
        self.assertIn("build", message)
        self.assertFalse(a.ok())

    def test_principal_output_problems_refuses_a_pr_phase_with_no_declaration(self):
        metas = _principal_metas(coder="code")
        metas["coder"]["phase"] = "spec"
        metas["reviewer"]["phase"] = "spec"
        a = contracts(metas)
        (phase, message), = a.principal_output_problems()
        self.assertEqual(phase, "code")
        self.assertIn("phase 'code' carries a PR (stage open-pr produces pr)", message)
        self.assertIn("open-pr", message)
        self.assertFalse(a.ok())

    def test_principal_output_problems_refuses_disagreeing_stages_naming_both(self):
        a = contracts(_principal_metas(coder="spec", reviewer="code"))
        (phase, message), = a.principal_output_problems()
        self.assertEqual(phase, "code")
        self.assertIn("build: spec", message)
        self.assertIn("review: code", message)
        self.assertFalse(a.ok())

    def test_principal_output_problems_refuses_a_value_that_is_not_a_kebab_name(self):
        a = contracts(_principal_metas(coder="Spec"))
        self.assertTrue(any(
            stage == "build" and "'Spec'" in message
            for stage, message in a.principal_output_problems()))

    def test_principal_output_problems_names_only_the_empty_phase_of_two(self):
        metas = _principal_metas(coder="code")
        metas["pr-watcher"]["phase"] = "spec"
        metas["reviewer"]["phase"] = "spec"
        metas["reviewer"]["produces"] = {"pr": "required"}
        metas["reviewer"]["principal-output"] = None
        a = contracts(metas)
        problems = a.principal_output_problems()
        self.assertEqual([stage for stage, _ in problems], ["spec"])

    def test_principal_output_problems_is_in_as_dict(self):
        a = contracts(_principal_metas(coder="spec", reviewer="code"))
        self.assertEqual(
            a.as_dict()["principal_output_problems"], a.principal_output_problems())
