import os
from dataclasses import dataclass
from typing import Optional

from lightcycle.application.errors import UseCaseError
from lightcycle.application.flow.park_step import ParkInput, ParkStepUseCase
from lightcycle.application.flow.rebase_retries import earlier_rebase_retries
from lightcycle.application.setup.project_registry import ProjectRegistry
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.application.work.gate_hold import GateHold
from lightcycle.application.work.release_holds import ReleaseHolds
from lightcycle.application.work.node_read_surface import node_read_surface
from lightcycle.application.work.step_inputs import StepInputs
from lightcycle.config import ConfigError
from lightcycle.domain.contracts import StepContract
from lightcycle.domain.work import NodeView, State
from lightcycle.domain.work.artifact import provided_path
from lightcycle.domain.workflows.identity import parse_pin
from lightcycle.domain.workflows.lifecycle import declared_config_values, parse_lifecycle
from lightcycle.ports.store import ProjectResolutionError


@dataclass(frozen=True)
class ClaimInput:
    role: str
    item: Optional[str] = None
    stage: Optional[str] = None


_STRUCTURAL_META_KEYS = ("model", "effort", "accepts", "produces", "presents", "detail", "github", "always-run",
                         "review", "sends-back", "config", "principal-output")


@dataclass(frozen=True)
class ClaimResponse:
    view: NodeView
    surface: dict
    workspace: Optional[str] = None
    branch: Optional[str] = None
    pr: Optional[str] = None
    spec_path: Optional[str] = None
    description: Optional[str] = None
    repo_path: Optional[str] = None
    config: Optional[dict] = None
    workflow_config: Optional[dict] = None
    phase: Optional[str] = None
    pin: Optional[str] = None
    step_file: Optional[str] = None
    rebase_retried: Optional[list] = None

    def as_dict(self) -> dict:
        out = dict(self.surface)
        if self.workspace:
            out["workspace"] = self.workspace
        if self.branch:
            out["branch"] = self.branch
        if self.spec_path:
            out["spec_path"] = self.spec_path
        out["description"] = self.description
        if self.repo_path:
            out["repo_path"] = self.repo_path
        if self.config:
            out["config"] = self.config
        out["workflow_config"] = self.workflow_config or {}
        if self.rebase_retried is not None:
            out["rebase_retried"] = self.rebase_retried
        return out


