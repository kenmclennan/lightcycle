import unittest

from lightcycle.application.flow import CompositionLines


def _analysis(**overrides):
    base = {
        "missing": {}, "phase_gaps": [], "unknown_phases": [], "phase_conflicts": {},
        "hook_phase_mismatches": [], "unresolved_hook_targets": [], "undeclared_edge_targets": [],
        "unknown_display": [], "unknown_pass_ends": [], "unreachable_pass_ends": [],
        "malformed_hook_occurrences": [], "unknown_hooks": [], "unknown_headings": [],
        "unknown_front_matter_keys": [], "colonless_keys": [], "feedback_route_problems": [],
        "presents_problems": [], "detail_problems": [], "disposition_problems": [],
        "principal_output_problems": [], "disposition_value_problems": [],
        "run_count_problems": [],
    }
    base.update(overrides)
    return base


class TestCompositionLines(unittest.TestCase):
    def test_missing_lines_name_the_step_and_types(self):
        lines = CompositionLines(_analysis(missing={"build": ["spec", "brief"]}), "wf").missing_lines()
        self.assertEqual(lines, ["composition: step 'build' needs spec, brief, not guaranteed upstream"])

    def test_rule_lines_keep_the_check_order(self):
        analysis = _analysis(
            phase_gaps=["a"],
            presents_problems=[("s1", "presents bad")],
            disposition_value_problems=[("done", "bad value")],
            feedback_route_problems=[("s2", "nope", "msg")],
        )
        self.assertEqual(
            CompositionLines(analysis, "wf").rule_lines(),
            [
                "phase: stages missing a phase: a",
                "step 's2': pr_feedback_route 'nope': msg",
                "step 's1': presents bad",
                "outcome 'done': bad value",
            ],
        )

    def test_a_clean_analysis_has_no_lines(self):
        analysis = _analysis()
        self.assertIn("missing", analysis)
        lines = CompositionLines(analysis, "wf")
        self.assertEqual(lines.missing_lines() + lines.rule_lines(), [])
