import asyncio
import contextvars
import os
import shutil
import tempfile

from lightcycle import __version__
from lightcycle.application.inspect import DoctorReport
from lightcycle.application.setup import UpgradeResponse
from lightcycle.ports.workflow_source import RemoteProbe
from lightcycle.application.work.report import ReportInput, ReportUseCase
from lightcycle.adapters.backup import SqliteBackupAdapter
from lightcycle.adapters.breaker import BreakerAdapter
from lightcycle.adapters.fsio import FsAdapter
from lightcycle.adapters.github import GitHubEventsAdapter
from lightcycle.adapters.gitio import GitAdapter
from lightcycle.adapters.launcher import LauncherAdapter
from lightcycle.adapters.drain import PoolDrainAdapter
from lightcycle.adapters.lock import RunLockAdapter
from lightcycle.adapters.machine import MachineAdapter
from lightcycle.adapters.guidance_sync_status import GuidanceSyncStatusAdapter
from lightcycle.adapters.config_reload_status import ConfigReloadStatusAdapter
from lightcycle.adapters.gh_shim import GhShimAdapter
from lightcycle.adapters.github_budget_status import GithubBudgetStatusAdapter
from lightcycle.adapters.phase_health_status import PhaseHealthStatusAdapter
from lightcycle.adapters.tick_timing_status import TickTimingStatusAdapter
from lightcycle.adapters.memory_gate_status import MemoryGateStatusAdapter
from lightcycle.adapters.scaffold import ScaffoldAdapter
from lightcycle.adapters.spawner import SpawnerAdapter
from lightcycle.adapters.sqlite_store import SqliteStore
from lightcycle.adapters.worker_log import WorkerLogAdapter
from lightcycle.adapters.workers import WorkersAdapter
from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter
from lightcycle.adapters.workflow_source import WorkflowSourceAdapter
from lightcycle.config import Config, _SEED_KEYS
from lightcycle.container import Container
from lightcycle.ports.backup import BackupPort
from lightcycle.ports.breaker import BreakerPort
from lightcycle.ports.git import GitPort
from lightcycle.ports.launcher import LauncherPort
from lightcycle.ports.lock import LockAcquisition, RunLockPort
from lightcycle.ports.guidance_sync_status import GuidanceSyncStatusPort
from lightcycle.ports.config_reload_status import ConfigReloadStatusPort
from lightcycle.ports.memory_gate_status import MemoryGateStatusPort
from lightcycle.ports.scaffold import ScaffoldPort
from lightcycle.ports.spawner import SpawnerPort
from lightcycle.ports.workflow_source import WorkflowSourcePort
from lightcycle.adapters.tui.app import LightcycleApp
from lightcycle.adapters.tui.design_system import ACTIVE_GLYPH_REST_INDEX
from lightcycle.adapters.tui.hub import NodeHubScreen
from lightcycle.adapters.tui.done_list import DoneLoad
from tests.support.fake_drain import FakeDrain
from tests.support.fake_fs import FakeFs
from tests.support.fake_gh_shim import FakeGhShim
from lightcycle.adapters.tui.kitty_health_icon import KittyHealthIconAdapter
from tests.support.fake_health_icon import FakeHealthIcon
from tests.support.fake_github_budget_status import FakeGithubBudgetStatus
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from tests.support.fake_tick_timing_status import FakeTickTimingStatus
from tests.support.fake_github import FakeGitHub
from tests.support.fake_machine import FakeMachine
from tests.support.fake_store import FakeStore
from tests.support.fake_workers import FakeWorkers


def _healthy_doctor():
    return DoctorReport(problems={})


def _no_upgrade_available():
    return UpgradeResponse(current=__version__, remote=__version__, available=False, applied=False)


class FakeLock(RunLockPort):
    def __init__(self, running=False, pid=4242):
        self._running = running
        self._pid = pid

    def acquire(self):
        return LockAcquisition(True, self._pid)

    def release(self):
        pass

    def is_running(self):
        return self._running

    def holder_pid(self):
        return self._pid if self._running else None

    def set_running(self, running):
        self._running = running


class FakeBreakerPort(BreakerPort):
    def __init__(self, is_open=False, reset_at=None):
        self._state = {"open": is_open, "reset_at": reset_at}

    def load(self):
        return dict(self._state)

    def save(self, state):
        self._state = dict(state)


class FakeMemoryGateStatus(MemoryGateStatusPort):
    def __init__(self, state=None):
        self._state = state

    def load(self):
        return self._state

    def save(self, state):
        self._state = state


