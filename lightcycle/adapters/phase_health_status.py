import json
import os
import sys

from lightcycle.domain.pool import phase_health_from_state
from lightcycle.ports.phase_health_status import PhaseHealthStatusPort


def phase_health_status_path(root):
    return os.path.join(root, "phase-health.json")


def load(root):
    p = phase_health_status_path(root)
    if not os.path.exists(p):
        return None
    try:
        with open(p) as f:
            return phase_health_from_state(json.loads(f.read()))
    except Exception as e:
        sys.stderr.write("warning: could not read phase health %s: %s\n" % (p, e))
        return None


def save(root, health):
    p = phase_health_status_path(root)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    try:
        os.makedirs(root, exist_ok=True)
        with open(tmp, "w") as f:
            f.write(json.dumps(health.as_dict(), indent=2))
        os.replace(tmp, p)
    except OSError as e:
        sys.stderr.write("warning: could not write phase health %s: %s\n" % (p, e))


class PhaseHealthStatusAdapter(PhaseHealthStatusPort):
    def __init__(self, config):
        self._config = config

    def load(self):
        return load(self._config.data_root())

    def save(self, health):
        return save(self._config.data_root(), health)
