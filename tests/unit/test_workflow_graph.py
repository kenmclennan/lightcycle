import unittest

from lightcycle.domain.flow.flow import Flow
from lightcycle.domain.flow.graph import parse_graph


class TestWorkflowGraphParsing(unittest.TestCase):
    def test_parses_entry_and_an_edge(self):
        graph = parse_graph(
            "# Standard\n"
            "\n"
            "entry: build\n"
            "\n"
            "edges:\n"
            "  build  done  review\n"
        )
        self.assertEqual(graph.entry, "build")
        self.assertEqual(graph.target("build", "done"), "review")

    def test_nodes_map_a_stage_to_its_step_file(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "nodes:\n"
            "  build   coder\n"
            "  review  reviewer\n"
        )
        self.assertEqual(graph.file_for("build"), "coder")
        self.assertEqual(graph.file_for("review"), "reviewer")

    def test_file_for_defaults_to_the_stage_name_when_unmapped(self):
        graph = parse_graph("entry: build\n\nnodes:\n  build  coder\n")
        self.assertEqual(graph.file_for("open-pr"), "open-pr")

    def test_hooks_carry_a_stage_and_an_optional_value(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "hooks:\n"
            "  pr_merge       ready-merge  merged\n"
            "  pr_conflict_cap  ready-merge  3\n"
            "  deploy_green    audit\n"
        )
        self.assertEqual(graph.hook_occurrences("pr_merge"), (("ready-merge", "merged"),))
        self.assertEqual(graph.hook_occurrences("pr_conflict_cap"), (("ready-merge", "3"),))
        self.assertEqual(graph.hook_occurrences("deploy_green"), (("audit",),))
        self.assertEqual(graph.hook_occurrences("pr_close"), ())

    def test_a_hook_can_fire_on_multiple_stages(self):
        graph = parse_graph(
            "entry: spec-writer\n"
            "\n"
            "hooks:\n"
            "  pr_merge  spec-await-merge  spec-merged\n"
            "  pr_merge  code-await-merge  merged\n"
        )
        self.assertEqual(
            graph.hook_occurrences("pr_merge"),
            (("spec-await-merge", "spec-merged"), ("code-await-merge", "merged")),
        )

    def test_hook_extra_carries_a_third_token(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "hooks:\n"
            "  ci_failed_cap  watch-ci  3  review-ci\n"
            "  pr_merge       ready-merge  merged\n"
        )
        self.assertEqual(graph.hook_occurrences("ci_failed_cap"),
                         (("watch-ci", "3", "review-ci"),))

    def test_parses_signals_by_stage(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "signals:\n"
            "  review   review_rounds  rejected\n"
            "  open-pr  conflicts      ~conflict\n"
        )
        self.assertEqual(graph.signals["review"], {"review_rounds": "rejected"})
        self.assertEqual(graph.signals["open-pr"], {"conflicts": "~conflict"})

    def test_edge_with_no_target_declares_a_terminal_outcome(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "edges:\n"
            "  build  done  review\n"
            "  build  clean\n"
        )
        self.assertIsNone(graph.target("build", "clean"))
        self.assertIn("clean", graph.edges["build"])

    def test_parses_requires(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "requires: repo\n"
            "\n"
            "edges:\n"
            "  build  done  review\n"
        )
        self.assertEqual(graph.requires, {"repo"})

    def test_requires_defaults_to_empty_when_absent(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.requires, frozenset())

    def test_parses_workspace(self):
        graph = parse_graph(
            "entry: build\n"
            "\n"
            "workspace: specs\n"
            "\n"
            "edges:\n"
            "  build  done  review\n"
        )
        self.assertEqual(graph.workspace, "specs")

    def test_workspace_declared_is_true_only_for_the_scalar_form(self):
        scalar = parse_graph("entry: build\n\nworkspace: project\n\nedges:\n  build  done  review\n")
        block = parse_graph("entry: build\n\nworkspace:\n  build  specs\n\nedges:\n  build  done  review\n")
        absent = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(
            (scalar.workspace_declared, block.workspace_declared, absent.workspace_declared),
            (True, False, False))

    def test_an_edges_head_with_a_value_on_its_line_raises_naming_the_line(self):
        with self.assertRaisesRegex(ValueError, r"line 3: edges .*'a done b'"):
            parse_graph("entry: a\n\nedges: a done b\n")

    def test_every_other_section_head_with_a_value_raises(self):
        for head in ("nodes", "hooks", "signals", "display", "pass-end", "disposition", "phase"):
            with self.subTest(head=head):
                with self.assertRaisesRegex(ValueError, "line 2: %s " % head):
                    parse_graph("entry: a\n%s: build x\n" % head)

    def test_a_workspace_head_with_two_stage_pairs_on_its_line_raises(self):
        with self.assertRaisesRegex(ValueError, "line 3: workspace .*build specs"):
            parse_graph("entry: build\n\nworkspace: build specs\n")

    def test_an_undeclared_stage_still_resolves_to_project(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.workspace_for("build"), "project")
        self.assertEqual(Flow.from_graph(graph, {}).workspace_of("build"), "project")

    def test_workspace_defaults_to_project_when_absent(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.workspace, "project")

    def test_scalar_workspace_applies_to_every_stage(self):
        graph = parse_graph("entry: build\n\nworkspace: specs\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.workspace_for("build"), "specs")
        self.assertEqual(graph.workspace_for("anything"), "specs")

    def test_workspace_block_maps_per_stage_with_project_default(self):
        graph = parse_graph(
            "entry: spec-writer\n\n"
            "workspace:\n"
            "  spec-writer       specs\n"
            "  spec-await-merge  specs\n\n"
            "edges:\n  spec-writer  done  write-code\n"
        )
        self.assertEqual(graph.workspace, "project")
        self.assertEqual(graph.workspace_for("spec-writer"), "specs")
        self.assertEqual(graph.workspace_for("spec-await-merge"), "specs")
        self.assertEqual(graph.workspace_for("write-code"), "project")

    def test_workspace_for_phase_resolves_a_phases_repo_across_its_stages(self):
        graph = parse_graph(
            "entry: spec-writer\n\n"
            "workspace:\n"
            "  spec-writer       specs\n"
            "  spec-await-merge  specs\n\n"
            "phase:\n"
            "  spec-writer       spec\n"
            "  spec-await-merge  spec\n"
            "  write-code        code\n\n"
            "edges:\n  spec-writer  done  write-code\n"
        )
        self.assertEqual(graph.workspace_for_phase("spec"), "specs")
        self.assertEqual(graph.workspace_for_phase("code"), "project")

    def test_workspace_for_phase_falls_back_to_the_default_for_an_undeclared_phase(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.workspace_for_phase(None), "project")
        self.assertEqual(graph.workspace_for_phase("code"), "project")

    def test_display_block_resolves_a_stage_to_its_declared_phrase(self):
        graph = parse_graph(
            "entry: code-await-merge\n\n"
            "display:\n"
            "  code-await-merge  Review the PR\n"
            "  write-code        Coding\n"
        )
        self.assertEqual(graph.display_for("code-await-merge"), "Review the PR")
        self.assertEqual(graph.display_for("write-code"), "Coding")

    def test_display_for_a_stage_absent_from_the_block_returns_none(self):
        graph = parse_graph(
            "entry: build\n\n"
            "display:\n"
            "  build  Coding\n"
        )
        self.assertIsNone(graph.display_for("review"))

    def test_display_for_returns_none_when_the_bundle_declares_no_display_block(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertIsNone(graph.display_for("build"))

    def test_display_block_splits_only_on_the_first_run_of_whitespace(self):
        graph = parse_graph(
            "entry: code-await-merge\n\n"
            "display:\n"
            "  code-await-merge  Review the PR\n"
        )
        self.assertEqual(graph.display_for("code-await-merge"), "Review the PR")

    def test_disposition_block_resolves_an_outcome_to_its_declared_value(self):
        graph = parse_graph(
            "entry: build\n\n"
            "disposition:\n"
            "  merged     completed\n"
            "  abandoned  abandoned\n"
        )
        self.assertEqual(graph.disposition_for("merged"), "completed")
        self.assertEqual(graph.disposition_for("abandoned"), "abandoned")

    def test_disposition_for_an_undeclared_outcome_returns_none(self):
        graph = parse_graph(
            "entry: build\n\n"
            "disposition:\n"
            "  merged  completed\n"
        )
        self.assertIsNone(graph.disposition_for("abandoned"))

    def test_disposition_returns_none_for_every_outcome_when_the_bundle_declares_none(self):
        graph = parse_graph("entry: build\n\nedges:\n  build  done  review\n")
        self.assertEqual(graph.disposition, {})
        self.assertIsNone(graph.disposition_for("done"))

    def test_ignores_prose_and_blank_lines(self):
        graph = parse_graph(
            "# Standard - spec to merge\n"
            "\n"
            "Some documentation prose that is not a section.\n"
            "\n"
            "entry: build\n"
            "\n"
            "edges:\n"
            "  build  done  review\n"
        )
        self.assertEqual(graph.entry, "build")
        self.assertEqual(graph.target("build", "done"), "review")
        self.assertEqual(graph.file_for("build"), "build")

    def test_malformed_nodes_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "nodes:\n"
                "  build  coder  extra\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("nodes", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_edges_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "edges:\n"
                "  build\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("edges", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_edges_line_with_extra_trailing_tokens_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "edges:\n"
                "  build  done  review  primary  junk\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("edges", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_signals_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "signals:\n"
                "  review  review_rounds\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("signals", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_workspace_block_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "workspace:\n"
                "  build  specs  extra\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("workspace", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_phase_block_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "phase:\n"
                "  build  code  extra\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("phase", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_display_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "display:\n"
                "  build\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("display", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_pass_end_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "pass-end:\n"
                "  build  done  extra\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("pass-end", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)

    def test_malformed_disposition_line_raises_with_line_number(self):
        with self.assertRaises(ValueError) as ctx:
            parse_graph(
                "entry: build\n"
                "\n"
                "disposition:\n"
                "  merged completed extra\n"
            )
        self.assertIn("line 4", str(ctx.exception))
        self.assertIn("disposition", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, IndexError)


class TestBareHookLine(unittest.TestCase):
    def test_a_known_hook_alone_on_its_line_is_refused_naming_line_and_hook(self):
        text = "entry: build\n\nhooks:\n  pr_merge\n"
        with self.assertRaises(ValueError) as ctx:
            parse_graph(text)
        self.assertEqual(
            str(ctx.exception),
            "line 4: hooks: 'pr_merge' is alone on its line, needs 2 token(s) after it",
        )

    def test_an_unknown_hook_alone_on_its_line_still_parses(self):
        graph = parse_graph("entry: build\n\nhooks:\n  not_a_hook\n")
        self.assertEqual(graph.hook_lines, ((4, "not_a_hook"),))
