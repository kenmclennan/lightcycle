import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from lightcycle.application.workflows.bundle_check import check_bundle_references
from lightcycle.domain.flow.flow import Flow
from lightcycle.domain.flow.graph import parse_graph

_LIBRARY = Path(__file__).resolve().parents[1] / "support" / "library"


def _flow(text):
    return Flow.from_graph(parse_graph(text), {})


class TestBundleDeclaringTheRetiredHook(unittest.TestCase):
    def test_a_bundle_still_declaring_review_bot_allowlist_raises_no_problem(self):
        text = (_LIBRARY / "workflows" / "spec-driven.md").read_text()
        self.assertIn("review_bot_allowlist", text)
        steps = {p.stem: p.read_text() for p in (_LIBRARY / "steps").glob("*.md")}
        bundle = SimpleNamespace(steps=steps, workflows={"spec-driven": text})

        problems = check_bundle_references(bundle)

        self.assertEqual(
            [m for ms in problems.values() for m in ms if "review_bot_allowlist" in m], [])


class TestWorkflowStillDeclaringTheRetiredStackShapeHook(unittest.TestCase):
    def test_the_hook_loads_and_sets_nothing_on_its_stage(self):
        base = (_LIBRARY / "workflows" / "spec-driven.md").read_text()
        with_edge = base.replace(
            "edges:\n", "edges:\n  code-await-merge  stack-shape  review-conflict\n", 1)
        declaring = with_edge.replace(
            "hooks:\n", "hooks:\n  pr_stack_shape  code-await-merge  stack-shape\n", 1)
        self.assertNotEqual(with_edge, base)
        self.assertNotEqual(declaring, with_edge)

        plain = _flow(with_edge).step_def("code-await-merge")
        stale = _flow(declaring).step_def("code-await-merge")

        self.assertIn("on_pr_stack_shape", stale.hooks)
        self.assertEqual(replace(stale, hooks=plain.hooks), plain)
