from lightcycle.domain.pool.phase_health import PhaseFailureRecord


class ReadFailureStreaks:
    def __init__(self):
        self._records = {}

    def recorded(self, failed, now):
        records = {}
        for name in sorted(failed):
            earlier = self._records.get(name)
            if earlier is None:
                records[name] = PhaseFailureRecord(name, failed[name], now, now, 1, "polls")
            else:
                records[name] = PhaseFailureRecord(
                    name, failed[name], earlier.first_at, now, earlier.ticks + 1, "polls")
        self._records = records
        return tuple(records.values())

    def clear(self):
        self._records = {}
