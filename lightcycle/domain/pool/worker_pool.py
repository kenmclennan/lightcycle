from lightcycle.domain.pool.worker import Worker


class WorkerPool:
    def __init__(self, workers):
        self._workers = list(workers)

    @property
    def workers(self):
        return list(self._workers)

    @classmethod
    def from_state(cls, state) -> "WorkerPool":
        return cls(Worker.from_state(d) for d in state)

    def alive(self, probe):
        return [w for w in self._workers if w.is_alive(probe)]

    def free_slots(self, max_agents, probe):
        return max_agents - len(self.alive(probe))

    def live_spawnids(self, probe):
        return {w.spawnid for w in self._workers if w.spawnid and w.is_alive(probe)}

    def inflight(self, probe, now, max_boot, sleeps=()):
        counts = {}
        for w in self.alive(probe):
            if w.is_booting(now, max_boot, sleeps):
                counts[w.role] = counts.get(w.role, 0) + 1
        return counts

    def covered_steps(self, probe):
        return {w.step for w in self.alive(probe) if w.step}

    def any_booting(self, probe, now, max_boot, sleeps=()):
        return any(w.is_booting(now, max_boot, sleeps) for w in self.alive(probe))

    def orphans(self, probe, now, max_boot, claimed_owner, sleeps=()):
        return [
            w
            for w in self.alive(probe)
            if w.spawnid
            and not w.is_booting(now, max_boot, sleeps)
            and self._claim_mismatch(w.step, w.spawnid, claimed_owner)
        ]

    @staticmethod
    def _claim_mismatch(step, spawnid, claimed_owner):
        return claimed_owner.get(step) != spawnid

    def stalled(self, probe, now, max_boot, stall_seconds, mtime_probe, sleeps=()):
        return [
            w
            for w in self.alive(probe)
            if w.is_stalled(now, max_boot, stall_seconds, mtime_probe, sleeps)
        ]

    def holding(self, probe, step_id, spawnid):
        for w in self.alive(probe):
            if w.step == step_id and w.spawnid and w.spawnid == spawnid:
                return w
        return None

    def dead_unchecked(self, probe):
        return [w for w in self._workers if w.spawnid and not w.checked and not w.is_alive(probe)]

    def dead_for_step(self, probe, step_id):
        matches = [w for w in self._workers if w.step == step_id and not w.is_alive(probe)]
        return max(matches, key=lambda w: w.started, default=None)

    def dead_steps_outside(self, probe, claimed_ids):
        return {
            w.step for w in self._workers
            if w.step and w.step not in claimed_ids and not w.is_alive(probe)
        }
