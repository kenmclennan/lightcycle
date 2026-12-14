import io
import unittest
from contextlib import redirect_stdout, redirect_stderr

from lightcycle import cli
from lightcycle.commands.shared import render_field_refusal
from lightcycle.application.flow import BlockInput, BlockStepUseCase
from lightcycle.domain.work import FieldRefusal
from tests.support.fake_store import FakeStore
from tests.support.harness import DEFAULT_WORKFLOW, Harness
from tests.support.step_factory import create_owned_step


def call(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(list(args)) or 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class FakeConfig:
    def max_title_length(self):
        return 200

    def is_worker(self):
        return False


class FakeContainer:
    def __init__(self, store):
        self.store = store
        self.config = FakeConfig()


class TestCmdSetRefusesFlagsOutsideState(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))

    def test_needs_without_state_waiting_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        BlockStepUseCase(self.store).execute(
            BlockInput(step=bid, needs="pick a colour", reason="needed a decision")
        )
        rc, out, err = call(cli.cmd_set, bid, "--needs", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--needs", err)
        self.assertIn("waiting", err)
        t = self.store.get_node(bid)
        self.assertEqual(t.park.needs, "pick a colour")

    def test_waiting_without_reason_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--state", "waiting", "--needs", "decide X")
        self.assertEqual(rc, 2)
        self.assertIn("--reason", err)
        t = self.store.get_node(bid)
        self.assertEqual(t.role, "agent")
        self.assertIsNone(t.needs)

    def test_waiting_refuses_generic_edit_flags(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(
            cli.cmd_set, bid, "--state", "waiting", "--needs", "decide X", "--title", "renamed"
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--title", err)
        t = self.store.get_node(bid)
        self.assertEqual(t.role, "agent")

    def test_ready_refuses_any_other_flag(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="human")
        rc, out, err = call(cli.cmd_set, bid, "--state", "ready", "--title", "renamed")
        self.assertNotEqual(rc, 0)
        self.assertIn("--title", err)

    def test_in_progress_refuses_any_other_flag(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--state", "in_progress", "--description", "d")
        self.assertNotEqual(rc, 0)
        self.assertIn("--description", err)

    def test_active_refuses_generic_edit_flags(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, item, "--state", "active", "--title", "renamed")
        self.assertNotEqual(rc, 0)
        self.assertIn("--title", err)

    def test_unknown_state_is_still_refused_with_its_own_message(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--state", "bogus")
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown --state", err)

    def test_unknown_state_points_to_close_and_done_for_ending_a_node(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--state", "bogus")
        self.assertNotEqual(rc, 0)
        self.assertIn("lc close", err)
        self.assertIn("lc done", err)

    def test_unknown_state_points_to_reopen_for_reopening_a_closed_item(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--state", "in_progress")
        self.assertNotEqual(rc, 0)
        self.assertIn("lc reopen", err)

    def test_generic_edit_with_allowed_flags_succeeds(self):
        iid = self.store.create_item("an item", "old")
        rc, out, err = call(cli.cmd_set, iid, "--description", "d")
        self.assertEqual(rc, 0)
        self.assertEqual(self.store.get_item(iid).description, "d")

    def test_notes_replaces_existing_notes(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        self.store.note(bid, "old note")
        rc, out, err = call(cli.cmd_set, bid, "--notes", "replacement")
        self.assertEqual(rc, 0, err)
        t = self.store.get_node(bid)
        self.assertEqual(t.notes, "replacement")

    def test_notes_empty_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        self.store.note(bid, "old note")
        rc, out, err = call(cli.cmd_set, bid, "--notes", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--notes", err)
        self.assertIn("--unset", err)
        t = self.store.get_node(bid)
        self.assertEqual(t.notes, "old note")

    def test_unset_notes_clears_notes(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        self.store.note(bid, "old note")
        rc, out, err = call(cli.cmd_set, bid, "--unset", "notes")
        self.assertEqual(rc, 0, err)
        t = self.store.get_node(bid)
        self.assertFalse(t.notes)

    def test_notes_combined_with_state_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(
            cli.cmd_set, bid, "--state", "waiting", "--needs", "decide X", "--notes", "x"
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--notes", err)

    def test_several_wrong_fields_are_listed_together_and_agree_in_number(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--needs", "x", "--reason", "y")
        self.assertEqual(rc, 2)
        self.assertEqual(err, "--needs, --reason belong to a step, not an item\n")

    def test_a_state_of_the_wrong_type_names_what_the_type_takes(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--state", "waiting")
        self.assertEqual(rc, 2)
        self.assertEqual(
            err,
            "--state waiting applies to a step, not an item; "
            "an item takes --state active, --state backlogged\n",
        )


class TestCmdSetRefusesReopeningAClosedStepWithAnOpenSuccessor(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))
        item = self.store.create_item("x", "d", shortcode="OWN")
        self.a = self.store.create_step(stage="write-code", role="agent", item=item)
        self.store.claim_ready("agent", "w1")
        self.store.complete_step_atomic(self.a, "done", "w1", None)
        self.b = self.store.create_step(
            stage="code-open-pr", role="agent", item=item, previous=self.a)

    def test_state_waiting_exits_1_naming_the_successor_and_changes_nothing(self):
        rc, out, err = call(
            cli.cmd_set, self.a, "--state", "waiting", "--needs", "n", "--reason", "r")
        self.assertEqual(rc, 1)
        self.assertIn(self.b, err)
        self.assertEqual(self.store.get_node(self.a).state, "done")
        self.assertIsNone(self.store.get_node(self.a).park.needs)


class TestCmdSetReopeningAClosedStepClearsItsClose(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        self.store = self.h.store
        item = self.store.create_item("x", "d", shortcode="OWN")
        self.item = item
        self.a = create_owned_step(self.store, "a", role="agent", item=item, stage="build")
        self.store.claim_ready("agent", "w1")
        self.store.complete_step_atomic(self.a, "done", "w1", None)

    def test_waiting_then_ready_clear_outcome_and_closed_at_and_keep_the_done_row(self):
        self.assertEqual(self.store.get_node(self.a).outcome, "done")
        for state, extra in (
            ("waiting", ["--needs", "n", "--reason", "r"]),
            ("ready", []),
        ):
            rc, _, err = self.h.run("set", self.a, "--state", state, *extra)
            self.assertEqual(rc, 0, err)
            node = self.store.get_node(self.a)
            self.assertIsNone(node.outcome)
            self.assertIsNone(node.closed_at)
            self.assertIn("done", [st for st, _ in self.store.history(self.a)])

    def test_show_of_the_successor_prints_no_none_outcome(self):
        b = self.store.create_step(
            stage="code-open-pr", role="agent", item=self.item, previous=self.a)
        self.store.set_report(self.a, "prior report")
        self.store.update_state(self.a, "waiting")
        rc, out, err = self.h.run("show", b)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("(None)", out)


class TestRenderFieldRefusalOfNoStructure(unittest.TestCase):
    def test_a_field_owned_by_neither_structure_says_so(self):
        refusal = FieldRefusal(fields=("goal",), requested_type="item", owner=None)
        self.assertEqual(render_field_refusal(refusal), "--goal belongs to no structure")


class TestCmdSetEmptyStringIsNeverAValue(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))

    def test_title_empty_is_refused(self):
        iid = self.store.create_item("original title", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--title", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--title", err)
        self.assertEqual(self.store.get_item(iid).title, "original title")

    def test_description_empty_is_refused(self):
        iid = self.store.create_item("an item", "original description")
        rc, out, err = call(cli.cmd_set, iid, "--description", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--description", err)
        self.assertIn("--unset description", err)
        self.assertEqual(self.store.get_item(iid).description, "original description")

    def test_project_empty_is_refused(self):
        iid = self.store.create_item("an item", "a description", project="alpha")
        rc, out, err = call(cli.cmd_set, iid, "--project", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--unset project", err)
        self.assertEqual(self.store.get_item(iid).project, "alpha")

    def test_workflow_empty_is_refused(self):
        iid = self.store.create_item("an item", "a description", workflow="custom@sha")
        rc, out, err = call(cli.cmd_set, iid, "--workflow", "")
        self.assertNotEqual(rc, 0)
        self.assertIn("--unset workflow", err)
        self.assertEqual(self.store.get_item(iid).workflow, "custom@sha")

    def test_label_empty_is_refused(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--label", "")
        self.assertNotEqual(rc, 0)

    def test_tried_empty_combined_with_state_waiting_is_refused_before_parking(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(
            cli.cmd_set, bid, "--state", "waiting", "--needs", "X", "--reason", "Y", "--tried", ""
        )
        self.assertNotEqual(rc, 0)
        t = self.store.get_node(bid)
        self.assertEqual(t.role, "agent")
        self.assertFalse(t.park)

    def test_state_waiting_with_blank_needs_is_still_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(
            cli.cmd_set, bid, "--state", "waiting", "--needs", "", "--reason", "y"
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--needs", err)
        t = self.store.get_node(bid)
        self.assertIsNone(t.park.needs)

    def test_state_waiting_with_blank_reason_is_still_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(
            cli.cmd_set, bid, "--state", "waiting", "--needs", "x", "--reason", ""
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--reason", err)
        t = self.store.get_node(bid)
        self.assertIsNone(t.park.needs)

    def test_unset_description_clears_description(self):
        iid = self.store.create_item("an item", "original description")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "description")
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.store.get_item(iid).description)

    def test_unset_project_clears_project(self):
        iid = self.store.create_item("an item", "a description", project="alpha")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "project")
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.store.get_item(iid).project)

    def test_unset_workflow_clears_workflow(self):
        iid = self.store.create_item("an item", "a description", workflow="custom@sha")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "workflow")
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.store.get_item(iid).workflow)

    def test_unset_several_fields_in_one_call(self):
        iid = self.store.create_item(
            "an item", "original description", workflow="custom@sha"
        )
        rc, out, err = call(
            cli.cmd_set, iid, "--unset", "description", "--unset", "workflow"
        )
        self.assertEqual(rc, 0, err)
        item = self.store.get_item(iid)
        self.assertFalse(item.description)
        self.assertFalse(item.workflow)

    def test_unset_title_is_refused(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "title")
        self.assertNotEqual(rc, 0)
        self.assertIn("a title must not be blank", err)

    def test_unset_label_is_refused(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "label")
        self.assertNotEqual(rc, 0)
        self.assertIn("there is no way to clear a label this way", err)

    def test_unset_needs_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--unset", "needs")
        self.assertNotEqual(rc, 0)
        self.assertIn("--state ready", err)

    def test_unset_reason_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--unset", "reason")
        self.assertNotEqual(rc, 0)
        self.assertIn("--state ready", err)

    def test_unset_tried_is_refused(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--unset", "tried")
        self.assertNotEqual(rc, 0)
        self.assertIn("--state ready", err)

    def test_unset_description_on_a_step_is_refused_by_field_ownership(self):
        bid = create_owned_step(self.store, "build: x", stage="build", role="agent")
        rc, out, err = call(cli.cmd_set, bid, "--unset", "description")
        self.assertNotEqual(rc, 0)
        self.assertIn("--description", err)
        self.assertIn("a step", err)

    def test_unset_notes_on_an_item_is_refused_by_field_ownership(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "notes")
        self.assertNotEqual(rc, 0)
        self.assertIn("--notes", err)
        self.assertIn("an item", err)

    def test_value_and_unset_on_the_same_field_is_a_contradiction(self):
        iid = self.store.create_item("an item", "a description", project="alpha")
        rc, out, err = call(cli.cmd_set, iid, "--project", "x", "--unset", "project")
        self.assertNotEqual(rc, 0)
        self.assertIn("--project", err)
        self.assertEqual(self.store.get_item(iid).project, "alpha")

    def test_unset_combined_with_state_is_refused(self):
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(
            cli.cmd_set, iid, "--state", "active", "--unset", "description"
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--unset", err)

    def test_unset_description_alone_succeeds(self):
        iid = self.store.create_item("an item", "original description")
        rc, out, err = call(cli.cmd_set, iid, "--unset", "description")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("nothing to set", err)

    def test_depends_outside_active_is_refused(self):
        blocker = create_owned_step(self.store, "blocker", role="agent")
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--depends", blocker)
        self.assertNotEqual(rc, 0)
        self.assertIn("--depends", err)


class TestCmdSetProjectValidation(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))

    def test_unregistered_project_refuses_and_leaves_project_unchanged(self):
        iid = self.store.create_item("an item", "a description", project="alpha")
        rc, out, err = call(cli.cmd_set, iid, "--project", "totally-made-up")
        self.assertEqual(rc, 1)
        self.assertIn("totally-made-up", err)
        self.assertEqual(self.store.get_item(iid).project, "alpha")

    def test_registered_full_identity_succeeds_and_stores_the_short_name(self):
        self.store.add_project("acme/horde", shortcode="HORDE")
        iid = self.store.create_item("an item", "a description")
        rc, out, err = call(cli.cmd_set, iid, "--project", "acme/horde")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_item(iid).project, "horde")


class TestCmdSetRefusesFlagsOutsideStateViaHarness(unittest.TestCase):
    def test_active_with_valid_flags_succeeds(self):
        h = Harness(["coder", "reviewer"])
        item = h.store.create_item("st", "a description")
        rc, step_id, err = h.run(
            "set", item, "--state", "active", "--workflow", DEFAULT_WORKFLOW, "--step", "build"
        )
        self.assertEqual(rc, 0)
        self.assertTrue(step_id.strip())

    def test_active_with_depends_blocks_the_entry_step_until_the_dependency_closes(self):
        h = Harness(["coder", "reviewer"])
        blocker = h.store.create_item("blocker item", "a description")
        item = h.store.create_item("st", "a description")
        rc, step_id, err = h.run(
            "set", item, "--state", "active", "--workflow", DEFAULT_WORKFLOW,
            "--step", "build", "--depends", blocker,
        )
        self.assertEqual(rc, 0, err)
        step_id = step_id.strip()
        self.assertTrue(step_id)
        self.assertNotIn(step_id, [t.id for t in h.store.ready_steps()])
        h.store.complete_node(blocker, "done")
        self.assertIn(step_id, [t.id for t in h.store.ready_steps()])

    def test_active_with_unknown_depends_id_is_refused_before_activation(self):
        h = Harness(["coder", "reviewer"])
        item = h.store.create_item("st", "a description")
        rc, out, err = h.run(
            "set", item, "--state", "active", "--workflow", DEFAULT_WORKFLOW,
            "--step", "build", "--depends", "does-not-exist",
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown node", err)
        self.assertEqual(h.store.get_node(item).state, "backlogged")

    def test_active_with_step_depends_id_is_refused_before_activation(self):
        h = Harness(["coder", "reviewer"])
        blocker = create_owned_step(h.store, "blocker", role="agent")
        item = h.store.create_item("st", "a description")
        rc, out, err = h.run(
            "set", item, "--state", "active", "--workflow", DEFAULT_WORKFLOW,
            "--step", "build", "--depends", blocker,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn(blocker, err)
        self.assertIn("not an item", err)
        self.assertEqual(h.store.get_node(item).state, "backlogged")


if __name__ == "__main__":
    unittest.main()


class TestCmdSetBacklogged(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        cli.set_container(FakeContainer(self.store))
        self.item = self.store.create_item("an item", "a description")
        self.pid = self.store.open_pass(self.item)
        self.run = self.store.open_run(self.item, self.pid, "code")
        self.step = self.store.create_step(stage="build", role="agent", item=self.item)

    def test_an_idle_item_is_backlogged_with_exit_zero(self):
        rc, out, err = call(cli.cmd_set, self.item, "--state", "backlogged")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.store.children(self.item), [])

    def test_a_guard_refusal_exits_one_and_leaves_the_store_alone(self):
        self.store.set_pr(self.run, "https://github.com/o/r/pull/1")
        rc, out, err = call(cli.cmd_set, self.item, "--state", "backlogged")
        self.assertEqual(rc, 1)
        self.assertIn("work in flight", err)
        self.assertEqual(len(self.store.children(self.item)), 1)

    def test_a_flag_combined_with_backlogged_is_refused_at_the_boundary(self):
        for flag, value in (
            ("--title", "x"), ("--description", "x"), ("--project", "x"),
            ("--workflow", "x"), ("--label", "x"), ("--step", "x"),
            ("--backlog", "x"), ("--depends", "x"),
        ):
            rc, out, err = call(cli.cmd_set, self.item, "--state", "backlogged", flag, value)
            self.assertEqual(rc, 2, flag)
            self.assertIn(flag, err)
        rc, out, err = call(
            cli.cmd_set, self.item, "--state", "backlogged", "--unset", "description"
        )
        self.assertEqual(rc, 2)
        rc, out, err = call(cli.cmd_set, self.item, "--state", "backlogged", "--notes", "x")
        self.assertEqual(rc, 2)
        self.assertEqual(len(self.store.children(self.item)), 1)

    def test_a_step_is_refused_naming_what_a_step_takes(self):
        rc, out, err = call(cli.cmd_set, self.step, "--state", "backlogged")
        self.assertEqual(rc, 2)
        self.assertIn("--state ready", err)
        self.assertIn("--state waiting", err)
        self.assertEqual(len(self.store.children(self.item)), 1)

    def test_an_unknown_state_lists_backlogged(self):
        rc, out, err = call(cli.cmd_set, self.item, "--state", "bogus")
        self.assertEqual(rc, 2)
        self.assertIn("use active, backlogged, ready, waiting", err)
