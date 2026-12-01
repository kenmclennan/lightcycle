from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class PhaseFailure:
    phase: str
    error: str
    repeats: int


class PhaseGuardPort(ABC):
    @abstractmethod
    def run(self, phase, fn, fallback):
        pass

    @abstractmethod
    def take_failures(self):
        pass
