from dataclasses import dataclass
from typing import FrozenSet, Optional


@dataclass(frozen=True)
class CompleteInput:
    step: str
    outcome: str
    note: Optional[str] = None
    merged_prs: FrozenSet[str] = frozenset()
    by_engine: bool = False
    via_stage: Optional[str] = None
