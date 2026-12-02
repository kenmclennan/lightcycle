import threading
from dataclasses import dataclass, field, replace
from typing import Optional

from lightcycle.ports.github import GitHubEventsPort, NotYetRead, PrSync, PrView, ReadFailure


@dataclass(frozen=True)
class PrEntry:
    state: str = ""
    view: Optional[PrView] = None
    updated_at: float = 0.0
    push_time: object = None
    cutoff_head: str = ""
    comments: object = None
    pull_comments: object = None
    reviews: object = None
    stale: bool = False
    read_at: float = 0.0


@dataclass(frozen=True)
class Wanted:
    prs: frozenset = frozenset()
    files: frozenset = frozenset()
    checks: frozenset = frozenset()
    stacks: frozenset = frozenset()
    signatures: frozenset = frozenset()
    epoch: int = 0


@dataclass
class _Pending:
    prs: set = field(default_factory=set)
    files: set = field(default_factory=set)
    checks: set = field(default_factory=set)
    stacks: set = field(default_factory=set)
    signatures: set = field(default_factory=set)


class PrSnapshot(GitHubEventsPort):
    def __init__(self, github):
        self._github = github
        self._lock = threading.Lock()
        self._entries = {}
        self._files = {}
        self._checks = {}
        self._stacks = {}
        self._signatures = {}
        self._required = {}
        self._required_failures = {}
        self._pending = _Pending()
        self._held = frozenset()
        self._epoch = 0
        self._confirmed = {}
        self._seeds = {}
        self._cutoff_changes = {}

    def seed_cutoff(self, pr, cutoff, head):
        with self._lock:
            self._seeds[pr] = (cutoff, head)

    def seed_of(self, pr):
        with self._lock:
            return self._seeds.get(pr)

    def note_cutoff(self, pr, cutoff, head):
        with self._lock:
            self._cutoff_changes[pr] = (cutoff, head)

    def take_cutoff_changes(self):
        with self._lock:
            changes, self._cutoff_changes = self._cutoff_changes, {}
        return changes

    def requeue_cutoff_changes(self, changes):
        with self._lock:
            for pr, pair in changes.items():
                self._cutoff_changes.setdefault(pr, pair)

    def _entry(self, pr):
        with self._lock:
            self._pending.prs.add(pr)
            return self._entries.get(pr)

    def entry_of(self, pr):
        with self._lock:
            return self._entries.get(pr)

    def is_stale(self, pr):
        entry = self.entry_of(pr)
        return entry is not None and entry.stale

    def hold_prs(self, prs):
        with self._lock:
            self._held = frozenset(prs)

    def take_wanted(self):
        with self._lock:
            pending, self._pending = self._pending, _Pending()
            self._epoch += 1
            epoch = self._epoch
            held = self._held
        return Wanted(
            prs=frozenset(pending.prs) | held, files=frozenset(pending.files),
            checks=frozenset(pending.checks), stacks=frozenset(pending.stacks),
            signatures=frozenset(pending.signatures), epoch=epoch,
        )

    def poll_epoch(self):
        with self._lock:
            return self._epoch

    def confirm(self, prs, epoch):
        with self._lock:
            for pr in prs:
                self._confirmed[pr] = max(epoch, self._confirmed.get(pr, 0))

    def confirmed_after(self, pr, epoch):
        with self._lock:
            return self._confirmed.get(pr, 0) > epoch

    def publish(self, pr, entry):
        with self._lock:
            self._entries[pr] = entry

    def publish_files(self, pr, sha, files):
        with self._lock:
            self._files[(pr, sha)] = files

    def publish_checks(self, pr, sha, runs):
        with self._lock:
            self._checks[(pr, sha)] = runs

    def publish_stack(self, url, value):
        with self._lock:
            self._stacks[url] = value

    def publish_signature(self, pr, sha, value):
        with self._lock:
            self._signatures[(pr, sha)] = value

    def known_signature(self, pr, sha):
        with self._lock:
            return (pr, sha) in self._signatures

    def publish_required(self, base_key, value):
        with self._lock:
            self._required[base_key] = value
            self._required_failures.pop(base_key, None)

    def publish_required_failure(self, base_key, failure):
        with self._lock:
            self._required_failures[base_key] = failure

    def mark_stale(self, pr):
        with self._lock:
            current = self._entries.get(pr)
            if current is None:
                self._entries[pr] = PrEntry(stale=True)
            else:
                self._entries[pr] = replace(current, stale=True)

    def known_files(self, pr, sha):
        with self._lock:
            return (pr, sha) in self._files

    def retain(self, prs, check_prs, stacks=frozenset()):
        with self._lock:
            prs = frozenset(prs) | self._held
            self._entries = {pr: e for pr, e in self._entries.items() if pr in prs}
            self._confirmed = {pr: e for pr, e in self._confirmed.items() if pr in prs}
            self._seeds = {pr: s for pr, s in self._seeds.items() if pr in prs}
            self._files = {k: v for k, v in self._files.items() if k[0] in prs}
            self._checks = {
                k: v for k, v in self._checks.items() if k[0] in prs and k[0] in check_prs
            }
            self._signatures = {k: v for k, v in self._signatures.items() if k[0] in prs}
            self._stacks = {u: v for u, v in self._stacks.items() if u in stacks}

    def authenticated_login(self):
        return self._github.authenticated_login()

    def workflow_sources(self, pr, sha):
        return self._github.workflow_sources(pr, sha)

    def workflow_runs(self, pr, sha):
        return self._github.workflow_runs(pr, sha)

    def pr_workflow_runs(self, pr, sha):
        return self._github.pr_workflow_runs(pr, sha)

    def issue_state(self, url):
        return self._github.issue_state(url)

    def requires_up_to_date(self, base_key):
        return self._github.requires_up_to_date(base_key)

    def required_checks(self, base_key):
        with self._lock:
            if base_key in self._required:
                return self._required[base_key]
            if base_key in self._required_failures:
                return self._required_failures[base_key]
        return NotYetRead()

    def update_branch(self, pr, expected_head_sha):
        return self._github.update_branch(pr, expected_head_sha)

    def list_prs(self, repo, cutoff):
        return self._github.list_prs(repo, cutoff)

    def repo_inline_comments(self, repo, since):
        return self._github.repo_inline_comments(repo, since)

    def branch_tip(self, repo, base):
        return self._github.branch_tip(repo, base)

    def pr_files(self, pr):
        return self._github.pr_files(pr)

    def own_files(self, pr, sha):
        return self._github.own_files(pr, sha)

    def deleted_on_base(self, pr, sha, paths):
        return self._github.deleted_on_base(pr, sha, paths)

    def pr_view(self, pr):
        return self._github.pr_view(pr)

    def _state(self, pr):
        entry = self._entry(pr)
        if entry is None or not entry.state:
            return NotYetRead()
        return entry.state

    def is_merged(self, pr):
        state = self._state(pr)
        return state if isinstance(state, ReadFailure) else state == "MERGED"

    def is_closed_unmerged(self, pr):
        state = self._state(pr)
        return state if isinstance(state, ReadFailure) else state == "CLOSED"

    def _view(self, pr):
        entry = self._entry(pr)
        if entry is None or entry.view is None:
            return NotYetRead()
        return entry.view

    def head_sha(self, pr):
        view = self._view(pr)
        return view if isinstance(view, ReadFailure) else view.head_sha

    def head_lags_branch(self, pr):
        view = self._view(pr)
        if isinstance(view, ReadFailure):
            return view
        return bool(view.branch_sha and view.head_sha and view.branch_sha != view.head_sha)

    def stack_view(self, stack_url):
        with self._lock:
            self._pending.stacks.add(stack_url)
            return self._stacks.get(stack_url, NotYetRead())

    def is_upper_layer(self, pr):
        with self._lock:
            stacks = list(self._stacks.values())
        for layers in stacks:
            if isinstance(layers, ReadFailure):
                continue
            seen_open = False
            for layer in layers:
                if layer.url == pr:
                    return seen_open
                if layer.state != "merged":
                    seen_open = True
        return False

    def rate_limit(self):
        return self._github.rate_limit()

    def pr_sync_state(self, pr):
        view = self._view(pr)
        if isinstance(view, ReadFailure):
            return view
        entry_read_at = self.entry_of(pr).read_at
        return PrSync(
            behind=view.merge_state_status == "BEHIND",
            conflicted=view.mergeable == "CONFLICTING" or view.merge_state_status == "DIRTY",
            head_sha=view.head_sha,
            base_key=view.base_key,
            settled=view.mergeable != "UNKNOWN" and view.merge_state_status != "UNKNOWN",
            read_at=entry_read_at,
            draft=view.draft,
        )

    def last_push_time(self, pr):
        entry = self._entry(pr)
        if entry is None or entry.push_time is None:
            return NotYetRead()
        return entry.push_time

    def _timed(self, pr, attr, since):
        entry = self._entry(pr)
        items = getattr(entry, attr) if entry is not None else None
        if items is None:
            return NotYetRead()
        if isinstance(items, ReadFailure):
            return items
        return [i for i in items if i.created_at > since]

    def comments_since(self, pr, since):
        return self._timed(pr, "comments", since)

    def pull_comments(self, pr, since):
        return self._timed(pr, "pull_comments", since)

    def reviews(self, pr, since):
        return self._timed(pr, "reviews", since)

    def changed_files(self, pr, sha, base=None):
        self._entry(pr)
        with self._lock:
            if (pr, sha) in self._files:
                return self._files[(pr, sha)]
            self._pending.files.add((pr, sha))
        return NotYetRead()

    def diff_signature(self, pr, sha, base=None):
        self._entry(pr)
        with self._lock:
            if (pr, sha) in self._signatures:
                return self._signatures[(pr, sha)]
            self._pending.signatures.add((pr, sha))
        return NotYetRead()

    def check_runs(self, pr, sha):
        self._entry(pr)
        with self._lock:
            self._pending.checks.add(pr)
            if (pr, sha) in self._checks:
                return self._checks[(pr, sha)]
        return NotYetRead()
