from lightcycle.application.feedback.hold_comment import pr_label
from lightcycle.application.flow.engine_steps import (
    OVERTAKEN_COMMENTS_ORIGIN_LABEL,
    OVERTAKEN_COMMENTS_STEP,
)
from lightcycle.domain.feedback import KIND_INLINE, KIND_MENTION, KIND_REVIEW
from lightcycle.domain.work import State

_ANCHORS = {
    KIND_INLINE: "discussion_r",
    KIND_REVIEW: "pullrequestreview-",
    KIND_MENTION: "issuecomment-",
}


class OvertakenComments:
    def __init__(self, store):
        self._store = store

    def file(self, item_id):
        held = self._held(item_id)
        if not held:
            return None
        item = self._store.get_item(item_id)
        prs = self._prs(item_id, held)
        notice_id = self._store.create_item(
            "PR comments to check: %s" % ", ".join(pr_label(pr) for pr in prs),
            self._describe(item, prs, held),
            project=item.project,
            shortcode=item_id.rsplit("-", 1)[0],
        )
        self._store.label_add(notice_id, OVERTAKEN_COMMENTS_ORIGIN_LABEL)
        return self._store.create_step(
            stage=OVERTAKEN_COMMENTS_STEP, role="human", item=notice_id)

    def _held(self, item_id):
        held = []
        for step in self._store.children(item_id):
            if step.state == State.DONE:
                continue
            values = {a.type: a.value for a in self._store.item_artifacts(step.id)}
            keys = values.get("admitted-comments", "").split()
            if keys:
                held.append((step.id, values.get("feedback-pr"), keys))
        return held

    def _prs(self, item_id, held):
        prs = []
        for _, pr, _ in held:
            found = [pr] if pr else [run.pr for run in self._store.runs_of(item_id) if run.pr]
            prs += [p for p in found if p not in prs]
        return prs

    def _describe(self, item, prs, held):
        keys = [key for _, _, step_keys in held for key in step_keys]
        lines = [
            "Comments: %s (%s)" % (" ".join(keys), item.id),
            "Item: %s - %s" % (item.id, item.title),
        ]
        lines += ["PR: %s" % pr for pr in prs]
        lines += [
            "",
            "%s closed while a feedback step still held these comments, so they may not have "
            "been acted on." % item.id,
            "",
        ]
        lines += [
            self._comment_line(step_id, pr, key)
            for step_id, pr, step_keys in held
            for key in step_keys
        ]
        lines += [
            "",
            "Read each comment. For a change still wanted, file an item with --caused-by %s. "
            "Then run `lc done <this step> done`." % item.id,
        ]
        return "\n".join(lines)

    def _comment_line(self, step_id, pr, key):
        kind, _, comment_id = key.partition(":")
        link = " %s#%s%s" % (pr, _ANCHORS[kind], comment_id) if pr else ""
        return "- %s%s (step %s)" % (key, link, step_id)
