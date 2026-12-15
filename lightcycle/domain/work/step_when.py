from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True, slots=True)
class StepWhen:
    id: str
    item: str
    stage: Optional[str]
    created_at: Optional[str]
