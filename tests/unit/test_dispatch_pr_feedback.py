import unittest
from tests.support.null_collaborators import NoopWorktrees

from lightcycle.application.flow import CompleteStepUseCase
from lightcycle.application.flow.complete_step import CompleteInput
from lightcycle.application.pool.check_content_pin import CheckContentPinUseCase
from lightcycle.application.pool.dispatch_pr_feedback import (
    CONFLICT_BASE_TIP,
    DispatchPrFeedbackUseCase,
)
from lightcycle.application.pool.resolve_merged_prs import ResolveMergedPrsUseCase
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.domain.feedback import LC_MARKER
from lightcycle.domain.work import State
from lightcycle.domain.work.outputs import BOOKKEEPING_TYPES
from lightcycle.ports.github import Comment, Review
from tests.support.fake_fs import flow_from_metas
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore

_BOT_LOGIN = "copilot-pull-request-reviewer[bot]"
_TRUST = dict(trusted_authors=lambda: frozenset({"reviewer", _BOT_LOGIN}),
              review_bots=lambda: frozenset({"reviewer", _BOT_LOGIN}), ignored_authors=lambda: frozenset(), held_shortcode=lambda: "CMT", held_triage_timeout=lambda: 0, wall_clock=lambda: 0.0,
              poll_epoch=lambda: 0, unread_note_polls=lambda: 3)


def plant_pr(store, item, url, phase=None, branch=None, n=1, state="open"):
    while store.current_pass(item) is None or store.current_pass(item).n < n:
        current = store.current_pass(item)
        if current is not None:
            store.close_pass(current.id)
        store.open_pass(item)
    rid = store.open_run(item, store.current_pass(item).id, phase)
    store.set_branch(rid, branch)
    store.set_pr(rid, url)
    if state != "open":
        store.close_run(rid, state)
    return rid


class _FlowAdapter:
    def __init__(self, flow):
        self._flow = flow

    def workflow_for(self, step):
        return "wf"

    def unpinned_workflow(self, node):
        return None

    def resolve_selection(self, selector):
        return selector

    def load_flow(self, name=None, project=None):
        return self._flow

    def flow_for(self, node):
        return self._flow

    def flow_next(self, step, outcome, name=None, project=None):
        return self._flow.next(step, outcome)

    def outcomes_for(self, step, name=None, project=None):
        return sorted(self._flow.step_def(step).routes.keys())

    def meta_for_step(self, step, name=None, project=None):
        return {}

    def owner_of(self, step, name=None, project=None):
        return self._flow.step_def(step).owner

    def escalated_transition(self, transition, outcome, history, name=None, project=None):
        return self._flow.escalated_transition(transition, outcome, history, lambda key: None)

    def phase_for(self, node):
        return self._flow.step_def(getattr(node, "stage", None)).phase

    def phase_for_stage(self, stage, name=None):
        return "code"

    def ends_pass(self, stage, outcome, name=None):
        return False


_FLOW = flow_from_metas(
    {
        "reviewer": {
            "step": "ready-merge",
            "routes": {"merged": "cleanup", "changes": "build"},
            "on_pr_merge": "merged",
            "on_pr_close": "abandoned",
        }
    },
    disposition={"merged": "completed", "abandoned": "abandoned"},
)

_FEEDBACK_FLOW = flow_from_metas(
    {
        "handle-feedback": {
            "model": "sonnet",
            "step": "handle-feedback",
        },
        "reviewer": {
            "step": "ready-merge",
            "routes": {"changes": "build"},
            "on_pr_feedback": "handle-feedback",
            "on_mention_token": "@lc",
        },
    }
)

_NO_MENTION_TOKEN_FLOW = flow_from_metas(
    {
        "handle-feedback": {
            "model": "sonnet",
            "step": "handle-feedback",
        },
        "reviewer": {
            "step": "ready-merge",
            "routes": {"changes": "build"},
            "on_pr_feedback": "handle-feedback",
        },
    }
)

_CONFLICT_FLOW = flow_from_metas({
    "watcher": {
        "model": "sonnet",
        "step": "watch-step",
        "routes": {"conflicted": "fix-step", "gave-up": "escalate-step"},
        "on_pr_conflict": "conflicted",
        "on_pr_conflict_cap": 2,
        "on_pr_conflict_escalate": "gave-up",
    },
    "fixer": {
        "model": "sonnet",
        "step": "fix-step",
        "routes": {"resolved": "watch-step", "escalate": "escalate-step"},
    },
})

_READY_MERGE_QUAD_FLOW = flow_from_metas({
    "handle-feedback": {
        "model": "sonnet",
        "step": "handle-feedback",
    },
    "reviewer": {
        "model": "sonnet",
        "step": "watch-pr",
        "routes": {
            "merged": "done-step",
            "abandoned": "done-step",
            "changes": "build-step",
            "conflicted": "resolve-step",
        },
        "on_pr_merge": "merged",
        "on_pr_close": "abandoned",
        "on_pr_feedback": "handle-feedback",
        "on_pr_conflict": "conflicted",
        "on_mention_token": "@lc",
    },
    "resolver": {
        "model": "sonnet",
        "step": "resolve-step",
        "routes": {"resolved": "watch-pr", "escalate": "human-step"},
    },
})


class FakeWorktrees:
    def teardown_refusals(self, item, merged_prs=frozenset()):
        return []

    def pass_release_refusals(self, item, runs, merged_prs=frozenset()):
        return []

    def phase_release_refusals(self, run):
        return []

    def release_run(self, run, delete_remote=True):
        self.released = getattr(self, "released", [])
        self.released.append(run.id)

    def __init__(self):
        self.removed = []

    def remove(self, item):
        self.removed.append(item)


