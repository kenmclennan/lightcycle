import sys
from dataclasses import dataclass

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow.feedback_route import FeedbackRoute
from lightcycle.application.work.held_comment_rejection import HeldCommentRejection
from lightcycle.application.work.live_worker import live_claimed_step
from lightcycle.ports.git import GitReadError
from lightcycle.ports.workers import RegistryUnreadable


@dataclass(frozen=True)
class RemoveNodeInput:
    id: str
    force: bool = False


@dataclass(frozen=True)
class RemoveNodeResponse:
    id: str
    steps_removed: int
    worktree_removed: bool


class RemoveNodeUseCase:
    def __init__(self, store, workers, worktrees, git, complete):
        self._store = store
        self._workers = workers
        self._worktrees = worktrees
        self._git = git
        self._held_comments = HeldCommentRejection(store, complete)

    def _worktree_dirty(self, node_id):
        if not self._worktrees.has_worktree_history(node_id):
            return False
        return any(
            self._git.worktree_registered(target, path) and self._git.has_uncommitted(path)
            for target, path in self._worktrees.worktrees_of(node_id)
        )

    def execute(self, input: RemoveNodeInput) -> RemoveNodeResponse:
        try:
            node = self._store.get_node(input.id)
        except KeyError:
            raise UseCaseError("no such node: %s" % input.id)

        children = self._store.children(node.id)
        step_ids = {c.id for c in children if c.type == "step"}
        if node.type == "step":
            step_ids.add(node.id)
        try:
            live = live_claimed_step(self._store, self._workers, step_ids)
        except RegistryUnreadable as e:
            raise UseCaseError(
                "refusing to delete %s: could not verify no live worker holds a claimed step "
                "- %s" % (node.id, e)
            )
        if live is not None:
            raise UseCaseError(
                "refusing to delete %s: step %s is claimed by a live worker "
                "- stop the pool or sweep first" % (node.id, live)
            )

        if node.type == "step":
            watchers = FeedbackRoute.watchers(self._store, node)
            if watchers:
                named = ", ".join(watchers)
                raise UseCaseError(
                    "refusing to delete %s: open feedback step %s watches it "
                    "- close or remove %s first" % (node.id, named, named)
                )

        if node.type == "item" and not input.force:
            try:
                dirty = self._worktree_dirty(node.id)
            except GitReadError as e:
                raise UseCaseError(
                    "refusing to delete %s: could not verify worktree state - %s" % (node.id, e)
                )
            if dirty:
                raise UseCaseError(
                    "refusing to delete %s: worktree has uncommitted changes "
                    "- commit or discard, or use --force" % node.id
                )
            unmerged = self._worktrees.unmerged_refusals(node.id)
            if unmerged:
                raise UseCaseError(
                    "refusing to delete %s: %s - merge or push the work, or use --force"
                    % (node.id, "; ".join(unmerged))
                )

        steps_removed = 0
        removed_steps = []
        with self._store.transaction():
            if node.type == "item":
                self._held_comments.execute(
                    self._store.runs_of(node.id), "the item was removed")
            for c in children:
                if c.type == "step":
                    self._store.delete(c.id)
                    removed_steps.append(c.id)
                    steps_removed += 1
            self._store.delete(node.id)
            if node.type == "step":
                removed_steps.append(node.id)

        for step_id in removed_steps:
            self._workers.forget_step(step_id)

        worktree_removed = False
        if node.type == "item":
            try:
                self._worktrees.remove(node.id)
                worktree_removed = True
            except GitReadError as e:
                print("warning: worktree of %s not removed: %s" % (node.id, e), file=sys.stderr)

        return RemoveNodeResponse(
            id=node.id, steps_removed=steps_removed, worktree_removed=worktree_removed
        )
