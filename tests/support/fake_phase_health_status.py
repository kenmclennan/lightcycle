from lightcycle.ports.phase_health_status import PhaseHealthStatusPort


class FakePhaseHealthStatus(PhaseHealthStatusPort):
    def __init__(self, health=None):
        self._health = health
        self.saves = []

    def load(self):
        return self._health

    def save(self, health):
        self._health = health
        self.saves.append(health)
