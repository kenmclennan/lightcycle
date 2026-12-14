import unittest

from lightcycle.domain.feedback import roles_of, routed
from lightcycle.domain.feedback.mention import MentionToken
from lightcycle.ports.github import Comment, Review

_ROWS = (
    ("{t}", True),
    ("{t} rename it", True),
    ("   {t}: rename it", True),
    ("\t{t} rename it", True),
    ("\u00a0{t} rename it", True),
    ("{t}, please", True),
    ("{t}-bot", True),
    ("{t}\u2026now", True),
    ("Looks good.\r\n{t} rename it", True),
    ("Looks good.\r{t} rename it", True),
    ("Looks good.\n{t} rename it", True),
    ("```\n{t} fix\n```", True),
    ("{t}hen", False),
    ("{t}2", False),
    ("{t}\U0001F600", False),
    ("please {t} fix", False),
    ("> {t} fix", False),
    ("- {t} fix", False),
    ("**{t}** fix", False),
    ("`{t}` fix", False),
    ("foo{t}.com", False),
    ("", False),
    ("   ", False),
)


class TestMention(unittest.TestCase):
    def test_a_token_counts_only_at_a_line_start(self):
        for token in ("/lc", "@lc"):
            for template, expected in _ROWS:
                body = template.format(t=token)
                with self.subTest(token=token, body=body):
                    self.assertEqual(MentionToken(token).opens_a_line_of(body), expected)
            with self.subTest(token=token, body="wrong case"):
                self.assertFalse(MentionToken(token).opens_a_line_of(token.upper() + " fix"))
        self.assertFalse(MentionToken("@lc").opens_a_line_of("foo@lc.com"))
        self.assertFalse(MentionToken(None).opens_a_line_of("/lc fix"))
        self.assertFalse(MentionToken("").opens_a_line_of("/lc fix"))

    def test_each_route_needs_the_token_at_a_line_start(self):
        top_level, inline, reviews = [], [], []
        for suffix, body in (("mid", "please /lc fix"), ("start", "Looks good.\r\n  /lc: fix")):
            top_level.append(Comment(
                author="op", body=body, is_top_level=True, id="top-%s" % suffix, created_at=1.0))
            inline.append(Comment(
                author="op", body=body, is_top_level=False, id="inline-%s" % suffix,
                created_at=1.0, path="a.py", line=1))
            reviews.append(Review(
                author="op", body=body, created_at=1.0, state="COMMENTED", id="op-%s" % suffix))
            reviews.append(Review(
                author="bot", body=body, created_at=1.0, state="COMMENTED", id="bot-%s" % suffix))

        routes = routed(top_level, inline, reviews, roles_of(["op", "bot"], ["bot"]), "/lc")

        ids = sorted(i.id for i in routes.mention + routes.inline + routes.review)
        self.assertEqual(ids, ["bot-start", "inline-start", "op-start", "top-start"])
