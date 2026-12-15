import unittest

from lightcycle.application.pool import TickInput
from lightcycle.ports.store import StoreError
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step
from tests.support.tick_factory import make_tick
from tests.unit.test_phase_guard import RecordingLog
from tests.unit.test_pool import FakeConfig, FakeSpawner, FakeWorkers


class _Raises:
    def __init__(self, message="bad record", exc=RuntimeError):
        self._message = message
        self._exc = exc

    def execute(self, *args, **kwargs):
        raise self._exc(self._message)

    def reset(self):
        pass


GUARDED = {
    "config-reload": "config_reload",
    "release-interrupted": "release_gate",
    "stranded-gate": "stranded_gate",
    "monitor": "monitor",
    "github-poll": "github_poll_gate",
    "cadence": "cadence",
    "callouts": "callout_gate",
    "backup": "backup_gate",
    "guidance-sync": "guidance_gate",
    "accrual": "accrual",
    "hook-completions": "hook_completions",
}


class _RaisingReadyStore(FakeStore):
    def ready_steps(self):
        raise StoreError("unreadable")


class _RaisingAccrualStore(FakeStore):
    def accrue_active_seconds(self, step_ids, seconds):
        raise RuntimeError("bad record")


def _tick(store=None, workers=None, spawner=None, **overrides):
    overrides.setdefault("worker_log", RecordingLog())
    return make_tick(
        store if store is not None else FakeStore(),
        workers if workers is not None else FakeWorkers(),
        spawner if spawner is not None else FakeSpawner(),
        FakeConfig(max_agents=4), **overrides)


class TestTickPhaseIsolation(unittest.TestCase):
    def test_a_phase_that_raises_every_tick_does_not_stop_work_being_claimed(self):
        store = FakeStore()
        create_owned_step(store, "b1", stage="build", role="agent")
        spawner = FakeSpawner()
        tick = _tick(store, spawner=spawner, monitor=_Raises())

        results = [tick.execute(TickInput(now=1000.0 + i)) for i in range(3)]

        self.assertEqual(spawner.spawned[0], "agent")
        for result in results:
            self.assertEqual([f.phase for f in result.phase_failures], ["monitor"])
        self.assertEqual(results[2].phase_failures[0].repeats, 3)

    def test_every_guarded_phase_is_isolated(self):
        seen = []
        for phase, handle in GUARDED.items():
            tick = _tick(**{handle: _Raises()})
            result = tick.execute(TickInput(now=1000.0))
            self.assertEqual([f.phase for f in result.phase_failures], [phase], phase)
            seen.append(phase)

        store = _RaisingAccrualStore()
        tid = create_owned_step(store, "b1", stage="build", role="agent")
        store.claim_ready("agent", "sp-1")
        workers = FakeWorkers(
            workers=[{"spawnid": "sp-1", "role": "agent", "pid": 1, "step": tid,
                      "started": 900.0}],
            alive_pids={1})
        result = _tick(store, workers).execute(TickInput(now=1005.0, since=1000.0))
        self.assertEqual([f.phase for f in result.phase_failures], ["active-seconds"])
        seen.append("active-seconds")

        self.assertEqual(len(seen), 12)
        self.assertEqual(len(set(seen)), 12)

    def test_a_core_phase_failure_still_raises_out_of_the_tick(self):
        all_guarded = {handle: _Raises() for handle in GUARDED.values()}

        with self.assertRaises(StoreError):
            _tick(_RaisingReadyStore(), **all_guarded).execute(TickInput(now=1000.0))
        with self.assertRaises(RuntimeError):
            _tick(breaker_gate=_Raises("breaker"), **all_guarded).execute(
                TickInput(now=1000.0))
        with self.assertRaises(RuntimeError):
            _tick(sweep=_Raises("sweep"), **all_guarded).execute(TickInput(now=1000.0))

    def test_stale_failures_do_not_leak_into_the_next_response(self):
        store = FakeStore()
        tick = _tick(store, monitor=_Raises())
        ready = store.ready_steps
        store.ready_steps = lambda: (_ for _ in ()).throw(StoreError("unreadable"))
        with self.assertRaises(StoreError):
            tick.execute(TickInput(now=1000.0))
        store.ready_steps = ready
        tick._monitor = _Healthy()

        result = tick.execute(TickInput(now=1005.0))

        self.assertEqual(result.phase_failures, [])


class _Healthy:
    def execute(self, sleeps=()):
        from lightcycle.application.pool.monitor_prs import MonitorPrsResponse
        return MonitorPrsResponse(merged=[])


class TestRaisingGithubPollReadFailures(unittest.TestCase):
    def test_a_raising_github_poll_reports_no_read_failures(self):
        tick = _tick(github_poll_gate=_Raises())

        result = tick.execute(TickInput(now=1000.0))

        self.assertEqual(result.read_failures, ())
        self.assertEqual([f.phase for f in result.phase_failures], ["github-poll"])
