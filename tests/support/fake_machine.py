from lightcycle.domain.pool.machine_headroom import MachineHeadroom
from lightcycle.domain.health.gh_tooling import GhTooling
from lightcycle.ports.machine import MachinePort


class FakeMachine(MachinePort):
    def __init__(self, headroom=None, rss=None, cwd_pids=None, gh_tooling=None,
                 alive=None, own_pids=None, stubborn=None, immortal=None,
                 process_table=None):
        self._headroom = headroom if headroom is not None else MachineHeadroom(pool_share=None)
        self._rss = rss
        self._cwd_pids = cwd_pids or {}
        self.cwd_calls = []
        self.signalled = []
        self.alive = set(alive or ())
        self.own_pids = set(own_pids or ())
        self.stubborn = set(stubborn or ())
        self.immortal = set(immortal or ())
        self._process_table = dict(process_table or {})
        self._gh_tooling = gh_tooling if gh_tooling is not None else GhTooling(
            version_text="gh version 2.103.3 (2026-01-01)\n",
        )

    def headroom(self, workers):
        return self._headroom

    def gh_tooling(self):
        return self._gh_tooling

    def self_rss(self):
        return self._rss

    def signal_pid(self, pid, sig):
        if pid <= 1 or pid in self.own_pids or pid not in self.alive:
            return False
        if sig == 0:
            return True
        self.signalled.append((pid, sig))
        if sig == 15 and pid not in self.stubborn:
            self.alive.discard(pid)
        elif sig == 9 and pid not in self.immortal:
            self.alive.discard(pid)
        return True

    def process_info(self, pids):
        return {
            pid: self._process_table[pid] for pid in pids
            if pid > 1 and pid in self.alive and pid in self._process_table
        }

    def cwd_pids_under(self, root):
        return self.cwd_pids_under_roots([root])[root]

    def cwd_pids_under_roots(self, roots):
        self.cwd_calls.append(list(roots))
        table = self._cwd_pids
        if isinstance(table, list):
            table = table[min(len(self.cwd_calls), len(table)) - 1]
        return {
            root: {
                path: list(pids) for path, pids in table.items()
                if path.startswith(root + "/")
            }
            for root in roots
        }
