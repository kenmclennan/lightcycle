from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union


@dataclass(frozen=True)
class Comment:
    author: str
    body: str
    is_top_level: bool
    path: Optional[str] = None
    line: Optional[int] = None
    id: Optional[str] = None
    in_reply_to_id: Optional[str] = None
    created_at: float = 0.0
    review_id: Optional[str] = None


@dataclass(frozen=True)
class Review:
    author: str
    body: str
    created_at: float = 0.0
    state: str = ""
    id: Optional[str] = None


@dataclass(frozen=True)
class ReadFailure:
    returncode: int
    stderr: str


@dataclass(frozen=True)
class RateLimit:
    limit: int
    remaining: int
    reset: int


@dataclass(frozen=True)
class NotYetRead(ReadFailure):
    returncode: int = -2
    stderr: str = "no snapshot yet"


@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str
    conclusion: Optional[str]
    url: str = ""
    started_at: float = 0.0
    completed_at: float = 0.0
    workflow: str = ""
    workflow_file: str = ""


@dataclass(frozen=True)
class WorkflowRun:
    name: str
    workflow_file: str
    status: str
    url: str = ""


@dataclass(frozen=True)
class WorkflowFile:
    name: str
    text: Optional[str]


@dataclass(frozen=True)
class PrSync:
    behind: bool
    conflicted: bool
    head_sha: str
    base_key: str
    settled: bool = True
    read_at: Optional[float] = None
    draft: bool = False


@dataclass(frozen=True)
class ListedPr:
    url: str
    updated_at: float
    state: str
    merged: bool


@dataclass(frozen=True)
class PrView:
    state: str
    head_sha: str
    base_ref: str
    base_key: str
    mergeable: str
    merge_state_status: str
    updated_at: float
    branch_sha: str = ""
    draft: bool = False


@dataclass(frozen=True)
class StackLayer:
    number: int
    url: str
    head_ref: str
    base_ref: str
    head_sha: str
    state: str


class GitHubEventsPort(ABC):
    @abstractmethod
    def authenticated_login(self) -> Union[str, ReadFailure]:
        pass

    @abstractmethod
    def is_merged(self, pr: str) -> Union[bool, ReadFailure]:
        pass

    @abstractmethod
    def is_closed_unmerged(self, pr: str) -> Union[bool, ReadFailure]:
        pass

    @abstractmethod
    def last_push_time(self, pr: str) -> Union[float, ReadFailure]:
        pass

    @abstractmethod
    def comments_since(self, pr: str, since: float) -> Union[List[Comment], ReadFailure]:
        pass

    @abstractmethod
    def pull_comments(self, pr: str, since: float) -> Union[List[Comment], ReadFailure]:
        pass

    @abstractmethod
    def reviews(self, pr: str, since: float) -> Union[List[Review], ReadFailure]:
        pass

    @abstractmethod
    def head_sha(self, pr: str) -> Union[str, ReadFailure]:
        pass

    @abstractmethod
    def head_lags_branch(self, pr: str) -> Union[bool, ReadFailure]:
        pass

    @abstractmethod
    def changed_files(
        self, pr: str, sha: str, base: Optional[str] = None
    ) -> Union[frozenset, ReadFailure]:
        pass

    @abstractmethod
    def pr_files(self, pr: str) -> Union[frozenset, ReadFailure]:
        pass

    @abstractmethod
    def own_files(self, pr: str, sha: str) -> Union[frozenset, ReadFailure]:
        pass

    @abstractmethod
    def deleted_on_base(
        self, pr: str, sha: str, paths: frozenset
    ) -> Union[frozenset, ReadFailure]:
        pass

    @abstractmethod
    def diff_signature(
        self, pr: str, sha: str, base: Optional[str] = None
    ) -> Union[str, ReadFailure]:
        pass

    @abstractmethod
    def check_runs(self, pr: str, sha: str) -> Union[Tuple[CheckRun, ...], ReadFailure]:
        pass

    @abstractmethod
    def workflow_sources(self, pr: str, sha: str) -> Union[Tuple[WorkflowFile, ...], ReadFailure]:
        pass

    @abstractmethod
    def workflow_runs(self, pr: str, sha: str) -> Union[int, ReadFailure]:
        pass

    @abstractmethod
    def pr_workflow_runs(self, pr: str, sha: str) -> Union[Tuple[WorkflowRun, ...], ReadFailure]:
        pass

    @abstractmethod
    def issue_state(self, url: str) -> Union[str, ReadFailure]:
        pass

    @abstractmethod
    def pr_sync_state(self, pr: str) -> Union[PrSync, ReadFailure]:
        pass

    @abstractmethod
    def requires_up_to_date(self, base_key: str) -> Union[bool, ReadFailure]:
        pass

    @abstractmethod
    def required_checks(self, base_key: str) -> Union[Optional[frozenset], ReadFailure]:
        pass

    @abstractmethod
    def update_branch(self, pr: str, expected_head_sha: str) -> Union[None, ReadFailure]:
        pass

    @abstractmethod
    def list_prs(self, repo: str, cutoff: float) -> Union[Tuple[ListedPr, ...], ReadFailure]:
        pass

    @abstractmethod
    def repo_inline_comments(self, repo: str, since: float) -> Union[frozenset, ReadFailure]:
        pass

    @abstractmethod
    def branch_tip(self, repo: str, base: str) -> Union[str, ReadFailure]:
        pass

    @abstractmethod
    def pr_view(self, pr: str) -> Union[PrView, ReadFailure]:
        pass

    @abstractmethod
    def stack_view(self, stack_url: str) -> Union[Tuple[StackLayer, ...], ReadFailure]:
        pass

    @abstractmethod
    def rate_limit(self) -> Union[RateLimit, ReadFailure]:
        pass
