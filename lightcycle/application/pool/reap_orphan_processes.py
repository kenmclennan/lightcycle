import signal
from dataclasses import dataclass, field
from typing import List

from lightcycle.domain.pool import WorkerPool
from lightcycle.ports.workers import RegistryUnreadable

SIGTERM = int(signal.SIGTERM)
SIGKILL = int(signal.SIGKILL)
SIGCONT = int(signal.SIGCONT)
POLL_SECONDS = 0.05


@dataclass(frozen=True)
class OrphanProcess:
    pid: int
    worktree: str


@dataclass(frozen=True)
class OrphanReapResponse:
    ended: List[OrphanProcess] = field(default_factory=list)
    unended: List[OrphanProcess] = field(default_factory=list)
    left: List[OrphanProcess] = field(default_factory=list)


class ReapOrphanProcessesUseCase:
    def __init__(self, orphans, workers, machine, config, sleep, clock, now):
        self._orphans = orphans
        self._workers = workers
        self._machine = machine
        self._config = config
        self._sleep = sleep
        self._clock = clock
        self._now = now

    def execute(self):
        entries = self._orphans.scan()
        if not entries:
            return OrphanReapResponse()
        try:
            pool = WorkerPool(self._workers.workers_state())
            live = {
                int(w.pid) for w in pool.alive(self._workers.pid_alive)
                if w.pid is not None
            }
            dead = [
                w for w in pool.workers
                if w.step and not w.is_alive(self._workers.pid_alive)
            ]
        except RegistryUnreadable:
            return OrphanReapResponse()
        strays = self._strays(entries, live, dead)
        left = []
        candidates = []
        for entry in entries:
            for pid in entry.pids:
                if pid in live:
                    continue
                if not entry.exists or (entry.path, pid) in strays:
                    candidates.append(OrphanProcess(pid, entry.path))
                else:
                    left.append(OrphanProcess(pid, entry.path))
        signalled = [
            c for c in candidates if self._signal(c.pid, SIGCONT) | self._signal(c.pid, SIGTERM)
        ]
        grace = self._config.shutdown_grace_seconds()
        deadline = self._clock() + grace
        survivors = self._alive(signalled)
        while survivors and grace > 0 and self._clock() < deadline:
            self._sleep(POLL_SECONDS)
            survivors = self._alive(survivors)
        killed = []
        for c in survivors:
            if c.pid in self._orphans.pids_still_under(c.worktree):
                self._signal(c.pid, SIGCONT)
                self._signal(c.pid, SIGKILL)
                killed.append(c)
        if killed:
            self._sleep(POLL_SECONDS)
        unended = [c for c in killed if self._machine.signal_pid(c.pid, 0)]
        unended_pids = {c.pid for c in unended}
        ended = [
            c for c in signalled
            if c.pid not in unended_pids and not self._machine.signal_pid(c.pid, 0)
        ]
        return OrphanReapResponse(ended=ended, unended=unended, left=left)

    def _strays(self, entries, live, dead):
        existing = [e for e in entries if e.exists]
        pids = sorted({p for e in existing for p in e.pids if p not in live})
        if not pids or not dead:
            return set()
        info = self._machine.process_info(pids)
        starts_by_path = {}
        for entry in existing:
            starts_by_path[entry.path] = [
                w.started for w in dead
                if self._orphans.worktree_of_step(w.step) == entry.path
            ]
        now = self._now()
        strays = set()
        for entry in existing:
            starts = starts_by_path[entry.path]
            for pid in entry.pids:
                row = info.get(pid)
                if row is None or pid in live or row.ppid != 1 or row.has_tty:
                    continue
                began = now - row.age_seconds + 1
                if any(began >= started for started in starts):
                    strays.add((entry.path, pid))
        return strays

    def _alive(self, candidates):
        return [c for c in candidates if self._machine.signal_pid(c.pid, 0)]

    def _signal(self, pid, sig):
        return bool(self._machine.signal_pid(pid, sig))
