from dataclasses import dataclass
from typing import Optional

from lightcycle.domain.workflows.identity import parse_pin


@dataclass(frozen=True)
class FlowReading:
    pinned: Optional[str]
    loaded: Optional[str]

    @property
    def from_installed(self):
        return self.loaded is not None and self.loaded != self.pinned

    @property
    def unreadable(self):
        return self.pinned is not None and self.loaded is None

    @property
    def noted(self):
        pinned = parse_pin(self.pinned) if self.pinned else None
        return pinned is not None and (self.unreadable or self.from_installed)