class FakeConfigReloadStatus(ConfigReloadStatusPort):
    def __init__(self, state=None):
        self._state = state

    def load(self):
        return self._state

    def save(self, state):
        self._state = state


class FakeGuidanceSyncStatus(GuidanceSyncStatusPort):
    def __init__(self, state=None):
        self._state = state

    def load(self):
        return self._state

    def save(self, state):
        self._state = state


class FakeLauncher(LauncherPort):
    def __init__(self, url_succeeds=True, path_succeeds=True, returncode=0, edit_raises=None):
        self.url_succeeds = url_succeeds
        self.path_succeeds = path_succeeds
        self.returncode = returncode
        self.edit_raises = edit_raises
        self.opened_urls = []
        self.opened_paths = []
        self.edited = None
        self.edited_detached = None

    def open_url(self, url):
        self.opened_urls.append(url)
        return self.url_succeeds

    def open_path(self, path):
        self.opened_paths.append(path)
        return self.path_succeeds

    def edit(self, editor, path):
        if self.edit_raises is not None:
            raise self.edit_raises
        self.edited = (editor, path)
        return self.returncode

    def edit_detached(self, editor, path):
        if self.edit_raises is not None:
            raise self.edit_raises
        self.edited_detached = (editor, path)


class FakeWorkflowSource(WorkflowSourcePort):
    def fetch(self, url, ref):
        return None

    def read_manifest(self, checkout_dir):
        return None

    def pin(self, origin, bundle):
        return None

    def has_version(self, origin, sha):
        return False

    def pinned_bundle(self, origin, sha):
        return None

    def current_sha(self, origin):
        return None

    def probe_remote(self, url, ref):
        return RemoteProbe()

    def workflow_names(self, origin, sha):
        return []

    def write_registry(self, origin, url, ref, current, writable):
        pass

    def read_registry(self, origin):
        return None

    def list_origins(self):
        return []

    def list_versions(self, origin):
        return []

    def remove_version(self, origin, sha):
        pass

    def remove_origin(self, origin):
        pass

    def resolve_agent(self, role, pin):
        return None


_TEMP_ROOTS = []


def _tracked_mkdtemp():
    root = tempfile.mkdtemp()
    _TEMP_ROOTS.append(root)
    return root


def _sweep_temp_roots():
    while _TEMP_ROOTS:
        shutil.rmtree(_TEMP_ROOTS.pop(), ignore_errors=True)


class HermeticTuiConfig(Config):
    def __init__(self, autostart_pool=False, tui_metrics=False, upgrade_check_seconds=3600,
                 doctor_check_seconds=3600, health_icons=False):
        root = _tracked_mkdtemp()
        home = os.path.join(root, "home")
        os.makedirs(home)
        cfg_path = os.path.join(home, "config")
        seeded = dict(_SEED_KEYS)
        seeded["tui-autostart-pool"] = "true" if autostart_pool else "false"
        seeded["tui-health-icons"] = "on" if health_icons else "off"
        seeded["tui-metrics"] = "true" if tui_metrics else "false"
        seeded["tui-upgrade-check-seconds"] = str(upgrade_check_seconds)
        seeded["tui-doctor-check-seconds"] = str(doctor_check_seconds)
        seeded["projects"] = os.path.join(root, "projects")
        seeded["specs"] = os.path.join(root, "specs")
        seeded["backups-dir"] = os.path.join(root, "backups-dir")
        os.makedirs(seeded["projects"])
        os.makedirs(seeded["specs"])
        os.makedirs(seeded["backups-dir"])
        with open(cfg_path, "w") as f:
            f.writelines("%s: %s\n" % (k, v) for k, v in seeded.items())
        super().__init__(environ={"LC_HOME": home, "LC_CONFIG": cfg_path})


class NonHermeticContainerError(Exception):
    pass


class FakeSpawner(SpawnerPort):
    def __init__(self, pid=4242):
        self._pid = pid
        self.pool_spawns = 0

    def spawn_worker(self, role):
        raise NonHermeticContainerError(
            "container.spawner.spawn_worker() was called without a fake in this test container"
        )

    def spawn_pool(self):
        self.pool_spawns += 1
        return self._pid


def _poisoned(port_cls, port_name):
    def _raise(method_name):
        def _fn(self, *a, **kw):
            raise NonHermeticContainerError(
                "container.%s.%s() was called without a fake in this test container"
                % (port_name, method_name)
            )
        return _fn

    attrs = {name: _raise(name) for name in port_cls.__abstractmethods__}
    return type("Poisoned" + port_cls.__name__, (port_cls,), attrs)()


