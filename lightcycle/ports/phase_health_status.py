from abc import ABC, abstractmethod
from typing import Optional

from lightcycle.domain.pool import PhaseHealth


class PhaseHealthStatusPort(ABC):
    @abstractmethod
    def load(self) -> Optional[PhaseHealth]:
        pass

    @abstractmethod
    def save(self, health: PhaseHealth) -> None:
        pass
