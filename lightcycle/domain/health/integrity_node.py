from dataclasses import dataclass
from typing import Optional, Tuple

from lightcycle.domain.work.state import State


@dataclass(frozen=True)
class IntegrityArtifact:
    type: str
    value: str


@dataclass(frozen=True)
class IntegrityNode:
    id: str
    type: str
    item: Optional[str]
    state: State
    watched_step: Optional[str]
    artifacts: Tuple[IntegrityArtifact, ...] = ()
