import unittest

from tests.support.fake_fs import flow_from_metas
from tests.unit.test_review_gates import _gates_flow


class TestPhaseMentionToken(unittest.TestCase):
    def test_only_the_named_phases_feedback_gates_decide_the_token(self):
        flow = flow_from_metas({
            "handle-feedback": {"model": "sonnet", "step": "handle-feedback"},
            "s": {"step": "spec-merge", "phase": "spec", "on_pr_feedback": "handle-feedback",
                  "on_mention_token": "!spec", "routes": {"changes": "build"}},
            "c": {"step": "code-merge", "phase": "code", "on_pr_feedback": "handle-feedback",
                  "on_mention_token": "!code", "routes": {"changes": "build"}},
            "b": {"step": "bystander", "phase": "code", "on_mention_token": "!other",
                  "routes": {"changes": "build"}},
        })
        self.assertEqual(flow.phase_mention_token("spec"), "!spec")
        self.assertEqual(flow.phase_mention_token("code"), "!code")
        self.assertIsNone(flow.phase_mention_token("unknown"))

    def test_a_phase_whose_gates_disagree_has_no_token(self):
        for gates in (
            (("a", "code", "!go"), ("b", "code", "!stop")),
            (("a", "code", "!go"), ("b", "code", None)),
            (("a", "code", None),),
        ):
            with self.subTest(gates=gates):
                self.assertIsNone(_gates_flow(*gates).phase_mention_token("code"))
