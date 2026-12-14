import unittest

from lightcycle.domain.work.frozen_inputs import FrozenInputs


def _entry(value, step, name="pr-outcome", label=None):
    return {"name": name, "label": label, "value": value, "step": step}


class TestFrozenInputs(unittest.TestCase):
    def test_dropping_the_current_version_promotes_the_next(self):
        other = dict(_entry("keep", "s9", name="design"), history=[])
        current = dict(_entry("new", "s3"), history=[_entry("mid", "s2"), _entry("old", "s1")])
        body = {"context": {"repo": "r"}, "item": [current, other], "previous": None}

        stripped = FrozenInputs(body).without("pr-outcome", None, {"s3"})

        self.assertEqual(
            stripped["item"],
            [dict(_entry("mid", "s2"), history=[_entry("old", "s1")]), other])
        self.assertEqual(stripped["context"], {"repo": "r"})
        self.assertIsNone(stripped["previous"])
        self.assertEqual(current["value"], "new")

        gone = FrozenInputs(body).without("pr-outcome", None, {"s1", "s2", "s3"})
        self.assertEqual(gone["item"], [other])

    def test_previous_outputs_are_filtered_by_source(self):
        mine = _entry("a", "s1")
        labelled = _entry("b", "s1", label="x")
        body = {
            "item": [dict(_entry("item row", None), history=[_entry("a", "s1")])],
            "previous": {"step": "s1", "report": "r", "outputs": [mine, labelled]},
        }

        stripped = FrozenInputs(body).without("pr-outcome", None, {"s1"})

        self.assertEqual(stripped["previous"]["outputs"], [labelled])
        self.assertEqual(stripped["previous"]["report"], "r")
        self.assertEqual(stripped["item"], [dict(_entry("item row", None), history=[])])

        by_item_row = FrozenInputs(body).without("pr-outcome", None, {None})
        self.assertEqual(by_item_row["item"], [dict(_entry("a", "s1"), history=[])])
        self.assertEqual(by_item_row["previous"]["outputs"], [mine, labelled])


if __name__ == "__main__":
    unittest.main()