class TestMonitorPrsFeedback(unittest.TestCase):
    def _setup(self, pr_url, github, flow=None):
        f = flow or _FEEDBACK_FLOW
        store = FakeStore()
        item = store.create_item("in-review feature", "a description")
        plant_pr(store, item, pr_url)
        step = store.create_step(stage="ready-merge", role="human", item=item
        )
        worktrees = FakeWorktrees()
        uc = DispatchPrFeedbackUseCase(store, github, _FlowAdapter(f), None, **_TRUST)
        return store, item, step, worktrees, uc

    def _spawned_feedback_steps(self, store, watched_step):
        return [
            t for t in store.all_nodes()
            if t.id != watched_step and t.type == "step" and t.stage == "handle-feedback"
        ]

    def _mention_comment(self, ts, body="@lc fix the tests", author="reviewer", cid=None):
        return (
            ts,
            Comment(author=author, body=body, is_top_level=True,
                    id=cid or str(ts), created_at=ts),
        )

    def _inline_comment(self, ts, body="nit: rename this", author="reviewer",
                         cid=None, in_reply_to=None, review_id=None):
        return (
            ts,
            Comment(
                author=author,
                body=body,
                is_top_level=False,
                path="src/foo.py",
                line=42,
                id=cid or str(ts),
                in_reply_to_id=in_reply_to,
                created_at=ts,
                review_id=review_id,
            ),
        )

    def _bot_review(self, ts, author=_BOT_LOGIN, body="@lc looks like a bug on line 12", state="COMMENTED"):
        return (ts, Review(author=author, body=body, created_at=ts, state=state, id="r%s" % ts))

    def test_mention_comment_after_push_spawns_handle_feedback(self):
        url = "https://github.com/x/y/pull/30"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        spawned = self._spawned_feedback_steps(store, step)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].role, "agent")
        self.assertEqual(spawned[0].item, item)
        self.assertEqual(spawned[0].state, State.QUEUED)
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(store.get_step(spawned[0].id).watched_step, step)
        run = store.current_run(item, None)
        self.assertEqual(run.comments_dispatched_through, "1500.0")

    def test_the_feedback_step_takes_the_gates_pass(self):
        class _ProducesRequests(_FlowAdapter):
            def meta_for_step(self, step, name=None, project=None):
                return {"produces": {"feedback-request": "optional"}}

        url = "https://github.com/x/y/pull/30-passed"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)
        plant_pr(store, item, url, n=2)
        gate_pass = store.current_pass(item).id
        store.set_step_pass(step, gate_pass)

        uc.execute()

        (spawned,) = self._spawned_feedback_steps(store, step)
        self.assertEqual(spawned.pass_id, gate_pass)
        store.add_artifact(spawned.id, "feedback-request", "fix the tests", label="mention:1500.0")
        outputs = ItemOutputs(store, _ProducesRequests(_FEEDBACK_FLOW)).for_item(item)
        (request,) = [e for e in outputs.entry_dicts() if e["name"] == "feedback-request"]
        self.assertEqual(request["pass"], gate_pass)

    def test_a_feedback_step_on_a_gate_with_no_pass_has_none(self):
        url = "https://github.com/x/y/pull/30-passless"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()

        (spawned,) = self._spawned_feedback_steps(store, step)
        self.assertIsNone(spawned.pass_id)

    def test_the_feedback_step_records_its_pr(self):
        url = "https://github.com/x/y/pull/30-recorded"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()

        (spawned,) = self._spawned_feedback_steps(store, step)
        recorded = [a.value for a in store.item_artifacts(spawned.id) if a.type == "feedback-pr"]
        self.assertEqual(recorded, [url])
        self.assertIn("feedback-pr", BOOKKEEPING_TYPES)

    def test_waiting_comments_is_bookkeeping(self):
        self.assertIn("waiting-comments", BOOKKEEPING_TYPES)

    def test_inline_comment_without_mention_token_still_spawns(self):
        url = "https://github.com/x/y/pull/30-inline"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_comments=[self._inline_comment(1500.0, body="please rename this")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_threaded_comment_with_lc_reply_still_spawns_until_dispatched(self):
        url = "https://github.com/x/y/pull/30-threaded"
        root = self._inline_comment(1200.0, cid="c1")
        reply = self._inline_comment(
            1300.0, body="answered %s" % LC_MARKER, cid="c2", in_reply_to="c1"
        )
        gh = FakeGitHub(push_time=1000.0, timed_comments=[root, reply])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_threaded_comment_with_later_unmarked_reply_records_reply_timestamp(self):
        url = "https://github.com/x/y/pull/30-threaded-live-reply"
        root = self._inline_comment(1200.0, body="please fix X", cid="c1")
        reply = self._inline_comment(
            1300.0, body="actually scratch that", cid="c2", in_reply_to="c1"
        )
        gh = FakeGitHub(push_time=1000.0, timed_comments=[root, reply])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        run = store.current_run(item, None)
        self.assertEqual(run.comments_dispatched_through, str(1300.0))

    def test_a_bots_own_thread_reply_admits_both_comments(self):
        url = "https://github.com/x/y/pull/30-own-thread"
        root = self._inline_comment(1200.0, body="please fix X", cid="c1")
        reply = self._inline_comment(1300.0, body="also Y", cid="c2", in_reply_to="c1")
        gh = FakeGitHub(push_time=1000.0, timed_comments=[root, reply])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()

        self.assertEqual(
            self._admitted_keys(store, step), [["inline:c1", "inline:c2"]])

    def test_an_already_admitted_root_is_not_admitted_again(self):
        url = "https://github.com/x/y/pull/30-own-thread-again"
        root = self._inline_comment(1200.0, body="please fix X", cid="c1")
        gh = FakeGitHub(push_time=1000.0, timed_comments=[root])
        store, item, step, worktrees, uc = self._setup(url, gh)
        uc.execute()
        feedback = self._spawned_feedback_steps(store, step)[0]
        store.complete_node(feedback.id, "done")
        store.complete_node(step, "changes")
        reply = self._inline_comment(1300.0, body="also Y", cid="c2", in_reply_to="c1")
        gh._timed_comments = [root, reply]
        self._open_next_gate(store, item, gh, 2000.0)

        uc.execute()

        self.assertEqual(
            [a.value for t in store.all_nodes() if t.type == "step" and t.stage == "handle-feedback"
             for a in store.item_artifacts(t.id) if a.type == "admitted-comments"],
            ["inline:c2"])

    def test_trusted_bot_review_spawns(self):
        url = "https://github.com/x/y/pull/30-bot"
        gh = FakeGitHub(push_time=1000.0, timed_reviews=[self._bot_review(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_untrusted_bot_review_does_not_trigger(self):
        url = "https://github.com/x/y/pull/30-other-bot"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, author="some-other[bot]")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_plain_comment_without_mention_token_does_not_trigger(self):
        url = "https://github.com/x/y/pull/34"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_comments=[self._mention_comment(1500.0, body="just a plain comment")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(worktrees.removed, [])

    def test_mention_comment_before_push_is_dispatched_when_never_read(self):
        url = "https://github.com/x/y/pull/35"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def _open_next_gate(self, store, item, gh, push_time):
        gh._push_time = push_time
        return store.create_step(stage="ready-merge", role="human", item=item)

    def _admitted_keys(self, store, step):
        return [
            a.value.split("\n")
            for t in self._spawned_feedback_steps(store, step)
            for a in store.item_artifacts(t.id)
            if a.type == "admitted-comments"
        ]

    def _feedback_request(self, store, item, key, done):
        coder = store.create_step(stage="ready-merge", role="agent", item=item)
        store.add_artifact(coder, "feedback-request", "please fix", label=key)
        if done:
            store.complete_node(coder, "changes")
        return coder

    def test_a_comment_posted_before_a_push_is_dispatched_at_the_next_gate(self):
        url = "https://github.com/x/y/pull/35-push"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[])
        store, item, step, worktrees, uc = self._setup(url, gh)
        self.assertEqual(uc.execute().reworked, [])

        gh._timed_comments = [self._mention_comment(1500.0)]
        store.complete_node(step, "conflicted")
        self._open_next_gate(store, item, gh, 2000.0)
        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_a_comment_admitted_at_an_earlier_gate_is_not_dispatched_again(self):
        url = "https://github.com/x/y/pull/35-again"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)
        uc.execute()
        feedback = self._spawned_feedback_steps(store, step)[0]
        store.complete_node(feedback.id, "done")
        store.complete_node(step, "changes")
        self._open_next_gate(store, item, gh, 2000.0)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(
            [n.id for n in (store.all_steps_including_done() + store.all_items_including_done())
             if n.type == "step" and n.stage == "handle-feedback"],
            [feedback.id])

    def test_a_comment_watch_ci_sent_to_a_coder_is_not_dispatched_again(self):
        url = "https://github.com/x/y/pull/35-recorded"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[
            self._mention_comment(500.0), self._mention_comment(600.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)
        self._feedback_request(store, item, "mention:500.0", done=True)

        uc.execute()

        self.assertEqual(self._admitted_keys(store, step), [["mention:600.0"]])

    def test_a_comment_decision_on_a_done_step_is_not_dispatched_again(self):
        url = "https://github.com/x/y/pull/35-decided"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[
            self._mention_comment(500.0), self._mention_comment(600.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)
        coder = store.create_step(stage="ready-merge", role="agent", item=item)
        store.add_artifact(coder, "comment-decision", "declined: out of scope", label="mention:500.0")
        store.complete_node(coder, "done")

        uc.execute()

        self.assertEqual(self._admitted_keys(store, step), [["mention:600.0"]])

    def test_a_feedback_request_on_an_unfinished_step_does_not_count_as_read(self):
        url = "https://github.com/x/y/pull/35-unfinished"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)
        self._feedback_request(store, item, "mention:500.0", done=False)

        uc.execute()

        self.assertEqual(self._admitted_keys(store, step), [["mention:500.0"]])

    def test_bot_comment_with_mention_token_does_not_trigger(self):
        url = "https://github.com/x/y/pull/36"
        bot_comment = self._mention_comment(1500.0, body="@lc", author="some-ci[bot]")
        gh = FakeGitHub(push_time=1000.0, timed_comments=[bot_comment])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_lc_marked_comment_does_not_trigger(self):
        url = "https://github.com/x/y/pull/37"
        marked = self._mention_comment(
            1200.0, body="@lc already handled this %s" % LC_MARKER, author="lc"
        )
        gh = FakeGitHub(push_time=1000.0, timed_comments=[marked])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_lc_marked_review_still_triggers(self):
        url = "https://github.com/x/y/pull/37-review"
        marked = (
            1200.0,
            Review(
                author=_BOT_LOGIN,
                body="@lc already replied %s" % LC_MARKER,
                created_at=1200.0,
                state="COMMENTED",
                id="r1200.0",
            ),
        )
        gh = FakeGitHub(push_time=1000.0, timed_reviews=[marked])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_marked_reply_after_review_does_not_clear_it(self):
        url = "https://github.com/x/y/pull/37-review-replied"
        review = self._bot_review(1200.0)
        reply = self._mention_comment(
            1300.0, body="handled, ignoring %s" % LC_MARKER, author="lc"
        )
        gh = FakeGitHub(push_time=1000.0, timed_reviews=[review], timed_comments=[reply])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_approved_review_with_body_does_not_trigger(self):
        url = "https://github.com/x/y/pull/37-approved"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="thanks, nice work", state="APPROVED")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_commented_review_with_empty_body_does_not_trigger(self):
        url = "https://github.com/x/y/pull/37-commented-empty"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="", state="COMMENTED")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_changes_requested_review_with_empty_body_still_triggers(self):
        url = "https://github.com/x/y/pull/37-changes-requested-empty"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="", state="CHANGES_REQUESTED")],
            timed_comments=[self._inline_comment(1500.0, review_id="r1500.0")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_zero_finding_commented_summary_alone_does_not_spawn(self):
        url = "https://github.com/x/y/pull/37-summary-only"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="Approval recommended, 0 open findings")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(self._spawned_feedback_steps(store, step), [])

    def test_summary_with_a_linked_inline_comment_spawns_one_step(self):
        url = "https://github.com/x/y/pull/37-summary-linked"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="Two findings inline")],
            timed_comments=[self._inline_comment(1500.0, review_id="r1500.0")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        self.assertEqual(len(self._spawned_feedback_steps(store, step)), 1)

    def test_summary_with_the_mention_token_spawns_one_step(self):
        url = "https://github.com/x/y/pull/37-summary-token"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[self._bot_review(1500.0, body="@lc please rework this")],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        self.assertEqual(len(self._spawned_feedback_steps(store, step)), 1)

    def test_untrusted_summary_only_review_is_gated(self):
        url = "https://github.com/x/y/pull/37-untrusted-summary"
        gh = FakeGitHub(
            push_time=1000.0,
            timed_reviews=[
                self._bot_review(1500.0, author="some-other[bot]", body="Looks fine overall")
            ],
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        held = [n for n in store.all_nodes()
                if n.type == "step" and n.stage == "review-held-comment"]
        self.assertEqual(len(held), 1)

    def test_commented_review_with_body_triggers(self):
        url = "https://github.com/x/y/pull/37-commented-with-body"
        gh = FakeGitHub(push_time=1000.0, timed_reviews=[self._bot_review(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])

    def test_no_mention_token_configured_never_fires_on_top_level(self):
        url = "https://github.com/x/y/pull/37-no-config"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh, flow=_NO_MENTION_TOKEN_FLOW)

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_no_double_spawn_when_one_already_open(self):
        url = "https://github.com/x/y/pull/40"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()
        uc.execute()

        self.assertEqual(len(self._spawned_feedback_steps(store, step)), 1)

    def test_watermark_advance_stops_the_same_mention_from_refiring(self):
        url = "https://github.com/x/y/pull/41"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()
        spawned = self._spawned_feedback_steps(store, step)
        store.complete_node(spawned[0].id, "done")

        result = uc.execute()

        self.assertEqual(result.reworked, [])

    def test_closed_without_watermark_advance_does_not_duplicate_spawn(self):
        url = "https://github.com/x/y/pull/41-closed-early"
        gh = FakeGitHub(push_time=1000.0, timed_comments=[self._mention_comment(1500.0)])
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()
        spawned = self._spawned_feedback_steps(store, step)
        store.complete_node(spawned[0].id, "done")

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(len(self._spawned_feedback_steps(store, step)), 0)

    def test_multi_round_new_comments_are_outstanding_independent_of_timestamp(self):
        url = "https://github.com/x/y/pull/42"
        round1 = self._inline_comment(1200.0, cid="c1")
        gh = FakeGitHub(push_time=1000.0, timed_comments=[round1])
        store, item, step, worktrees, uc = self._setup(url, gh)

        result1 = uc.execute()
        self.assertEqual(result1.reworked, [item])
        spawned1 = self._spawned_feedback_steps(store, step)
        self.assertEqual(len(spawned1), 1)

        reply1 = self._inline_comment(
            1250.0, body="queued %s" % LC_MARKER, cid="c1-reply", in_reply_to="c1"
        )
        store.complete_node(spawned1[0].id, "done")
        gh._timed_comments = [round1, reply1]

        result2 = uc.execute()
        self.assertEqual(result2.reworked, [])

        round2 = self._inline_comment(1400.0, cid="c2", body="another nit")
        gh._timed_comments = [round1, reply1, round2]

        result3 = uc.execute()
        self.assertEqual(result3.reworked, [item])
        spawned3 = self._spawned_feedback_steps(store, step)
        self.assertEqual(len(spawned3), 1)

    def test_last_push_time_failure_declines_to_conclude_feedback(self):
        url = "https://github.com/x/y/pull/50"
        gh = FakeGitHub(
            push_time=1000.0, timed_comments=[self._mention_comment(1500.0)],
            failing_calls={"last_push_time"},
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(self._spawned_feedback_steps(store, step), [])
        notes = store.get_node(step).notes
        self.assertIn("gh read failed", notes)
        self.assertIn("boom", notes)

    def test_last_push_time_failure_does_not_grow_the_note_across_polls(self):
        url = "https://github.com/x/y/pull/50-repeat"
        gh = FakeGitHub(
            push_time=1000.0, timed_comments=[self._mention_comment(1500.0)],
            failing_calls={"last_push_time"},
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        uc.execute()
        first = store.get_node(step).notes
        uc.execute()
        second = store.get_node(step).notes

        self.assertEqual(len(first.splitlines()), 1)
        self.assertEqual(len(second.splitlines()), 1)
        self.assertIn("gh read failed", second)
        self.assertIn("boom", second)
        self.assertIn("x2", second)

        uc.execute()
        third = store.get_node(step).notes
        self.assertEqual(len(third.splitlines()), 1)
        self.assertIn("x3", third)

    def test_comments_since_failure_declines_to_conclude_feedback(self):
        url = "https://github.com/x/y/pull/51"
        gh = FakeGitHub(
            push_time=1000.0, timed_comments=[self._mention_comment(1500.0)],
            failing_calls={"comments_since"},
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(self._spawned_feedback_steps(store, step), [])
        notes = store.get_node(step).notes
        self.assertIn("gh read failed", notes)
        self.assertIn("boom", notes)

    def test_pull_comments_failure_declines_to_conclude_feedback(self):
        url = "https://github.com/x/y/pull/52"
        gh = FakeGitHub(
            push_time=1000.0, timed_comments=[self._inline_comment(1500.0)],
            failing_calls={"pull_comments"},
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(self._spawned_feedback_steps(store, step), [])
        notes = store.get_node(step).notes
        self.assertIn("gh read failed", notes)
        self.assertIn("boom", notes)

    def test_reviews_failure_declines_to_conclude_feedback(self):
        url = "https://github.com/x/y/pull/53"
        gh = FakeGitHub(
            push_time=1000.0, timed_reviews=[self._bot_review(1500.0)],
            failing_calls={"reviews"},
        )
        store, item, step, worktrees, uc = self._setup(url, gh)

        result = uc.execute()

        self.assertEqual(result.reworked, [])
        self.assertEqual(self._spawned_feedback_steps(store, step), [])
        notes = store.get_node(step).notes
        self.assertIn("gh read failed", notes)
        self.assertIn("boom", notes)

    def test_merged_pr_takes_merge_path_not_feedback(self):
        url = "https://github.com/x/y/pull/39"
        gh = FakeGitHub(
            merged_prs={url}, push_time=1000.0, timed_comments=[self._mention_comment(1500.0)]
        )
        store = FakeStore()
        item = store.create_item("in-review feature", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="ready-merge", role="human", item=item
        )
        check_content_pin = CheckContentPinUseCase(store, gh, _FlowAdapter(_FLOW), trusted_authors=lambda: frozenset({"review-code"}))
        resolve = ResolveMergedPrsUseCase(
            store, gh, FakeWorktrees(), _FlowAdapter(_FLOW), None, check_content_pin
        )
        dispatch = DispatchPrFeedbackUseCase(store, gh, _FlowAdapter(_FLOW), None, **_TRUST)

        resolved = resolve.execute()
        dispatched = dispatch.execute()

        self.assertEqual(resolved.merged, [item])
        self.assertEqual(dispatched.reworked, [])
        self.assertEqual(store.get_node(item).state, "done")




class TestMonitorPrsConflict(unittest.TestCase):

    def _setup(self, pr_url, github, flow=None, prior_conflicts=0, prior_tip="tip-0"):
        f = flow or _CONFLICT_FLOW
        store = FakeStore()
        item = store.create_item("conflicting feature", "a description")
        plant_pr(store, item, pr_url)
        for _ in range(prior_conflicts):
            old = store.create_step(stage="watch-step",
                                    role="agent", item=item)
            if prior_tip is not None:
                store.add_artifact(old, CONFLICT_BASE_TIP, prior_tip, internal=True)
            store.complete_node(old, "conflicted")
        step = store.create_step(stage="watch-step",
                                 role="agent", item=item)
        worktrees = FakeWorktrees()
        complete = CompleteStepUseCase(store, _FlowAdapter(f), worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, github, _FlowAdapter(f), complete, **_TRUST)
        return store, item, step, worktrees, uc

    def test_conflicting_pr_advances_task_via_conflict_outcome(self):
        url = "https://github.com/x/y/pull/50"
        store, item, step, _, uc = self._setup(url, FakeGitHub(conflicted_prs={url}))

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).state, "done")
        self.assertEqual(store.get_node(step).outcome, "conflicted")
        self.assertIsNone(store.runs_of(item)[0].comments_dispatched_through)

    def test_conflicting_pr_creates_fix_task(self):
        url = "https://github.com/x/y/pull/51"
        store, item, step, _, uc = self._setup(url, FakeGitHub(conflicted_prs={url}))

        uc.execute()

        steps = [t for t in store.all_nodes() if t.id != step and t.type == "step"
                 and t.state != "done"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].stage, "fix-step")

    def test_a_conflict_cap_note_gives_the_branch_rebase_instruction(self):
        url = "https://github.com/x/y/pull/51"
        _, _, _, _, uc = self._setup(url, FakeGitHub(conflicted_prs={url}))

        note = uc._conflict_cap_note("pr_conflict_cap", 2, 1, "watch-step", "S-1")

        self.assertIn("rebase the branch onto main", note)
        self.assertIn("lc done S-1 resolved", note)

    def test_unknown_mergeable_state_does_not_trigger_conflict(self):
        url = "https://github.com/x/y/pull/52"
        store, item, step, _, uc = self._setup(url, FakeGitHub())

        result = uc.execute()

        self.assertEqual(result.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_is_conflicted_failure_does_not_route_to_rework(self):
        url = "https://github.com/x/y/pull/54"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}, failing_calls={"pr_sync_state"})
        )

        result = uc.execute()

        self.assertEqual(result.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_merged_pr_does_not_take_conflict_path(self):
        url = "https://github.com/x/y/pull/53"
        flow = flow_from_metas({
            "watcher": {
                "model": "sonnet",
                "step": "watch-step",
                "routes": {"merged": "done-step", "conflicted": "fix-step"},
                "on_pr_merge": "merged",
                "on_pr_conflict": "conflicted",
            },
        }, disposition={"merged": "completed"})
        store = FakeStore()
        item = store.create_item("conflicting feature", "a description")
        plant_pr(store, item, url)
        store.create_step(stage="watch-step",
                           role="agent", item=item)
        gh = FakeGitHub(merged_prs={url}, conflicted_prs={url})
        complete = CompleteStepUseCase(store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)
        check_content_pin = CheckContentPinUseCase(store, gh, _FlowAdapter(flow), trusted_authors=lambda: frozenset({"review-code"}))
        resolve = ResolveMergedPrsUseCase(
            store, gh, FakeWorktrees(), _FlowAdapter(flow), complete, check_content_pin
        )
        dispatch = DispatchPrFeedbackUseCase(store, gh, _FlowAdapter(flow), complete, **_TRUST)

        resolved = resolve.execute()
        dispatched = dispatch.execute()

        self.assertEqual(resolved.merged, [item])
        self.assertEqual(dispatched.conflicted, [])

    def test_a_merged_pr_reading_conflicted_reports_no_conflict(self):
        url = "https://github.com/x/y/pull/55"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(merged_prs={url}, conflicted_prs={url})
        )

        result = uc.execute()

        self.assertEqual(result.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, "done")

    def test_a_failed_merged_read_does_not_hide_a_conflict(self):
        url = "https://github.com/x/y/pull/56"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}, failing_calls={"is_merged"})
        )

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_arbitrary_step_names_work_for_conflict(self):
        url = "https://github.com/x/y/pull/54"
        arbitrary_flow = flow_from_metas({
            "sentinel": {
                "model": "claude",
                "step": "await-green",
                "routes": {"stuck": "untangle-step"},
                "on_pr_conflict": "stuck",
            }
        })
        store = FakeStore()
        item = store.create_item("arbitrary", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="await-green",
                                 role="agent", item=item)
        complete = CompleteStepUseCase(store, _FlowAdapter(arbitrary_flow), worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, FakeGitHub(conflicted_prs={url}), _FlowAdapter(arbitrary_flow), complete, **_TRUST)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "stuck")

    def test_escalates_after_cap_reached(self):
        url = "https://github.com/x/y/pull/55"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=2)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "gave-up")

    def test_prior_conflicts_with_no_recorded_tip_are_clean_rounds(self):
        url = "https://github.com/x/y/pull/61"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=2, prior_tip=None)

        uc.execute()

        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_under_cap_uses_conflict_outcome(self):
        url = "https://github.com/x/y/pull/56"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=1)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_escalated_task_surfaces_for_human(self):
        url = "https://github.com/x/y/pull/57"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=2)

        uc.execute()

        steps = [t for t in store.all_nodes() if t.id != step and t.type == "step"
                 and t.state != "done"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].role, "human")
        self.assertEqual(steps[0].stage, "escalate-step")

    def test_escalated_task_carries_cap_note_with_count_stage_and_resolve_command(self):
        url = "https://github.com/x/y/pull/58"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=2)

        uc.execute()

        opened = [t for t in store.all_nodes() if t.id != step and t.type == "step"
                  and t.state != "done"][0]
        notes = store.get_node(opened.id).notes
        self.assertIn("pr_conflict_cap reached: 2 failed resolutions in 3 conflicts at", notes)
        self.assertIn(store.get_node(step).stage, notes)
        self.assertIn("`lc done %s resolved`" % opened.id, notes)

    def test_under_cap_conflict_step_carries_no_cap_note(self):
        url = "https://github.com/x/y/pull/60"
        store, item, step, _, uc = self._setup(
            url, FakeGitHub(conflicted_prs={url}), prior_conflicts=1)

        uc.execute()

        for t in store.all_nodes():
            if t.id != step and t.type == "step":
                self.assertNotIn("pr_conflict_cap", store.get_node(t.id).notes or "")

    def test_conflict_fires_when_step_also_declares_feedback(self):
        url = "https://github.com/x/y/pull/59"
        store = FakeStore()
        item = store.create_item("quad feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="watch-pr", role="agent",
                                 item=item)
        complete = CompleteStepUseCase(store, _FlowAdapter(_READY_MERGE_QUAD_FLOW), worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, FakeGitHub(conflicted_prs={url}), _FlowAdapter(_READY_MERGE_QUAD_FLOW), complete, **_TRUST)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(result.reworked, [])
        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_feedback_wins_over_conflict_when_both_conditions_true(self):
        url = "https://github.com/x/y/pull/60"
        store = FakeStore()
        item = store.create_item("both quad feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="watch-pr", role="agent",
                                 item=item)
        feedback_comment = (
            1500.0,
            Comment(author="reviewer", body="@lc fix it", is_top_level=True,
                    id="c1", created_at=1500.0),
        )
        gh = FakeGitHub(conflicted_prs={url}, push_time=1000.0, timed_comments=[feedback_comment])
        complete = CompleteStepUseCase(store, _FlowAdapter(_READY_MERGE_QUAD_FLOW), worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, gh, _FlowAdapter(_READY_MERGE_QUAD_FLOW), complete, **_TRUST)

        result = uc.execute()

        self.assertEqual(result.reworked, [item])
        self.assertEqual(result.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        spawned = [
            t for t in store.all_nodes()
            if t.id != step and t.type == "step" and t.stage == "handle-feedback"
        ]
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].item, item)

    def _quad(self, comments=()):
        url = "https://github.com/x/y/pull/61"
        store = FakeStore()
        item = store.create_item("quad feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="watch-pr", role="agent", item=item)
        gh = FakeGitHub(conflicted_prs={url}, push_time=1000.0, timed_comments=list(comments))
        flow = _FlowAdapter(_READY_MERGE_QUAD_FLOW)
        complete = CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, gh, flow, complete, **_TRUST)
        return store, item, step, uc

    def _mention(self):
        return (1500.0, Comment(
            author="reviewer", body="@lc fix it", is_top_level=True, id="c1", created_at=1500.0))

    def _feedback_steps(self, store):
        return [
            t for t in store.all_nodes()
            if t.type == "step" and t.stage == "handle-feedback" and t.state != State.DONE
        ]

    def test_conflict_waits_while_the_gates_feedback_step_is_open(self):
        store, item, step, uc = self._quad([self._mention()])
        uc.execute()

        result = uc.execute()

        self.assertEqual(result.conflicted, [])
        self.assertNotEqual(store.get_node(step).state, "done")
        self.assertEqual(len(self._feedback_steps(store)), 1)

    def test_conflict_fires_once_the_feedback_step_closes(self):
        store, item, step, uc = self._quad([self._mention()])
        uc.execute()
        uc.execute()
        (feedback,) = self._feedback_steps(store)
        store.complete_node(feedback.id, "done")

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_a_feedback_step_watching_another_gate_does_not_defer(self):
        store, item, step, uc = self._quad()
        old_gate = store.create_step(stage="watch-pr", role="agent", item=item)
        store.complete_node(old_gate, "changes")
        other = store.create_step(stage="handle-feedback", role="agent", item=item)
        store.set_watched_step(other, old_gate)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")

    def test_no_cap_declared_never_escalates(self):
        url = "https://github.com/x/y/pull/58"
        no_cap_flow = flow_from_metas({
            "watcher": {
                "model": "sonnet",
                "step": "watch-step",
                "routes": {"conflicted": "fix-step"},
                "on_pr_conflict": "conflicted",
            },
            "fixer": {
                "model": "sonnet",
                "step": "fix-step",
                "routes": {"resolved": "watch-step"},
            },
        })
        store = FakeStore()
        item = store.create_item("no-cap feature", "a description")
        plant_pr(store, item, url)
        for _ in range(5):
            old = store.create_step(stage="watch-step",
                                    role="agent", item=item)
            store.complete_node(old, "conflicted")
        step = store.create_step(stage="watch-step",
                                 role="agent", item=item)
        complete = CompleteStepUseCase(store, _FlowAdapter(no_cap_flow), worktrees=NoopWorktrees(), config=None)
        uc = DispatchPrFeedbackUseCase(store, FakeGitHub(conflicted_prs={url}), _FlowAdapter(no_cap_flow), complete, **_TRUST)

        result = uc.execute()

        self.assertEqual(result.conflicted, [item])
        self.assertEqual(store.get_node(step).outcome, "conflicted")






