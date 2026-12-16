import unittest

from lightcycle.cli_commands import COMMANDS, build_parser
from tests.support.harness import DEFAULT_WORKFLOW, Harness
from tests.support.step_factory import create_owned_step

LONG = " ".join("word%d" % i for i in range(35)) + "."
SHORT = "worth keeping"


def _activated(h):
    item = h.store.create_item("an item", "a description")
    rc, out, err = h.run(
        "set", item, "--state", "active", "--workflow", DEFAULT_WORKFLOW, "--step", "build"
    )
    assert rc == 0, err
    return item, out.strip()


class TestDoneOnAStep(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        self.item, self.step = _activated(self.h)

    def test_a_long_note_closes_the_step_and_is_stored(self):
        rc, out, err = self.h.run("done", self.step, "done", "--note", LONG)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_step(self.step).state, "done")
        self.assertEqual(self.h.store.get_step(self.step).report, LONG)

    def test_the_same_command_with_a_short_note_succeeds_and_stores_it(self):
        rc, out, err = self.h.run("done", self.step, "done", "--note", SHORT)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_step(self.step).state, "done")
        self.assertEqual(self.h.store.get_step(self.step).report, SHORT)
        self.assertNotIn(SHORT, self.h.store.get_step(out.strip()).notes or "")

    def test_a_compliant_done_still_prints_the_next_step_id(self):
        rc, out, err = self.h.run("done", self.step, "done", "--note", SHORT)
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip())

    def test_multiple_note_words_are_stored_as_one_joined_text(self):
        rc, out, err = self.h.run("done", self.step, "done", "--note", *LONG.split())
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_step(self.step).report, LONG)


class TestDoneOnAnItem(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        self.item = self.h.store.create_item("an item", "a description")

    def test_a_long_note_closes_the_item_and_is_stored(self):
        rc, out, err = self.h.run(
            "done", self.item, "done", "--note", LONG, "--disposition", "completed"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_node(self.item).state, "done")
        self.assertEqual(self.h.store.get_node(self.item).note, LONG)

    def test_short_note_closes_the_item_and_is_stored(self):
        rc, out, err = self.h.run(
            "done", self.item, "done", "--note", SHORT, "--disposition", "completed"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_node(self.item).note, SHORT)

    def test_a_long_note_with_an_undeclared_outcome_reports_the_outcome_refusal(self):
        rc, out, err = self.h.run("done", self.item, "no-such-outcome", "--note", LONG)
        self.assertNotEqual(rc, 0)
        self.assertIn("not bundle-declared", err)
        self.assertNotEqual(self.h.store.get_node(self.item).state, "done")


class TestCloseStoresItsNote(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        self.item = self.h.store.create_item("an item", "a description")

    def test_a_long_note_closes_the_item_and_is_stored(self):
        rc, out, err = self.h.run("close", self.item, "--note", LONG)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_node(self.item).state, "done")
        self.assertEqual(self.h.store.get_node(self.item).note, LONG)

    def test_short_note_closes_and_is_stored(self):
        rc, out, err = self.h.run("close", self.item, "--note", SHORT)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.h.store.get_node(self.item).note, SHORT)

    def test_a_step_given_to_close_is_refused(self):
        step = create_owned_step(self.h.store, "build: x", stage="build", role="agent")
        rc, out, err = self.h.run("close", step, "--note", LONG)
        self.assertEqual(rc, 2)
        self.assertIn("lc done", err)


class TestNewStepStoresItsNote(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        self.item, self.entry_step = _activated(self.h)

    def _step_count(self):
        return len(self.h.store.all_nodes())

    def test_a_long_note_creates_the_step_carrying_it(self):
        self.h.store.complete_node(self.entry_step, "done")
        before = self._step_count()
        rc, out, err = self.h.run(
            "new", "step", "", "--step", "build", "--parent", self.item, "--note", LONG
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._step_count(), before + 1)
        self.assertIn(LONG, self.h.store.get_step(out.strip()).notes)

    def test_short_note_creates_the_step(self):
        self.h.store.complete_node(self.entry_step, "done")
        before = self._step_count()
        rc, out, err = self.h.run(
            "new", "step", "", "--step", "build", "--parent", self.item, "--note", SHORT
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._step_count(), before + 1)

    def test_missing_parent_is_refused(self):
        rc, out, err = self.h.run(
            "new", "step", "", "--step", "build", "--note", LONG
        )
        self.assertEqual(rc, 2)
        self.assertIn("--parent", err)


class TestSetWaitingStoresParkFields(unittest.TestCase):
    def setUp(self):
        self.h = Harness(["coder", "reviewer"])
        _, self.step = _activated(self.h)

    def _park(self):
        return self.h.store.get_step(self.step).park

    def test_one_long_field_is_stored(self):
        rc, out, err = self.h.run(
            "set", self.step, "--state", "waiting", "--needs", LONG, "--reason", "short one"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._park().needs, LONG)

    def test_two_long_fields_are_stored(self):
        rc, out, err = self.h.run(
            "set", self.step, "--state", "waiting", "--needs", LONG, "--reason", LONG,
            "--tried", "short one",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._park().needs, LONG)
        self.assertEqual(self._park().reason, LONG)

    def test_a_long_tried_is_stored(self):
        rc, out, err = self.h.run(
            "set", self.step, "--state", "waiting", "--needs", "decide X",
            "--reason", "needed a decision", "--tried", LONG,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._park().tried, LONG)

    def test_three_clean_fields_are_written(self):
        rc, out, err = self.h.run(
            "set", self.step, "--state", "waiting", "--needs", "decide X",
            "--reason", "needed a decision", "--tried", "two options",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._park().needs, "decide X")
        self.assertEqual(self._park().tried, "two options")

    def test_missing_reason_is_refused(self):
        rc, out, err = self.h.run(
            "set", self.step, "--state", "waiting", "--needs", LONG
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("--reason", err)
        self.assertFalse(self._park())

    def test_free_form_notes_are_stored(self):
        rc, out, err = self.h.run("set", self.step, "--notes", LONG)
        self.assertEqual(rc, 0, err)
        self.assertIn(LONG, self.h.store.get_step(self.step).notes)


class TestUnknownIdReportsThatRefusal(unittest.TestCase):
    def test_every_verb_reports_unknown_id(self):
        h = Harness(["coder", "reviewer"])
        for verb, args in (
            ("done", ("done", "--note", LONG)),
            ("close", ("--note", LONG)),
            ("set", ("--state", "waiting", "--needs", LONG, "--reason", LONG)),
        ):
            rc, out, err = h.run(verb, "NOPE-1", *args)
            self.assertNotEqual(rc, 0, verb)
            self.assertIn("unknown node", err, verb)


class TestHelp(unittest.TestCase):
    def test_done_and_set_help_state_no_limits(self):
        for verb, option in (("done", "--note"), ("set", "--needs")):
            text = "".join(build_parser(COMMANDS[verb]).format_help().split())
            self.assertIn(option, text)
            self.assertNotIn("plain-language", text)


if __name__ == "__main__":
    unittest.main()