class ClaimStepUseCase:
    def __init__(self, store, flow, worktrees, workers, config, github_budget, stack_layers):
        self._stack_layers = stack_layers
        self._github_budget = github_budget
        self._store = store
        self._flow = flow
        self._worktrees = worktrees
        self._workers = workers
        self._config = config

    def execute(self, input: ClaimInput) -> Optional[ClaimResponse]:
        spawnid = self._config.spawn_id()
        if spawnid:
            sid = self._workers.step_for(spawnid)
            if sid:
                node = self._assigned_inflight(sid, spawnid)
                if node is not None:
                    outputs = ItemOutputs(self._store, self._flow)
                    with outputs.reading():
                        return self._context(node, outputs)
                raise UseCaseError(
                    "spawnid '%s' already claimed step '%s'; refusing a further claim"
                    % (spawnid, sid)
                )
        return self._claim(input.role, item=input.item, stage=input.stage)

    def _assigned_inflight(self, sid, spawnid):
        try:
            node = self._store.get_node(sid)
        except KeyError:
            return None
        if node.state != State.RUNNING or node.claimed_by != spawnid:
            return None
        return node

    def _claim(self, role, item=None, stage=None):
        spawnid = self._config.spawn_id()
        held = set()
        holds = ReleaseHolds(self._store, self._flow)
        if holds.release_pending_items():
            held |= holds.held_ids(self._store.ready_steps())
        if self._github_budget.reading().low:
            held |= set(self._github_budget.held(self._store.ready_steps()))
        held |= GateHold(self._store).held_ids(self._store.ready_steps())
        exclude = tuple(sorted(held))
        t = self._store.claim_ready(
            role, spawnid or role, item=item, stage=stage, exclude=exclude)
        if t is None:
            return None
        outputs = ItemOutputs(self._store, self._flow)
        with outputs.reading():
            return self._claimed(t, role, spawnid, outputs)

    def _claimed(self, t, role, spawnid, outputs):
        selection = self._flow.workflow_for(t)
        try:
            pin = self._flow.resolve_selection(selection) if selection else None
        except ValueError as e:
            decision = "workflow selector could not be resolved: %s" % e
            observation = (
                "step '%s' was claimed for role '%s' but the item's workflow selector %r "
                "could not be resolved" % (t.stage, role, selection)
            )
            ParkStepUseCase(self._store).execute(
                ParkInput(step=t.id, observation=observation, decision=decision)
            )
            return None
        meta = self._meta_for(t.stage, pin)
        missing = StepContract.from_meta(meta).missing_inputs(
            outputs.present_types(t))
        if missing:
            decision = "missing required input(s): %s" % ", ".join(sorted(missing))
            observation = (
                "step '%s' was claimed for role '%s' but the item is missing the input(s) "
                "this step requires before it can start" % (t.stage, role)
            )
            ParkStepUseCase(self._store).execute(
                ParkInput(step=t.id, observation=observation, decision=decision)
            )
            return None
        model = meta.get("model")
        if model:
            self._store.set_model(t.id, model)
        effort = meta.get("effort")
        if effort:
            self._store.set_effort(t.id, str(effort))
        try:
            if spawnid:
                self._workers.set_step(spawnid, t.id)
                self._record_log(spawnid, t.id)
            StepInputs(self._store, self._flow, outputs).freeze(t)
            return self._context(t, outputs, pin, meta)
        except Exception:
            self._store.end_session(t.id, "claim-failed")
            self._store.reclaim(t.id)
            raise

    def _record_log(self, spawnid, step_id):
        for w in reversed(self._workers.workers_state()):
            if w.spawnid == spawnid and w.log:
                self._store.set_log(step_id, w.log)
                return

    def _meta_for(self, stage, pin):
        if pin:
            return self._flow.meta_for_step(stage, pin)
        return self._flow.meta_for_unpinned_step(stage)

    def _workflow_config(self, pin, stage):
        keys = self._flow.load_flow(pin).step_def(stage).config_keys if pin else ()
        if not keys:
            return {}
        parsed = parse_pin(pin) if pin else None
        if parsed is None:
            return {}
        try:
            lifecycle = parse_lifecycle(self._flow.workflow_meta(pin))
            if lifecycle is None or not lifecycle.config_keys():
                return {}
            block = self._config.workflow_config(parsed[0], parsed[1])
        except (ConfigError, ValueError):
            return {}
        return declared_config_values(lifecycle, block, keys)

    def _attach_trusted_authors(self, t):
        phase = self._flow.phase_for(t)
        if phase is None:
            return
        run = self._store.current_run(t.item or t.id, phase)
        if run is None or not run.pr:
            return
        try:
            trusted = self._config.trusted_authors()
        except ConfigError:
            return
        if trusted:
            self._store.replace_artifact(
                t.id, "trusted-authors", "\n".join(sorted(trusted)), internal=True)

    def _workspace_agrees(self, t, ws, branch):
        phase = self._flow.phase_for(t)
        if ws is None or phase is None:
            return True
        run = self._store.current_run(t.item or t.id, phase)
        if run is None:
            return True
        if run.branch == branch and self._worktrees.path_for_run(run) == ws:
            return True
        observation = (
            "step '%s' (phase '%s') was claimed but its workspace '%s' and branch '%s' do not "
            "match run %s of that phase" % (t.stage, phase, ws, branch, run.id)
        )
        decision = (
            "inspect the item's open steps and runs, then correct or re-file the step; "
            "no session was started in the mismatched workspace"
        )
        ParkStepUseCase(self._store).execute(
            ParkInput(step=t.id, observation=observation, decision=decision)
        )
        return False

    def _context(self, t, outputs, pin=None, meta=None):
        if pin is None:
            pin = self._flow.workflow_for(t)
        if meta is None:
            meta = self._meta_for(t.stage, pin)
        self._attach_trusted_authors(t)
        view = self._store.node_view(t.id)
        surface = node_read_surface(
            self._store, self._flow, view, outputs, self._stack_layers)
        ws = self._worktrees.ensure(t)
        branch = self._worktrees.item_branch(t)
        if not self._workspace_agrees(t, ws, branch):
            return None
        spec = provided_path(view.item_artifacts, self._flow.provided_types(t) or frozenset())
        spec_path = None
        if spec:
            self._worktrees.sync_context()
            spec_path = (
                spec if os.path.isabs(spec) else os.path.join(self._worktrees.context_path(), spec)
            )
        item_fields = self._store.item_fields(t.item)
        repo = item_fields.repo
        repo_path = None
        if repo:
            try:
                repo_path = ProjectRegistry(self._store).resolve_path(repo)
            except ProjectResolutionError as e:
                raise UseCaseError(str(e))
        config = {k: v for k, v in meta.items() if k not in _STRUCTURAL_META_KEYS}
        rebase_retried = (
            list(earlier_rebase_retries(self._store, self._flow, t))
            if self._flow.load_flow(pin).rebase_retry(t.stage) is not None else None
        )
        step_file = self._flow.file_for_step(t.stage, pin) if pin else t.stage
        return ClaimResponse(
            view=view, surface=surface, workspace=ws, branch=branch,
            pr=surface.get("pr"), spec_path=spec_path,
            description=item_fields.description,
            repo_path=repo_path, config=config or None,
            workflow_config=self._workflow_config(pin, t.stage),
            phase=surface.get("phase"), pin=pin, step_file=step_file,
            rebase_retried=rebase_retried,
        )
