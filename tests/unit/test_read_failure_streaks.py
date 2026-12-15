import unittest

from lightcycle.domain.pool import ReadFailureStreaks


class TestReadFailureStreaks(unittest.TestCase):
    def test_a_read_failing_on_consecutive_polls_counts_them(self):
        streaks = ReadFailureStreaks()
        for now in (60.0, 120.0, 180.0):
            records = streaks.recorded({"list_prs a/b": "exit 1: boom"}, now)

        self.assertEqual(len(records), 1)
        self.assertEqual(
            (records[0].phase, records[0].ticks, records[0].first_at, records[0].last_at,
             records[0].unit),
            ("list_prs a/b", 3, 60.0, 180.0, "polls"))

    def test_a_poll_without_the_failure_drops_it_and_restarts_at_one(self):
        streaks = ReadFailureStreaks()
        streaks.recorded({"r a/b": "e"}, 1.0)
        before = streaks.recorded({"r a/b": "e"}, 2.0)
        self.assertEqual(before[0].ticks, 2)

        self.assertEqual(streaks.recorded({}, 3.0), ())
        after = streaks.recorded({"r a/b": "e"}, 4.0)

        self.assertEqual((after[0].ticks, after[0].first_at), (1, 4.0))

    def test_the_latest_error_replaces_the_earlier_one_and_keeps_first_at(self):
        streaks = ReadFailureStreaks()
        streaks.recorded({"r a/b": "exit 1: one"}, 1.0)
        records = streaks.recorded({"r a/b": "exit 1: two"}, 2.0)

        self.assertEqual((records[0].error, records[0].first_at), ("exit 1: two", 1.0))

    def test_two_targets_of_one_read_are_separate_and_one_can_recover(self):
        streaks = ReadFailureStreaks()
        both = {"pr_view u/1": "e", "pr_view u/2": "e"}
        streaks.recorded(both, 1.0)
        records = streaks.recorded(both, 2.0)
        self.assertEqual([(r.phase, r.ticks) for r in records],
                         [("pr_view u/1", 2), ("pr_view u/2", 2)])

        records = streaks.recorded({"pr_view u/2": "e"}, 3.0)

        self.assertEqual([(r.phase, r.ticks) for r in records], [("pr_view u/2", 3)])

    def test_clear_drops_every_record(self):
        streaks = ReadFailureStreaks()
        streaks.recorded({"r a/b": "e"}, 1.0)
        streaks.clear()

        self.assertEqual(streaks.recorded({"r a/b": "e"}, 2.0)[0].ticks, 1)
