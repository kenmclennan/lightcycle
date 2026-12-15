import datetime
import unittest

from lightcycle.domain.work import DayFilter, DayTree

TODAY = datetime.date(2026, 12, 15)
COUNTS = {
    datetime.date(2026, 12, 15): 2,
    datetime.date(2026, 12, 14): 1,
    datetime.date(2026, 12, 1): 3,
    datetime.date(2026, 11, 30): 4,
    datetime.date(2026, 11, 2): 1,
}


def _rows(nodes):
    return [("  " * n.depth) + n.label + " " + str(n.count) for n in nodes]


class TestDayFilter(unittest.TestCase):
    def test_contains_is_inclusive_at_both_ends(self):
        week = DayFilter.week_of(datetime.date(2026, 12, 9))

        self.assertEqual(week.start, datetime.date(2026, 12, 7))
        self.assertEqual(week.end, datetime.date(2026, 12, 13))
        self.assertTrue(week.contains(datetime.date(2026, 12, 7)))
        self.assertTrue(week.contains(datetime.date(2026, 12, 13)))
        self.assertFalse(week.contains(datetime.date(2026, 12, 6)))
        self.assertFalse(week.contains(datetime.date(2026, 12, 14)))

    def test_a_month_runs_from_its_first_to_its_last_day(self):
        month = DayFilter.month_of(datetime.date(2026, 2, 10))

        self.assertEqual((month.start, month.end), (datetime.date(2026, 2, 1), datetime.date(2026, 2, 28)))

    def test_all_time_contains_every_day(self):
        self.assertTrue(DayFilter.all_time().contains(datetime.date(1999, 1, 1)))

    def test_labels_name_the_range(self):
        week = DayFilter.week_of(TODAY)

        self.assertEqual(DayFilter.day(TODAY).label(TODAY), "2026-12-15")
        self.assertEqual(DayFilter.month_of(TODAY).label(TODAY), "December 2026")
        self.assertEqual(DayFilter.all_time().label(TODAY), "All time")
        self.assertEqual(week.label(TODAY), "This week (2026-12-14 to 2026-12-15)")
        self.assertEqual(week.label(datetime.date(2026, 12, 20)), "This week (2026-12-14 to 2026-12-20)")
        self.assertEqual(week.label(datetime.date(2026, 12, 21)), "Week of 14 Dec (2026-12-14 to 2026-12-20)")

    def test_titles_name_the_range(self):
        self.assertEqual(DayFilter.day(TODAY).title(), "Tuesday 15 December 2026")
        self.assertEqual(DayFilter.week_of(TODAY).title(), "Week of 14 Dec (2026-12-14 to 2026-12-20)")
        self.assertEqual(DayFilter.month_of(TODAY).title(), "December 2026")
        self.assertEqual(DayFilter.all_time().title(), "All time")


class TestDayTree(unittest.TestCase):
    def test_the_worked_example_tree(self):
        nodes = DayTree.build(COUNTS, TODAY, "All time", True)

        rows = _rows(nodes)
        self.assertEqual(rows[0], "All time 11")
        self.assertEqual(rows[1], "December 2026 6")
        self.assertEqual(rows[2], "  This week 3")
        self.assertEqual(rows[3], "    2026-12-15 Tue  today 2")
        self.assertEqual(rows[4], "    2026-12-14 Mon 1")
        self.assertEqual(rows[5], "  Week of 30 Nov 3")
        self.assertEqual(nodes[5].filter.start, datetime.date(2026, 12, 1))
        self.assertEqual(nodes[5].filter.end, datetime.date(2026, 12, 6))
        self.assertEqual(rows[6], "    2026-12-01 Tue 3")
        self.assertEqual(rows[7], "November 2026 5")
        self.assertEqual(rows[8], "  Week of 30 Nov 4")
        self.assertEqual(rows[9], "    2026-11-30 Mon 4")
        self.assertEqual(rows[10], "  Week of 2 Nov 1")

    def test_a_week_straddling_two_months_appears_under_both_with_clipped_counts(self):
        nodes = DayTree.build(COUNTS, TODAY, "All time", True)

        straddling = [n for n in nodes if n.label == "Week of 30 Nov"]
        self.assertEqual([n.count for n in straddling], [3, 4])
        self.assertEqual(
            [(n.filter.start, n.filter.end) for n in straddling],
            [(datetime.date(2026, 12, 1), datetime.date(2026, 12, 6)),
             (datetime.date(2026, 11, 30), datetime.date(2026, 11, 30))],
        )

    def test_include_today_adds_a_zero_row_only_when_asked(self):
        counts = {datetime.date(2026, 12, 1): 1}

        with_today = DayTree.build(counts, TODAY, "All", True)
        without = DayTree.build(counts, TODAY, "All", False)

        self.assertIn("2026-12-15 Tue  today", [n.label for n in with_today])
        self.assertNotIn("2026-12-15 Tue  today", [n.label for n in without])
        self.assertEqual(without[0].label, "All")
        self.assertEqual(without[1].label, "December 2026")

    def test_initial_open_is_the_current_month_and_week_only(self):
        nodes = DayTree.build(COUNTS, TODAY, "All time", True)

        opened = DayTree.initial_open(nodes, TODAY)

        self.assertEqual(sorted(nodes[i].label for i in opened), ["December 2026", "This week"])
        hidden = [i for i in range(len(nodes)) if any(a not in opened for a in DayTree.ancestors(nodes, i))]
        self.assertEqual(len(hidden), 5)

    def test_cursor_falls_back_from_selection_to_today_to_the_all_row(self):
        nodes = DayTree.build(COUNTS, TODAY, "All time", True)
        done_nodes = DayTree.build({datetime.date(2026, 12, 1): 1}, TODAY, "All", False)

        on_selection = DayTree.cursor_for(nodes, DayFilter.day(datetime.date(2026, 12, 14)), TODAY)
        on_today = DayTree.cursor_for(nodes, DayFilter.day(datetime.date(2020, 1, 1)), TODAY)
        on_all = DayTree.cursor_for(done_nodes, DayFilter.day(datetime.date(2020, 1, 1)), TODAY)

        self.assertEqual(nodes[on_selection].label, "2026-12-14 Mon")
        self.assertEqual(nodes[on_today].label, "2026-12-15 Tue  today")
        self.assertEqual(on_all, 0)
        self.assertEqual(DayTree.cursor_for(nodes, None, TODAY), 0)
