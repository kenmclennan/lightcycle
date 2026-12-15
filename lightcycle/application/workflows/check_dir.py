import os
from dataclasses import dataclass, field
from typing import List

from lightcycle.frontmatter import split_frontmatter
from lightcycle.domain.work.effort import effort_problem
from lightcycle.application.workflows.bundle_check import (
    check_bundle_references,
    check_prompts,
    check_step_structure_for,
    merge_problems,
)
from lightcycle.application.workflows.prompt_check import (
    EngineFragments,
    PromptSurfaceUnavailable,
    engine_sources,
    prompt_drift_detail,
)
from lightcycle.application.workflows.engine_requirement_check import unmet_requirement_message
from lightcycle.application.workflows.script_tooling import WorkflowScripts
from lightcycle.application.workflows.lifecycle import (
    directory_lifecycle,
    directory_lifecycle_problems,
)
from lightcycle.domain.flow.graph import parse_graph
from lightcycle.domain.workflows.front_matter_keys import SCHEDULE
from lightcycle.domain.workflows.contract import ENGINE_CONTRACT, contract_compatible
from lightcycle.domain.workflows.source import parse_source_manifest
from lightcycle.ports.workflow_source import FetchedBundle, WorkflowSourceError

DIR_ORIGIN = "dir"
DIR_SHA = "local"


class DirWorkflowSource:
    def __init__(self, directory):
        self._directory = directory

    def pinned_bundle(self, origin, sha):
        return self._directory


@dataclass(frozen=True)
class DirCheckResponse:
    names: List[str]
    problems: List[str] = field(default_factory=list)
    reference_problems: dict = field(default_factory=dict)
    lifecycle_problems: dict = field(default_factory=dict)