_LIVE_ADAPTER_TYPES = {
    "config": Config,
    "store": SqliteStore,
    "lock": RunLockAdapter,
    "drain": PoolDrainAdapter,
    "git": GitAdapter,
    "spawner": SpawnerAdapter,
    "workers": WorkersAdapter,
    "fs": FsAdapter,
    "github": GitHubEventsAdapter,
    "breaker": BreakerAdapter,
    "backup": SqliteBackupAdapter,
    "workflow_source": WorkflowSourceAdapter,
    "launcher": LauncherAdapter,
    "workflow_bundle": WorkflowBundleAdapter,
    "worker_log": WorkerLogAdapter,
    "scaffold": ScaffoldAdapter,
    "machine": MachineAdapter,
    "memory_gate_status": MemoryGateStatusAdapter,
    "github_budget_status": GithubBudgetStatusAdapter,
    "tick_timing_status": TickTimingStatusAdapter,
    "phase_health_status": PhaseHealthStatusAdapter,
    "health_icon": KittyHealthIconAdapter,
    "gh_shim": GhShimAdapter,
    "config_reload_status": ConfigReloadStatusAdapter,
    "guidance_sync_status": GuidanceSyncStatusAdapter,
}


def assert_hermetic(container):
    for field, real_type in _LIVE_ADAPTER_TYPES.items():
        if type(getattr(container, field)) is real_type:
            raise NonHermeticContainerError(
                "make_test_container built a real %s (%s) - tests would touch "
                "real config, disk, or the network" % (field, real_type.__name__)
            )


def make_test_container(store=None, lock=None, breaker=None, fs=None, workers=None,
                         launcher=None, git=None, spawner=None, github=None, backup=None,
                         workflow_bundle=None, worker_log=None, autostart_pool=False,
                         machine=None, memory_gate_status=None, guidance_sync_status=None,
                         github_budget_status=None, tick_timing_status=None,
                         phase_health_status=None, tui_metrics=False,
                         upgrade_check_seconds=3600, doctor_check_seconds=3600, drain=None,
                         config_reload_status=None, health_icon=None, health_icons=False):
    fs_double = fs or FakeFs()
    config = HermeticTuiConfig(
        autostart_pool=autostart_pool, tui_metrics=tui_metrics,
        upgrade_check_seconds=upgrade_check_seconds, doctor_check_seconds=doctor_check_seconds,
        health_icons=health_icons)
    store_double = store
    if store_double is None:
        store_double = FakeStore()
        store_double.add_project(
            "specs", local_path=config.load_config().get("specs")
        )
    container = Container(
        store=store_double,
        lock=lock or FakeLock(running=False),
        drain=drain if drain is not None else FakeDrain(),
        config=config,
        workflow_source=FakeWorkflowSource(),
        breaker=breaker or FakeBreakerPort(),
        fs=fs_double,
        workflow_bundle=workflow_bundle if workflow_bundle is not None else fs_double,
        worker_log=worker_log if worker_log is not None else fs_double,
        scaffold=_poisoned(ScaffoldPort, "scaffold"),
        workers=workers or FakeWorkers(),
        launcher=launcher or FakeLauncher(),
        git=git or _poisoned(GitPort, "git"),
        spawner=spawner if spawner is not None else FakeSpawner(),
        github=github or FakeGitHub(),
        backup=backup or _poisoned(BackupPort, "backup"),
        machine=machine if machine is not None else FakeMachine(),
        memory_gate_status=(
            memory_gate_status if memory_gate_status is not None else FakeMemoryGateStatus()
        ),
        github_budget_status=(
            github_budget_status if github_budget_status is not None
            else FakeGithubBudgetStatus()
        ),
        tick_timing_status=(
            tick_timing_status if tick_timing_status is not None
            else FakeTickTimingStatus()
        ),
        phase_health_status=(
            phase_health_status if phase_health_status is not None
            else FakePhaseHealthStatus()
        ),
        health_icon=health_icon if health_icon is not None else FakeHealthIcon(),
        gh_shim=FakeGhShim(),
        guidance_sync_status=(
            guidance_sync_status if guidance_sync_status is not None
            else FakeGuidanceSyncStatus()
        ),
        config_reload_status=(
            config_reload_status if config_reload_status is not None
            else FakeConfigReloadStatus()
        ),
    )
    assert_hermetic(container)
    return container


