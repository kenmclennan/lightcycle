import re

from lightcycle.domain.feedback.mention import MentionToken

LC_MARKER = "<!-- lc -->"

_DECISION_RE = re.compile(r"<!-- lc:decision=(\w+) -->")
_SHA_RE = re.compile(r"<!-- lc:sha=(\w+) -->")


def thread_key(comment):
    return comment.in_reply_to_id or comment.id


def outstanding_threads(comments):
    threads = {}
    for c in sorted(comments, key=lambda c: c.created_at):
        if LC_MARKER in c.body:
            continue
        key = thread_key(c)
        if key is None:
            continue
        threads.setdefault(key, []).append(c)
    kept = []
    for thread in threads.values():
        author = thread[-1].author.casefold()
        run = []
        for c in reversed(thread):
            if c.author.casefold() != author:
                break
            run.append(c)
        kept.extend(reversed(run))
    return kept


def is_engine_marked(comment):
    return LC_MARKER in comment.body


def review_gate_wanted(review):
    return review.state == "CHANGES_REQUESTED" or bool(review.body.strip())


def review_has_signal(review):
    if review.state == "CHANGES_REQUESTED":
        return True
    if review.state == "COMMENTED":
        return bool(review.body.strip())
    return False


def outstanding_reviews(reviews, inline_comments, mention_token):
    linked = {c.review_id for c in inline_comments if c.review_id is not None}
    token = MentionToken(mention_token)
    return [
        r for r in reviews
        if review_has_signal(r)
        and (
            (r.id is not None and r.id in linked)
            or token.opens_a_line_of(r.body)
        )
    ]


def parse_decision(body):
    m = _DECISION_RE.search(body)
    return m.group(1) if m else None


def parse_decision_sha(body):
    m = _SHA_RE.search(body)
    return m.group(1) if m else None
