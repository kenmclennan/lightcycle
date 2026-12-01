from lightcycle.domain.pool.worker import Worker
from lightcycle.ports.workers import WorkersPort


class FakeWorkers(WorkersPort):
    def __init__(self, workers=None, alive_pids=(), delayed_death=False):
        self._workers = workers or []
        self._alive = set(alive_pids)
        self._delayed_death = delayed_death
        self._zombie_pids = set()
        self.killed = []
        self.events = []

    def workers_state(self):
        return [Worker.from_state(d) for d in self._workers]

    def seed(self, workers):
        self._workers = list(workers)

    def begin_tick(self):
        return None

    def end_tick(self):
        return None

    def pid_alive(self, pid, started=None):
        return pid in self._alive

    def reap(self):
        for pid in self._zombie_pids:
            self._alive.discard(pid)
        self._zombie_pids.clear()

    def kill(self, pid):
        self.killed.append(pid)
        self.events.append(("kill", pid))
        if self._delayed_death:
            self._zombie_pids.add(pid)
        else:
            self._alive.discard(pid)

    def prune_workers(self, keep_dead=None):
        if keep_dead is None:
            return 0
        dead_idx = [i for i, w in enumerate(self._workers) if w.get("pid") not in self._alive]
        n_drop = max(0, len(dead_idx) - keep_dead)
        if not n_drop:
            return 0
        drop = set(dead_idx[:n_drop])
        self._workers = [w for i, w in enumerate(self._workers) if i not in drop]
        return n_drop

    def set_step(self, spawnid, step):
        for w in self._workers:
            if w.get("spawnid") == spawnid:
                w["step"] = step

    def forget_step(self, step):
        for w in self._workers:
            if w.get("step") == step:
                w["step"] = None

    def step_for(self, spawnid):
        for w in self._workers:
            if w.get("spawnid") == spawnid:
                return w.get("step")
        return None

    def mark_checked(self, spawnid):
        for w in self._workers:
            if w.get("spawnid") == spawnid:
                w["checked"] = True

    def mark_halted(self, spawnid):
        self.events.append(("mark_halted", spawnid))
        for w in self._workers:
            if w.get("spawnid") == spawnid:
                w["halted"] = True

    def set_pid_started(self, spawnid, pid_started):
        for w in self._workers:
            if w.get("spawnid") == spawnid:
                w["pid_started"] = pid_started
