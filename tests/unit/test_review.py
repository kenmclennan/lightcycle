import unittest

from lightcycle.domain.feedback import (
    LC_MARKER,
    outstanding_reviews,
    outstanding_threads,
    parse_decision,
    parse_decision_sha,
    review_has_signal,
    roles_of,
    thread_answered_by_operator,
    thread_key,
)
from lightcycle.ports.github import Comment, Review


class TestOutstandingThreads(unittest.TestCase):
    def _c(self, cid, author, ts, reply_to=None, body="x"):
        return Comment(
            author=author, body=body, is_top_level=False,
            id=cid, in_reply_to_id=reply_to, created_at=ts,
        )

    def test_another_bots_later_reply_supersedes_the_earlier_author(self):
        root = self._c("c1", "alice", 1000.0, body="please fix X and Y")
        reply = self._c("c2", "bob", 2000.0, "c1", "actually scratch that")

        self.assertEqual(outstanding_threads([root, reply]), [reply])

    def test_a_bots_own_thread_is_ordered_by_time_regardless_of_input_order(self):
        root = self._c("c1", "alice", 1000.0)
        reply = self._c("c2", "alice", 2000.0, "c1")

        self.assertEqual(outstanding_threads([reply, root]), [root, reply])

    def test_a_bots_own_reply_keeps_its_earlier_request(self):
        a1 = self._c("c1", "botA", 1.0)
        a2 = self._c("c2", "botA", 2.0, "c1")

        self.assertEqual(outstanding_threads([a1, a2]), [a1, a2])

    def test_only_the_newest_authors_run_is_kept(self):
        a1 = self._c("c1", "botA", 1.0)
        a2 = self._c("c2", "botA", 2.0, "c1")
        b3 = self._c("c3", "botB", 3.0, "c1")
        b5 = self._c("c5", "botB", 5.0, "c1")

        self.assertEqual(outstanding_threads([a1, a2, b3]), [b3])
        self.assertEqual(outstanding_threads([a1, b3, b5]), [b3, b5])

    def test_an_earlier_run_is_not_rejoined_after_another_author(self):
        a1 = self._c("c1", "botA", 1.0)
        b3 = self._c("c3", "botB", 3.0, "c1")
        a4 = self._c("c4", "botA", 4.0, "c1")

        self.assertEqual(outstanding_threads([a1, b3, a4]), [a4])

    def test_a_marked_reply_does_not_break_the_run(self):
        a1 = self._c("c1", "botA", 1.0)
        marked = self._c("c2", "botB", 2.0, "c1", LC_MARKER + " done")
        a2 = self._c("c3", "botA", 3.0, "c1")

        self.assertEqual(outstanding_threads([a1, marked, a2]), [a1, a2])

    def test_author_comparison_is_casefolded(self):
        c1 = self._c("c1", "BotA", 1.0)
        c2 = self._c("c2", "bota", 2.0, "c1")

        self.assertEqual(outstanding_threads([c1, c2]), [c1, c2])

    def test_a_single_comment_thread_is_unchanged(self):
        a1 = self._c("c1", "botA", 1.0)

        self.assertEqual(outstanding_threads([a1]), [a1])

    def test_a_marked_reply_does_not_clear_the_rest_of_its_thread(self):
        root = Comment(
            author="alice", body="please fix X and Y", is_top_level=False,
            id="c1", in_reply_to_id=None, created_at=1000.0,
        )
        marked_reply = Comment(
            author="bob", body=LC_MARKER + " done", is_top_level=False,
            id="c2", in_reply_to_id="c1", created_at=2000.0,
        )

        self.assertEqual(outstanding_threads([root, marked_reply]), [root])


class TestThreadKey(unittest.TestCase):
    def test_a_reply_keys_on_its_root(self):
        comment = Comment(
            author="alice", body="x", is_top_level=False,
            id="c2", in_reply_to_id="c1", created_at=1.0,
        )
        self.assertEqual(thread_key(comment), "c1")

    def test_a_root_comment_keys_on_itself(self):
        comment = Comment(
            author="alice", body="x", is_top_level=False,
            id="c1", in_reply_to_id=None, created_at=1.0,
        )
        self.assertEqual(thread_key(comment), "c1")


class TestReviewHasSignal(unittest.TestCase):
    def test_changes_requested_always_has_signal(self):
        review = Review(author="alice", body="", created_at=1.0, state="CHANGES_REQUESTED")
        self.assertTrue(review_has_signal(review))

    def test_commented_with_body_has_signal(self):
        review = Review(author="alice", body="looks off", created_at=1.0, state="COMMENTED")
        self.assertTrue(review_has_signal(review))

    def test_commented_without_body_has_no_signal(self):
        review = Review(author="alice", body="   ", created_at=1.0, state="COMMENTED")
        self.assertFalse(review_has_signal(review))

    def test_approved_has_no_signal(self):
        review = Review(author="alice", body="", created_at=1.0, state="APPROVED")
        self.assertFalse(review_has_signal(review))


