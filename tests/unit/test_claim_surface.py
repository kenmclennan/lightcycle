import copy
import unittest

from lightcycle.domain.work.claim_surface import single_copy


def _row(name, value, **extra):
    return dict({"name": name, "label": None, "value": value}, **extra)


def _typed(name, value, **extra):
    return dict({"type": name, "value": value}, **extra)


def _detail(key, value, kind="field"):
    return {"key": key, "kind": kind, "value": value}


def _leaves(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _leaves(v)
    elif isinstance(node, list):
        for v in node:
            yield from _leaves(v)
    else:
        yield node


class TestSingleCopy(unittest.TestCase):
    def test_each_value_appears_once_across_every_listing(self):
        names = ("spec", "pr-body", "checks-run")
        values = {name: "value of %s" % name for name in names}
        rows = [_row(n, values[n]) for n in names]
        typed = [_typed(n, values[n]) for n in names]
        surface = {
            "inputs": {
                "item": [_row(n, values[n], history=[_row(n, values[n])]) for n in names],
                "previous": {"outputs": rows},
            },
            "artifacts": typed,
            "item_artifacts": typed + [_typed("only-here", "value only here")],
            "outputs": {"report": None, "artifacts": rows},
            "records": [_typed(n, values[n], label=None) for n in names],
            "detail": [
                _detail("in:spec", values["spec"], "input"),
                _detail("out:pr-body", values["pr-body"], "output"),
                _detail("spec", values["spec"]),
            ],
        }

        result = single_copy(surface)

        leaves = list(_leaves(result))
        for value in list(values.values()) + ["value only here"]:
            self.assertEqual(leaves.count(value), 1, value)

    def test_the_first_listing_keeps_the_value_and_later_ones_name_it(self):
        surface = {
            "inputs": {
                "item": [
                    _row("spec", "specs/x.md", history=[]),
                    _row("pr-body", "Body text", history=[
                        _row("pr-body", "Old body"), _row("pr-body", "Body text"),
                    ]),
                ],
                "previous": {"outputs": [_row("pr-body", "Body text")]},
            },
            "item_artifacts": [
                _typed("spec", "specs/x.md"),
                _typed("pr-body", "Body text"),
                _typed("checks-run", "ran"),
            ],
            "detail": [
                _detail("in:pr-body", "Body text", "input"),
                _detail("spec", "specs/x.md"),
                _detail("session", "s1"),
            ],
        }

        self.assertEqual(single_copy(surface), {
            "inputs": {
                "item": [
                    _row("spec", "specs/x.md", history=[]),
                    _row("pr-body", "Body text", history=[
                        {"name": "pr-body", "label": None},
                        {"name": "pr-body", "label": None},
                    ]),
                ],
                "previous": {"outputs": [
                    {"name": "pr-body", "label": None, "value_in": "inputs.item"},
                ]},
            },
            "item_artifacts": [
                {"type": "spec", "value_in": "inputs.item"},
                {"type": "pr-body", "value_in": "inputs.item"},
                {"type": "checks-run", "value": "ran"},
            ],
            "detail": [
                {"key": "in:pr-body", "kind": "input", "value_in": "inputs.item"},
                {"key": "spec", "kind": "field", "value_in": "inputs.item"},
                {"key": "session", "kind": "field", "value": "s1"},
            ],
        })

    def test_each_listing_is_named_by_its_value_in_string(self):
        listings = (
            "artifacts", "item_artifacts", "inputs.previous.outputs",
            "outputs.artifacts", "records",
        )
        for position, keeper in enumerate(listings):
            rows = {name: [] for name in listings}
            for name in listings[position:]:
                rows[name] = [_typed("note", "body")]
            surface = {
                "inputs": {"item": [], "previous": {"outputs": rows["inputs.previous.outputs"]}},
                "artifacts": rows["artifacts"],
                "item_artifacts": rows["item_artifacts"],
                "outputs": {"report": None, "artifacts": rows["outputs.artifacts"]},
                "records": rows["records"],
                "detail": [_detail("out:note", "body", "output")],
            }

            result = single_copy(surface)

            self.assertEqual(result["detail"][0]["value_in"], keeper)

    def test_history_rows_keep_their_details_and_no_value(self):
        older = [
            _row("a", value, kind="text", step=step, at=at, **{"pass": "APP-1.p1"})
            for value, step, at in (("new", "APP-1.2", "t2"), ("old", "APP-1.1", "t1"))
        ]
        surface = {
            "inputs": {"item": [_row("a", "new", history=older)], "previous": None},
        }

        result = single_copy(surface)

        self.assertEqual(
            result["inputs"]["item"][0]["history"],
            [{k: v for k, v in row.items() if k != "value"} for row in older],
        )

    def test_a_superseded_value_listed_later_is_kept_there(self):
        surface = {
            "inputs": {
                "item": [_row("a", "new", history=[_row("a", "old"), _row("a", "older")])],
                "previous": None,
            },
            "outputs": {"report": None, "artifacts": [_row("a", "old")]},
            "records": [_typed("a", "old"), _typed("a", "older")],
        }

        result = single_copy(surface)

        self.assertEqual(result["outputs"]["artifacts"], [_row("a", "old")])
        self.assertEqual(result["records"], [
            {"type": "a", "value_in": "outputs.artifacts"},
            _typed("a", "older"),
        ])

    def test_a_value_listed_only_later_is_kept(self):
        surface = {
            "inputs": {"item": [_row("pr-body", "frozen")], "previous": None},
            "item_artifacts": [_typed("pr-body", "live")],
            "records": [_typed("pr-body", "superseded", label=None)],
        }

        result = single_copy(surface)

        self.assertEqual(result["item_artifacts"], [_typed("pr-body", "live")])
        self.assertEqual(result["records"], [_typed("pr-body", "superseded", label=None)])

    def test_the_same_value_under_another_name_or_label_is_kept(self):
        surface = {
            "inputs": {"item": [_row("pr-body", "same")], "previous": None},
            "item_artifacts": [_typed("notes", "same"), _typed("pr-body", "same", label="x")],
        }

        result = single_copy(surface)

        self.assertEqual(result["item_artifacts"], surface["item_artifacts"])

    def test_current_inputs_item_rows_are_never_altered(self):
        rows = [_row("pr-body", "same"), _row("pr-body", "same")]
        surface = {"inputs": {"item": rows, "previous": None}}

        result = single_copy(surface)

        self.assertEqual(result["inputs"]["item"], rows)

    def test_detail_rows_name_where_the_value_is(self):
        surface = {
            "inputs": {"item": [], "previous": None},
            "item_artifacts": [_typed("findings", "found"), _typed("spec", "specs/x.md")],
            "detail": [
                _detail("in:findings", "found", "input"),
                _detail("out:findings", "found", "output"),
                _detail("spec", "specs/x.md"),
                _detail("in:other", "found", "input"),
                _detail("session", "found"),
                _detail("report", "found"),
            ],
        }

        result = single_copy(surface)

        kept = {"value_in": "item_artifacts"}
        self.assertEqual(result["detail"], [
            dict({"key": "in:findings", "kind": "input"}, **kept),
            dict({"key": "out:findings", "kind": "output"}, **kept),
            dict({"key": "spec", "kind": "field"}, **kept),
            _detail("in:other", "found", "input"),
            _detail("session", "found"),
            _detail("report", "found"),
        ])

    def test_the_context_description_refers_to_the_top_level_one(self):
        surface = {
            "description": "the brief",
            "inputs": {
                "context": {"description": "the brief", "repo": "o/r"},
                "item": [],
                "previous": None,
            },
            "detail": [_detail("in:description", "the brief", "input")],
        }

        result = single_copy(surface)

        self.assertEqual(result["description"], "the brief")
        self.assertEqual(
            result["inputs"]["context"],
            {"description": {"value_in": "description"}, "repo": "o/r"},
        )
        self.assertEqual(
            result["detail"],
            [{"key": "in:description", "kind": "input", "value_in": "description"}],
        )

    def test_a_context_description_that_differs_from_the_live_one_is_kept(self):
        surface = {
            "description": "edited since",
            "inputs": {"context": {"description": "frozen"}, "item": [], "previous": None},
            "detail": [_detail("in:description", "frozen", "input")],
        }

        result = single_copy(surface)

        self.assertEqual(result["inputs"]["context"], {"description": "frozen"})
        self.assertEqual(result["detail"], surface["detail"])

    def test_an_absent_description_is_not_referred_to(self):
        surface = {
            "description": None,
            "inputs": {"context": {"description": None}, "item": [], "previous": None},
        }

        result = single_copy(surface)

        self.assertEqual(result["inputs"]["context"], {"description": None})

    def test_the_surface_passed_in_is_not_mutated(self):
        surface = {
            "description": "the brief",
            "inputs": {
                "context": {"description": "the brief"},
                "item": [_row("a", "v", history=[_row("a", "v")])],
                "previous": {"outputs": [_row("a", "v")]},
            },
            "item_artifacts": [_typed("a", "v")],
            "outputs": {"report": None, "artifacts": [_row("a", "v")]},
            "detail": [_detail("in:a", "v", "input")],
        }
        before = copy.deepcopy(surface)

        single_copy(surface)

        self.assertEqual(surface, before)


if __name__ == "__main__":
    unittest.main()
