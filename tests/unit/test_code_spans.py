import unittest

from lightcycle.domain.workflows.code_spans import CodeSpans


class TestByBlock(unittest.TestCase):
    def test_a_run_closes_at_the_next_run_of_the_same_length(self):
        self.assertEqual(CodeSpans("two ``a ` b\nc`` here").by_block(), [(1, "a ` b c")])

    def test_fenced_lines_are_read_one_at_a_time(self):
        text = "```\n`a\nb`\n```\n\n`c\nd`"
        self.assertEqual([span for _, span in CodeSpans(text).by_block()], ["c d"])

    def test_inline_triple_backticks_do_not_open_a_fence(self):
        text = "```x``` here\n`c\nd`"
        self.assertEqual([span for _, span in CodeSpans(text).by_block()], ["x", "c d"])

    def test_a_blockquoted_fence_is_read_one_line_at_a_time(self):
        self.assertEqual(CodeSpans("> ```\n> lc done\n> ```").by_block(), [])


if __name__ == "__main__":
    unittest.main()