def _linked(review_id):
    return Comment(
        author="alice", body="nit", is_top_level=False, id="c-" + review_id,
        path="a.py", line=1, created_at=1.0, review_id=review_id,
    )


class TestOutstandingReviews(unittest.TestCase):
    def test_a_review_with_signal_and_a_linked_inline_comment_is_outstanding(self):
        review = Review(
            author="alice", body="", created_at=1.0, state="CHANGES_REQUESTED", id="r1"
        )

        self.assertEqual(outstanding_reviews([review], [_linked("r1")], "@lc"), [review])

    def test_a_review_marking_its_own_body_is_still_outstanding_when_linked(self):
        review = Review(
            author="alice", body=LC_MARKER + " done", created_at=1.0,
            state="CHANGES_REQUESTED", id="r1",
        )

        self.assertEqual(outstanding_reviews([review], [_linked("r1")], "@lc"), [review])

    def test_a_marker_bodied_review_without_token_or_link_is_dropped(self):
        review = Review(
            author="alice", body=LC_MARKER + " done", created_at=1.0,
            state="CHANGES_REQUESTED", id="r1",
        )

        self.assertEqual(outstanding_reviews([review], [], "@lc"), [])

    def test_only_reviews_with_a_link_or_the_token_are_admitted(self):
        linked = Review(author="a", body="see inline", created_at=1.0, state="COMMENTED", id="r1")
        tokened = Review(author="a", body="@lc fix", created_at=1.0, state="COMMENTED", id="r2")
        neither = Review(author="a", body="all good", created_at=1.0, state="COMMENTED", id="r3")
        empty = Review(author="a", body="", created_at=1.0, state="CHANGES_REQUESTED", id="r4")
        no_id = Review(author="a", body="see inline", created_at=1.0, state="COMMENTED", id=None)

        result = outstanding_reviews(
            [linked, tokened, neither, empty, no_id], [_linked("r1")], "@lc"
        )

        self.assertEqual(result, [linked, tokened])

    def test_without_a_mention_token_only_a_linked_review_is_admitted(self):
        linked = Review(author="a", body="see inline", created_at=1.0, state="COMMENTED", id="r1")
        tokened = Review(author="a", body="@lc fix", created_at=1.0, state="COMMENTED", id="r2")

        result = outstanding_reviews([linked, tokened], [_linked("r1")], None)

        self.assertEqual(result, [linked])


class TestLeadingText(unittest.TestCase):
    def test_a_first_line_carrying_the_prefix_does_not_disturb_marker_parsing(self):
        body = "%s pushed the fix\n%s\n<!-- lc:sha=abc123 -->\n<!-- lc:decision=rework -->" % (
            "lead", LC_MARKER)

        self.assertEqual(parse_decision(body), "rework")
        self.assertEqual(parse_decision_sha(body), "abc123")


class TestRoles(unittest.TestCase):
    def test_a_review_bot_is_a_trusted_author_listed_as_one(self):
        roles = roles_of({"Ken", "Copilot"}, {"copilot", "ghost"})

        self.assertTrue(roles.is_bot("COPILOT"))
        self.assertFalse(roles.is_bot("ghost"))
        self.assertFalse(roles.is_trusted("ghost"))
        self.assertTrue(roles.is_trusted("ken"))
        self.assertFalse(roles.is_bot("ken"))

    def test_only_an_unmarked_later_operator_comment_answers_a_thread(self):
        roles = roles_of({"ken"}, set())
        root = Comment(author="m", body="x", is_top_level=False, id="c1", created_at=1.0)
        reply = Comment(
            author="ken", body="ok", is_top_level=False, id="c2", in_reply_to_id="c1",
            created_at=2.0)
        marked = Comment(
            author="ken", body=LC_MARKER, is_top_level=False, id="c3", in_reply_to_id="c1",
            created_at=3.0)
        earlier = Comment(
            author="ken", body="ok", is_top_level=False, id="c0", in_reply_to_id="c1",
            created_at=0.5)

        self.assertTrue(thread_answered_by_operator(root, [root, reply], roles))
        self.assertFalse(thread_answered_by_operator(root, [root, marked], roles))
        self.assertFalse(thread_answered_by_operator(root, [root, earlier], roles))
