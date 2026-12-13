from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class TableRenderState:
    shape: Optional[tuple] = None
    stacked: bool = False

    def allows_cell_update(self, previous, needs_rebuild, initial=False) -> bool:
        return (
            self.shape == previous.shape
            and self.stacked == previous.stacked
            and not needs_rebuild
            and not initial
        )