def _start_background_timers_paused(set_interval):
    def _set_interval(self, interval, callback=None, **kwargs):
        if getattr(callback, "__name__", None) in (
            "_tick_active_glyph", "_refresh", "_tick_pool_transition", "_start_upgrade_check",
            "_start_doctor_check",
        ):
            kwargs.setdefault("pause", True)
        return set_interval(self, interval, callback, **kwargs)

    return _set_interval


def _start_filter_debounce_paused(set_timer):
    def _set_timer(self, delay, callback=None, **kwargs):
        if getattr(callback, "__name__", None) in ("_on_backlog_filter_settled", "_on_done_filter_settled"):
            kwargs.setdefault("pause", True)
        return set_timer(self, delay, callback, **kwargs)

    return _set_timer


LightcycleApp.set_timer = _start_filter_debounce_paused(LightcycleApp.set_timer)
LightcycleApp.set_interval = _start_background_timers_paused(LightcycleApp.set_interval)
NodeHubScreen.set_interval = _start_background_timers_paused(NodeHubScreen.set_interval)


class TuiSession:
    def __init__(self, container, now=None, upgrade_check=None, size=None, settle=True,
                 doctor_check=None, report_compute=None, done_compute=None):
        self.app = LightcycleApp(container, now=now, upgrade_check=upgrade_check or _no_upgrade_available,
                               doctor_check=doctor_check or _healthy_doctor,
                               report_compute=report_compute or _report_over(container.store),
                               done_compute=done_compute or DoneLoad(container.store).execute)
        self.store = container.store
        self._loop = asyncio.new_event_loop()
        self._ctx = contextvars.copy_context()
        self._run_test_cm = self.app.run_test(size=size) if size else self.app.run_test()
        self.pilot = self._run(self._run_test_cm.__aenter__())
        if settle:
            self.pause()

    def _run(self, coro):
        task = self._loop.create_task(coro, context=self._ctx)
        return self._loop.run_until_complete(task)

    def run(self, func):
        async def _call():
            return func()

        return self._run(_call())

    def press(self, key):
        self._run(self.pilot.press(key))
        self.pause()

    def press_nowait(self, key):
        self._run(self.pilot.press(key))

    def _glyph_timer_owners(self):
        targets = [self.app, *self.app.screen_stack]
        return [t for t in targets if getattr(t, "_active_glyph_timer", None) is not None]

    def pause(self):
        self._run(self.pilot.pause())
        self._run(self.app.workers.wait_for_complete())
        self._run(self.pilot.pause())
        owners = self._glyph_timer_owners()
        for owner in owners:
            owner._active_glyph_timer.pause()
            owner._active_glyph_frame = ACTIVE_GLYPH_REST_INDEX

    def poll_tick(self):
        self.run(self.app._refresh)
        self.pause()

    def check_upgrade_tick(self):
        self.run(self.app._start_upgrade_check)
        self._run(self.app.workers.wait_for_complete())
        self.pause()

    def check_doctor_tick(self):
        self.run(self.app._start_doctor_check)
        self._run(self.app.workers.wait_for_complete())
        self.pause()

    def pause_for(self, seconds):
        self._run(self.pilot.pause(seconds))
        self.pause()

    def settle_backlog_filter(self):
        self.pause()
        timer = self.app._backlog_filter_timer
        if timer is not None:
            timer.stop()
            self.app._backlog_filter_timer = None
            self.run(self.app._on_backlog_filter_settled)
        self.pause()

    def settle_done_filter(self):
        self.pause()
        timer = self.app._done_filter_timer
        if timer is not None:
            timer.stop()
            self.app._done_filter_timer = None
            self.run(self.app._on_done_filter_settled)
        self.pause()

    def resize(self, width, height):
        self._run(self.pilot.resize_terminal(width, height))
        self.pause()

    def close(self):
        self._run(self._run_test_cm.__aexit__(None, None, None))
        self._loop.close()


def _report_over(store):
    return lambda day_filter: ReportUseCase(store).execute(ReportInput(day_filter))


def launch(container, now=None, upgrade_check=None, size=None, settle=True, doctor_check=None,
           report_compute=None, done_compute=None):
    return TuiSession(
        container, now=now, upgrade_check=upgrade_check, size=size, settle=settle,
        doctor_check=doctor_check, report_compute=report_compute, done_compute=done_compute)


def row_key(session, node_id):
    node = session.store.get_node(node_id)
    return getattr(node, "item", None) or node.id
