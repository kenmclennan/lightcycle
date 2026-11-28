from dataclasses import dataclass


@dataclass(frozen=True)
class ProcessInfo:
    ppid: int
    has_tty: bool
    age_seconds: int