class TestConflictCapCountsFailuresNotConflicts(unittest.TestCase):
    URL = "https://github.com/x/y/pull/70"

    def _flow(self, failure_cap=3, total_cap=None):
        gate = {
            "model": "sonnet",
            "step": "watch-step",
            "routes": {"conflicted": "fix-step", "gave-up": "escalate-step"},
            "on_pr_conflict": "conflicted",
            "on_pr_conflict_cap": failure_cap,
            "on_pr_conflict_escalate": "gave-up",
        }
        if total_cap is not None:
            gate["on_pr_conflict_total_cap"] = total_cap
        return flow_from_metas({
            "watcher": gate,
            "fixer": {
                "model": "sonnet",
                "step": "fix-step",
                "routes": {"resolved": "watch-step", "escalate": "escalate-step"},
            },
        })

    def _start(self, flow):
        self.gh = FakeGitHub(conflicted_prs={self.URL})
        self.store = FakeStore()
        self.item = self.store.create_item("conflicting feature", "a description")
        plant_pr(self.store, self.item, self.URL)
        self.store.create_step(stage="watch-step", role="agent", item=self.item)
        self.complete = CompleteStepUseCase(self.store, _FlowAdapter(flow), worktrees=NoopWorktrees(), config=None)
        self.uc = DispatchPrFeedbackUseCase(
            self.store, self.gh, _FlowAdapter(flow), self.complete, **_TRUST)

    def _open(self, stage):
        return next(
            t for t in self.store.all_nodes()
            if t.type == "step" and t.stage == stage and t.state != State.DONE
        )

    def _round(self, move_base, resolve_outcome="resolved"):
        self.uc.execute()
        if move_base:
            self.gh.advance_base("acme/widget", "main")
        self.complete.execute(
            CompleteInput(step=self._open("fix-step").id, outcome=resolve_outcome))

    def _gate_outcomes(self):
        return [t.outcome for t in self._done_gates()]

    def _done_gates(self):
        return [t for t in self.store.steps_at_step("watch-step") if t.state == State.DONE]

    def _escalation_note(self):
        return self.store.get_node(self._open("escalate-step").id).notes

    def test_nine_clean_conflicts_do_not_escalate_and_the_tenth_does_on_the_total_cap(self):
        self._start(self._flow())
        for _ in range(9):
            self._round(move_base=True)
        self.assertEqual(self._gate_outcomes(), ["conflicted"] * 9)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.assertTrue(
            self._escalation_note().startswith(
                "pr_conflict_total_cap reached: 10 conflicts (0 failed resolutions) at watch-step"),
            self._escalation_note())

    def test_third_failed_resolution_escalates_on_the_fourth_conflict(self):
        self._start(self._flow())
        for _ in range(3):
            self._round(move_base=False)
        self.assertEqual(self._gate_outcomes(), ["conflicted"] * 3)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.assertTrue(
            self._escalation_note().startswith(
                "pr_conflict_cap reached: 3 failed resolutions in 4 conflicts at watch-step"),
            self._escalation_note())

    def test_two_failed_resolutions_do_not_escalate(self):
        self._start(self._flow())
        self._round(move_base=False)
        self._round(move_base=False)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes(), ["conflicted"] * 3)

    def test_a_conflict_on_the_same_base_after_a_resolution_counts_as_one_failure(self):
        self._start(self._flow(failure_cap=1))
        self._round(move_base=False)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes(), ["conflicted", "gave-up"])
        self.assertIn("1 failed resolutions in 2 conflicts", self._escalation_note())

    def test_a_conflict_on_a_moved_base_after_a_resolution_is_not_a_failure(self):
        self._start(self._flow(failure_cap=1))
        self._round(move_base=True)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes(), ["conflicted", "conflicted"])

    def test_each_conflict_records_the_base_tip_it_saw(self):
        self._start(self._flow())
        self._round(move_base=True)
        self._round(move_base=True)

        tips = [
            [a.value for a in self.store.item_artifacts(t.id) if a.type == CONFLICT_BASE_TIP]
            for t in self._done_gates()
        ]

        self.assertEqual(tips, [["tip-0"], ["tip-1"]])

    def test_a_failed_base_tip_read_is_a_clean_round_but_the_total_cap_still_bounds_it(self):
        self._start(self._flow())
        self.gh._failing_calls = {"branch_tip"}
        for _ in range(9):
            self._round(move_base=False)
        self.assertEqual(self._gate_outcomes(), ["conflicted"] * 9)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.assertIn("pr_conflict_total_cap reached: 10 conflicts", self._escalation_note())

    def test_escalated_resolutions_each_add_one_failure(self):
        self._start(self._flow(failure_cap=2))
        for _ in range(2):
            fix = self.store.create_step(stage="fix-step", role="agent", item=self.item)
            self.store.complete_node(fix, "escalate")

        self.uc.execute()

        self.assertEqual(self._gate_outcomes(), ["gave-up"])
        self.assertIn("pr_conflict_cap reached: 2 failed resolutions in 1 conflicts",
                      self._escalation_note())

    def _escalate_and_resume(self):
        for _ in range(3):
            self._round(move_base=False)
        self.uc.execute()
        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.store.complete_node(self._open("escalate-step").id, "done")
        self.store.create_step(stage="watch-step", role="agent", item=self.item)

    def test_conflicts_after_a_human_resolves_the_escalation_count_from_zero(self):
        self._start(self._flow())
        self._escalate_and_resume()

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "conflicted")

    def test_failures_fire_the_cap_again_after_limit_rounds_since_the_cut(self):
        self._start(self._flow())
        self._escalate_and_resume()
        for _ in range(3):
            self._round(move_base=False)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")

    def test_escalated_resolutions_before_the_cut_stop_counting(self):
        self._start(self._flow(failure_cap=2))
        self.store.complete_node(self._open("watch-step").id, "done")
        for _ in range(2):
            fix = self.store.create_step(stage="fix-step", role="agent", item=self.item)
            self.store.complete_node(fix, "escalate")
        self.store.create_step(stage="watch-step", role="agent", item=self.item)
        self.uc.execute()
        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.store.complete_node(self._open("escalate-step").id, "done")
        self.store.create_step(stage="watch-step", role="agent", item=self.item)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "conflicted")

    def test_total_cap_restarts_after_the_gate_escalates(self):
        self._start(self._flow(total_cap=2))
        for _ in range(2):
            self._round(move_base=True)
        self.uc.execute()
        self.assertEqual(self._gate_outcomes(), ["conflicted", "conflicted", "gave-up"])
        self.assertTrue(
            self._escalation_note().startswith("pr_conflict_total_cap reached: 3 conflicts"),
            self._escalation_note())
        self.store.complete_node(self._open("escalate-step").id, "done")
        self.store.create_step(stage="watch-step", role="agent", item=self.item)

        for _ in range(2):
            self._round(move_base=True)
        self.assertEqual(self._gate_outcomes()[3:], ["conflicted", "conflicted"])
        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.assertEqual(len(self._gate_outcomes()), 6)

    def test_a_same_tip_conflict_after_the_cut_is_not_a_failure(self):
        self._start(self._flow(failure_cap=1))
        self._round(move_base=False)
        self.uc.execute()
        self.assertEqual(self._gate_outcomes(), ["conflicted", "gave-up"])
        self.store.complete_node(self._open("escalate-step").id, "done")
        self.store.create_step(stage="watch-step", role="agent", item=self.item)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes(), ["conflicted", "gave-up", "conflicted"])

    def test_a_declared_total_cap_escalates_the_sixth_conflict(self):
        self._start(self._flow(total_cap=5))
        for _ in range(5):
            self._round(move_base=True)
        self.assertEqual(self._gate_outcomes(), ["conflicted"] * 5)

        self.uc.execute()

        self.assertEqual(self._gate_outcomes()[-1], "gave-up")
        self.assertIn("pr_conflict_total_cap reached: 6 conflicts", self._escalation_note())


