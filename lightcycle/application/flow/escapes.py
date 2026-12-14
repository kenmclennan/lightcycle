import datetime
import json
from dataclasses import asdict

from lightcycle.domain.feedback import ReviewEscape
from lightcycle.domain.feedback.review_yield import (
    VIA_CHANGE_REQUEST,
    VIA_PR_COMMENT,
    CommentAuthor,
    authors_text,
    classify_source,
    latest_passing_verdict,
)
from lightcycle.domain.work import State


class EscapeRecorder:
    def __init__(self, store):
        self._store = store

    def record_change_request(self, flow, step, note):
        phase = flow.step_def(step.stage).phase
        run = self._store.current_run(step.item, phase)
        self._record(flow, step.id, step.item, run, VIA_CHANGE_REQUEST, note, (), frozenset())

    def record_pr_comment(self, flow, feedback_step_id, item, run, keys, authors, trusted):
        comments = json.dumps([
            asdict(CommentAuthor(key, author, classify_source([author], trusted)))
            for key, author in zip(keys, authors)
        ])
        self._record(
            flow, feedback_step_id, item, run, VIA_PR_COMMENT, "\n".join(keys), authors, trusted,
            comments)

    def _record(self, flow, trigger, item, run, via, note, authors, trusted, comments=None):
        if run is None:
            return
        verdict = self._passing_verdict(flow, item, run)
        if verdict is None:
            return
        self._store.record_escape(ReviewEscape(
            trigger_step=trigger, item=item, run_id=run.id, verdict_step=verdict.id, via=via,
            at=datetime.datetime.now().astimezone().isoformat(), note=note or None,
            source=classify_source(authors, trusted), authors=authors_text(authors),
            comments=comments,
        ))

    def _passing_verdict(self, flow, item, run):
        passed = []
        for child in self._store.children(item):
            if getattr(child, "type", None) != "step" or child.state != State.DONE:
                continue
            if child.pass_id != run.pass_id:
                continue
            definition = flow.step_def(child.stage)
            if not definition.review or definition.phase != run.phase:
                continue
            if child.outcome in definition.review:
                passed.append(child)
        return latest_passing_verdict(passed)