class CheckWorkflowDirUseCase:
    def __init__(self, bundle_port, fs, engine_version, config):
        self._bundle = bundle_port
        self._engine_version = engine_version
        self._config = config
        self._fs = fs

    def _read(self, path):
        data = self._fs.read_bytes(path)
        return None if data is None else data.decode("utf-8")

    def _read_or_report(self, directory, rel, unreadable):
        try:
            return self._read(os.path.join(directory, *rel.split("/")))
        except UnicodeDecodeError as e:
            unreadable.append("%s: could not decode as UTF-8: %s" % (rel, e))
            return ""

    def _read_bundle(self, directory):
        unreadable = []
        manifest = self._read_or_report(directory, "source.toml", unreadable)
        if manifest is None:
            raise WorkflowSourceError("%s has no source.toml" % directory)
        manifest_readable = not unreadable
        available = self._bundle.workflow_names(directory)
        if not available:
            raise WorkflowSourceError("%s has no workflows/*.md" % directory)
        steps = {
            role: self._read_or_report(directory, "steps/%s.md" % role, unreadable)
            for role in self._bundle.step_roles(directory)
        }
        workflows = {}
        for name in available:
            reported = len(unreadable)
            text = self._read_or_report(directory, "workflows/%s.md" % name, unreadable)
            if len(unreadable) == reported:
                workflows[name] = text
        fragments = {}
        for rel in self._fs.list_files(os.path.join(directory, "fragments")):
            if not rel.endswith(".md") or "/" in rel:
                continue
            fragments[rel[: -len(".md")]] = self._read_or_report(
                directory, "fragments/%s" % rel, unreadable)
        bundle = FetchedBundle(
            manifest=manifest if manifest_readable else None, sha=DIR_SHA, steps=steps,
            workflows=workflows, fragments=fragments)
        return bundle, available, sorted(unreadable)

    @staticmethod
    def _bound_outcomes(bundle, role):
        outcomes = set()
        for text in bundle.workflows.values():
            try:
                graph = parse_graph(text or "")
            except ValueError:
                continue
            for stage, routes in graph.edges.items():
                if graph.file_for(stage) == role:
                    outcomes.update(routes)
        return outcomes

    def _outcome_marker_problems(self, bundle, manifest):
        problems = []
        for role in sorted(bundle.steps):
            step_meta, _ = split_frontmatter(bundle.steps[role] or "")
            for key in ("review", "sends-back"):
                if key not in step_meta:
                    continue
                declared = [
                    o.strip() for o in str(step_meta[key] or "").split(",") if o.strip()]
                if not declared:
                    problems.append("step %s declares an empty %s:" % (role, key))
                known = self._bound_outcomes(bundle, role)
                for outcome in declared:
                    if outcome not in known:
                        problems.append(
                            "step %s declares %s: %s, which is not an outcome in an edges: "
                            "line of any stage bound to it" % (role, key, outcome))
                if manifest.requires_engine is None:
                    problems.append(
                        "step %s declares %s: but source.toml has no requires-engine; "
                        "older engines would ignore it" % (role, key))
        return problems

    def execute(self, directory, name) -> DirCheckResponse:
        if name is not None and ("/" in name or "@" in name):
            raise WorkflowSourceError(
                "with --dir the workflow is a bare name like 'spec-driven', not %r" % name)
        bundle, available, unreadable = self._read_bundle(directory)
        if name is not None and name not in available:
            raise WorkflowSourceError(
                "workflow %r not found in %s/workflows" % (name, directory))
        if bundle.manifest is None:
            return DirCheckResponse(names=[], problems=unreadable)
        names = [n for n in sorted(bundle.workflows) if name is None or n == name]
        try:
            manifest = parse_source_manifest(bundle.manifest)
        except ValueError as e:
            raise WorkflowSourceError(str(e))
        problems = list(unreadable)
        if not contract_compatible(manifest.contract):
            problems.append(
                "source targets contract %d, engine provides %d"
                % (manifest.contract, ENGINE_CONTRACT))
        if (manifest.requires_engine is not None
                and not manifest.requires_engine.satisfied_by(self._engine_version)):
            problems.append(
                unmet_requirement_message(manifest.requires_engine, self._engine_version))
        if manifest.requires_engine is None:
            for wf_name in sorted(bundle.workflows):
                meta, _ = split_frontmatter(bundle.workflows[wf_name] or "")
                if isinstance(meta.get(SCHEDULE), dict) and meta[SCHEDULE]:
                    problems.append(
                        "workflow %s declares schedule: but source.toml has no requires-engine; "
                        "older engines would ignore it" % wf_name)
        for role in sorted(bundle.steps):
            step_meta, _ = split_frontmatter(bundle.steps[role] or "")
            if "github" in step_meta:
                if str(step_meta["github"]).strip() != "heavy":
                    problems.append(
                        "step %s declares github: %r; the only accepted value is heavy"
                        % (role, step_meta["github"]))
                if manifest.requires_engine is None:
                    problems.append(
                        "step %s declares github: but source.toml has no requires-engine; "
                        "older engines would ignore it" % role)
            if "config" in step_meta and manifest.requires_engine is None:
                problems.append(
                    "step %s declares config: but source.toml has no requires-engine; "
                    "older engines would ignore it" % role)
            if "always-run" in step_meta:
                if str(step_meta["always-run"]).strip().lower() != "true":
                    problems.append(
                        "step %s declares always-run: %r; the only accepted value is true"
                        % (role, step_meta["always-run"]))
                if manifest.requires_engine is None:
                    problems.append(
                        "step %s declares always-run: but source.toml has no requires-engine; "
                        "older engines would ignore it" % role)
            if "effort" in step_meta:
                found_effort = effort_problem(step_meta["effort"])
                if found_effort is not None:
                    problems.append("step %s declares effort: %r; %s" % (role, step_meta["effort"], found_effort))
                if "model" not in step_meta:
                    problems.append(
                        "step %s declares effort: but has no model: (only an agent step runs claude)" % role)
                if manifest.requires_engine is None:
                    problems.append(
                        "step %s declares effort: but source.toml has no requires-engine; "
                        "older engines would ignore it" % role)
            if "principal-output" in step_meta and manifest.requires_engine is None:
                problems.append(
                    "step %s declares principal-output: but source.toml has no requires-engine; "
                    "older engines would ignore it" % role)
        problems.extend(self._outcome_marker_problems(bundle, manifest))
        try:
            fragments = EngineFragments(self._fs).read()
            detail = prompt_drift_detail(
                merge_problems(
                    check_prompts(bundle, fragments, *engine_sources()),
                    check_step_structure_for(bundle, fragments),
                )
            )
        except PromptSurfaceUnavailable as e:
            detail = "could not determine the engine's prompt-check surface: %s" % e
        if detail:
            problems.append(detail)
        lifecycle_found = {}
        scripts = WorkflowScripts(self._bundle, self._fs, self._config)
        for wf_name in names:
            found = directory_lifecycle_problems(self._bundle, self._fs, directory, wf_name)
            found = found + scripts.problems(directory, wf_name, reported=problems)
            if manifest.requires_engine is None and scripts.uses_scripts(directory, wf_name):
                found = found + [
                    "workflow %s declares script stages or a script guard but source.toml has "
                    "no requires-engine; older engines would ignore them" % wf_name]
            declared, _ = directory_lifecycle(self._bundle, directory, wf_name)
            if declared is not None and manifest.requires_engine is None:
                found = found + [
                    "workflow %s declares lifecycle: but source.toml has no requires-engine; "
                    "older engines would ignore it" % wf_name]
            if found:
                lifecycle_found[wf_name] = found
        references = {
            n: msgs for n, msgs in check_bundle_references(bundle).items() if n in names
        }
        return DirCheckResponse(
            names=names, problems=problems, reference_problems=references,
            lifecycle_problems=lifecycle_found)