class _ClosesStepOnSyncRead(FakeGitHub):
    def __init__(self, close, **kw):
        super().__init__(**kw)
        self._close = close

    def pr_sync_state(self, pr):
        self._close()
        return super().pr_sync_state(pr)


class TestMonitorSkipsAStepAnotherPathClosed(unittest.TestCase):
    def test_a_step_closed_during_the_sync_read_is_not_closed_again(self):
        url = "https://github.com/x/y/pull/60"
        store = FakeStore()
        item = store.create_item("conflicting feature", "a description")
        plant_pr(store, item, url)
        step = store.create_step(stage="watch-step", role="agent", item=item)
        flow = _FlowAdapter(_CONFLICT_FLOW)
        complete = CompleteStepUseCase(store, flow, worktrees=NoopWorktrees(), config=None)
        real = complete.execute
        calls = []
        closed = []

        def close_elsewhere():
            if not closed:
                closed.append(real(CompleteInput(step=step, outcome="conflicted")))

        gh = _ClosesStepOnSyncRead(close_elsewhere, conflicted_prs={url})
        complete.execute = lambda i: calls.append(i) or real(i)
        uc = DispatchPrFeedbackUseCase(store, gh, flow, complete, **_TRUST)

        result = uc.execute()

        self.assertEqual(calls, [])
        self.assertEqual(result.conflicted, [])
        successors = [c for c in store.children(item) if c.previous_step == step]
        self.assertEqual(len(successors), 1)
