from lightcycle.application.pool.backup import BackupResponse
from lightcycle.application.pool.breaker_gate import BreakerGateResponse
from lightcycle.application.pool.cadence_gates import CadenceGatesResponse
from lightcycle.application.pool.hook_completions import HookCompletionsResponse
from lightcycle.application.pool.github_budget import GithubBudgetReading
from lightcycle.application.pool.guidance_sync import GuidanceSyncResponse
from lightcycle.application.pool.lifecycle_cadence import LifecycleCadenceResponse
from lightcycle.application.pool.memory_gate import MemoryGateResponse
from lightcycle.application.pool.monitor_prs import MonitorPrsResponse
from lightcycle.application.pool.callout_dispatch import CalloutDispatchResponse
from lightcycle.application.pool.close_stranded_items import CloseStrandedItemsResponse
from lightcycle.application.pool.release_interrupted_runs import ReleaseInterruptedRunsResponse
from lightcycle.application.pool.reload_config import ReloadConfigResponse
from lightcycle.application.pool.schedule_cadence import ScheduleCadenceResponse
from lightcycle.application.pool.script_stages import ScriptStagesResponse
from lightcycle.domain.pool import Breaker
from lightcycle.domain.pool.spin_ledger import SpinLedger
from lightcycle.ports.git import GitReadError


class NoOpMonitor:
    def execute(self, sleeps=()):
        return MonitorPrsResponse(merged=[])


class NoOpScheduleGate:
    def execute(self, now):
        return ScheduleCadenceResponse()

    def reset(self):
        pass


class NoOpLifecycleGate:
    def execute(self, now):
        return LifecycleCadenceResponse()

    def reset(self):
        pass

    def in_flight(self):
        return []


class NoOpGithubPollGate:
    def settle(self):
        pass

    def execute(self, now):
        return False

    def read_failures(self):
        return ()


class NoOpGithubBudget:
    def reading(self):
        return GithubBudgetReading(False, None, None, None, 0, False)

    def held(self, steps):
        return frozenset()


class NoOpGhCallGate:
    def execute(self):
        return None


class NoOpScriptGate:
    def execute(self, now, sleeps=()):
        return ScriptStagesResponse()

    def reset(self):
        pass

    def in_flight(self):
        return []


class NoOpReleaseGate:
    def execute(self):
        return ReleaseInterruptedRunsResponse()


class NoOpStrandedGate:
    def execute(self):
        return CloseStrandedItemsResponse()


class NoOpCalloutGate:
    def execute(self, now, sleeps=()):
        return CalloutDispatchResponse()


class NoOpBreakerGate:
    def execute(self, now, sleeps=()):
        return BreakerGateResponse(breaker=Breaker())


class NoOpHookCompletions:
    def execute(self, since):
        return HookCompletionsResponse()


class NoOpBackupGate:
    def execute(self, now):
        return BackupResponse()


class NoOpUsageGate:
    def execute(self, now):
        return None


class NoOpMemoryGate:
    def execute(self, pool, probe):
        return MemoryGateResponse(cap=None, pool_share=None)


class NoOpGuidanceGate:
    def execute(self, now):
        return GuidanceSyncResponse()


class NoOpFlowService:
    def clear_cache(self):
        return None


class NoOpWorktrees:
    def has_repo(self, item):
        return False

    def worktree_path(self, node):
        return None


class NoOpGit:
    def is_git_repo(self, path):
        return False

    def has_tracked_changes(self, path):
        return False

    def commit_tracked(self, path, message):
        raise GitReadError("NoOpGit cannot commit: %s" % path)


class NoOpFs:
    def iter_lines(self, log):
        return iter(())

    def log_mtime(self, path):
        return None

    def append_run_log(self, text):
        pass


class NoOpSpinPort:
    def load(self):
        return SpinLedger()

    def update(self, mutate):
        mutate(SpinLedger())


class NoOpStream:
    def saw_session_activity(self, lines):
        return False


class NoOpConfigReload:
    def execute(self):
        return ReloadConfigResponse("unchanged")


class NoOpCadenceGates:
    def execute(self, now):
        return CadenceGatesResponse()

    def reset(self):
        pass


class NoOpAccrualGates:
    def execute(self, now):
        return None
