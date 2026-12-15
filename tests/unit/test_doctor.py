from tests.support.fake_github_budget import FakeGithubBudget
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from lightcycle.domain.work.callout_response import CalloutError
from tests.support.fake_callout_preflight import FakeCalloutPreflight
from tests.support.fake_phase_health_status import FakePhaseHealthStatus
from lightcycle.application.inspect import DoctorInput, DoctorUseCase
from lightcycle.config import _SEED_KEYS, Config
from lightcycle.domain.pool import ConfigReloadState
from lightcycle.ports.workflow_bundle import StepPrompt
from lightcycle.ports.workflow_source import OriginRegistration, RemoteProbe
from tests.support.fake_fs import FakeFs
from tests.support.fake_git import FakeGit
from tests.support.fake_machine import FakeMachine
from lightcycle.domain.health.doctor_summary import doctor_summary
from tests.support.fake_store import FakeStore
from tests.support.tui_harness import FakeConfigReloadStatus, FakeGuidanceSyncStatus, FakeLock


def _cfg(**filevals):
    p = os.path.join(tempfile.mkdtemp(), "config")
    Path(p).write_text("".join("%s: %s\n" % (k.replace("_", "-"), v) for k, v in filevals.items()))
    return Config(environ={"LC_CONFIG": p})


_ALL_KEYS = {k.replace("-", "_"): v for k, v in _SEED_KEYS}
_ALL_KEYS.update(
    projects="/p",
    default_origin="acme",
    workflows_remote="git@y",
    backups_dir="/b",
    trusted_authors="operator",
)


class FakeWorkflowSource:
    def __init__(self):
        self.materialized = {}
        self.manifests = {}
        self.currents = {}
        self.registries = {}
        self.failures = {}
        self.remotes = {}
        self.probe_calls = []

    def add_bundle(self, origin, sha, contract, current=False, requires=None):
        self.materialized.setdefault(origin, []).append(sha)
        extra = "" if requires is None else 'requires-engine = "%s"\n' % requires
        self.manifests[(origin, sha)] = 'name = "%s"\ncontract = %d\n%s' % (origin, contract, extra)
        if current:
            self.currents[origin] = sha

    def register_origin(self, name, url=None, ref="", current=None):
        self.registries[name] = OriginRegistration(url=url or name, ref=ref, current=current)

    def fail_resolve(self, name, reason):
        self.failures[self.registries[name].url] = reason

    def has_version(self, origin, sha):
        return sha in self.materialized.get(origin, [])

    def workflow_names(self, origin, sha):
        return []

    def pinned_bundle(self, origin, sha):
        return (origin, sha)

    def read_manifest(self, bundle):
        return self.manifests[bundle]

    def current_sha(self, origin):
        return self.currents.get(origin)

    def list_origins(self):
        return sorted(self.registries)

    def read_registry(self, name):
        return self.registries.get(name)

    def probe_remote(self, url, ref):
        self.probe_calls.append(url)
        if url in self.failures:
            return RemoteProbe(reason=self.failures[url])
        return RemoteProbe(sha=self.remotes.get(url))


class FakeWorkflowBundle:
    def __init__(self, bodies=None, errors=None, texts=None):
        self.texts = texts or {}
        self.bodies = bodies or {}
        self.errors = errors or {}
        self.parsed_roots = []

    def step_roles(self, root):
        return sorted(self.bodies.get(root, {}))

    def workflow_text(self, name, root):
        return self.texts.get((root, name))

    def parse_step(self, role, root):
        self.parsed_roots.append(root)
        if role in self.errors:
            raise ValueError(self.errors[role])
        roots = root if isinstance(root, list) else [root]
        body = next(
            (self.bodies[r][role] for r in roots if role in self.bodies.get(r, {})), None)
        return None if body is None else StepPrompt(meta={}, body=body)


class _Worktrees:
    def __init__(self, paths=None):
        self._paths = paths or {}

    def worktree_path(self, node):
        return self._paths[node.item]


def _uc(store, source, config, bundle):
    return DoctorUseCase(
        store, source, config, bundle, FakeFs(), FakeMachine(), _Worktrees(),
        FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)


class TestAllKeysCoversEverySeedKey(unittest.TestCase):
    def test_all_keys_covers_every_seed_key(self):
        self.assertEqual(set(_ALL_KEYS), {k.replace("-", "_") for k, _ in _SEED_KEYS})


class TestDoctorEngineRequirement(unittest.TestCase):
    def _report(self, requires, version="0.6.319"):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True, requires=requires)
        source.register_origin("acme", current="sha1")
        config = _cfg(**_ALL_KEYS)
        config.version = lambda: version
        return _uc(FakeStore(), source, config, FakeWorkflowBundle()).execute(DoctorInput())

    def test_unmet_requirement_lands_in_contract(self):
        report = self._report(">=0.7.0")
        messages = [p.message for p in report.problems["contract"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("acme", messages[0])
        self.assertIn("sha1", messages[0])
        self.assertIn(">=0.7.0", messages[0])
        self.assertIn("0.6.319", messages[0])

    def test_malformed_requirement_lands_in_contract(self):
        report = self._report(">=0.7")
        self.assertEqual(len(report.problems["contract"]), 1)
        self.assertIn("requires-engine", report.problems["contract"][0].message)

    def test_met_and_absent_requirements_report_nothing(self):
        for requires in (">=0.6.0", None):
            self.assertEqual(self._report(requires).problems["contract"], [])


_FORK_GRAPH = """entry: draft

edges:
  draft  done  build
  build  done  gate
  gate   changes  build
  gate   merged

hooks:
  pr_feedback  gate  handle-feedback
"""


class _GraphFlow:
    def __init__(self, text):
        from lightcycle.domain.flow.graph import parse_graph
        self._graph = parse_graph(text)

    def graph_for(self, node):
        return self._graph


class TestDoctorFork(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.item = self.store.create_item("x", "d", shortcode="OWN")

    def _problems(self, text=_FORK_GRAPH):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        uc = _uc(self.store, source, _cfg(**_ALL_KEYS), FakeWorkflowBundle())
        uc._flow = _GraphFlow(text)
        return [p for p in uc.execute(DoctorInput()).problems["store"] if p.kind == "step-fork"]

    def _step(self, stage):
        return self.store.create_step(stage=stage, role="agent", item=self.item)

    def test_two_open_main_path_steps_report_a_fork_naming_item_and_steps(self):
        a, b = self._step("build"), self._step("gate")
        (p,) = self._problems()
        self.assertEqual(p.node_id, self.item)
        self.assertIn(a, p.message)
        self.assertIn(b, p.message)
        self.assertIn("lc rm", p.fix)

    def test_two_steps_at_the_same_stage_report_a_fork(self):
        self._step("build")
        self._step("build")
        self.assertEqual(len(self._problems()), 1)

    def test_one_open_step_reports_none(self):
        self._step("build")
        self.assertEqual(self._problems(), [])

    def test_an_open_gate_beside_a_feedback_step_is_not_a_fork(self):
        self._step("gate")
        self._step("handle-feedback")
        self.assertEqual(self._problems(), [])

    def test_one_open_step_beside_a_done_step_is_not_a_fork(self):
        done = self._step("build")
        self.store.claim_ready("agent", "w1")
        self.store.complete_step_atomic(done, "done", "w1", None)
        self._step("gate")
        self.assertEqual(self._problems(), [])

    def test_open_steps_in_different_phases_are_not_a_fork(self):
        text = _FORK_GRAPH + "\nphase:\n  draft  one\n  build  one\n  gate  two\n"
        self._step("build")
        self._step("gate")
        self.assertEqual(self._problems(text), [])


class TestMainPathOfCommittedWorkflow(unittest.TestCase):
    def test_main_path_has_the_code_stages_and_no_feedback_stage(self):
        from lightcycle.domain.flow.graph import parse_graph
        from lightcycle.domain.health.fork import main_path_stages
        text = Path("tests/support/library/workflows/spec-driven.md").read_text()
        stages = main_path_stages(parse_graph(text))
        for stage in ("write-code", "code-open-pr", "watch-ci", "review-code"):
            self.assertIn(stage, stages)
        self.assertFalse([s for s in stages if "handle-feedback" in s])


class TestDoctorUseCase(unittest.TestCase):
    def test_clean_store_and_healthy_config_reports_healthy(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertTrue(report.healthy())
        for problems in report.problems.values():
            self.assertEqual(problems, [])

    def test_login_on_ignored_authors_and_trusted_or_review_bots_warns_casefolded(self):
        keys = dict(_ALL_KEYS, trusted_authors="Operator Copilot", review_bots="Copilot",
                    ignored_authors="operator COPILOT clean-bot")
        report = _uc(FakeStore(), FakeWorkflowSource(), _cfg(**keys), FakeWorkflowBundle()).execute(
            DoctorInput())
        messages = [p.message for p in report.problems["config"] if "ignored-authors" in p.message]
        self.assertEqual(len(messages), 2)
        self.assertTrue(any("'operator'" in m and "trusted-authors" in m for m in messages))
        self.assertTrue(any(
            "'copilot'" in m and "trusted-authors and review-bots" in m for m in messages))

    def test_ignored_authors_disjoint_from_trusted_and_review_bots_does_not_warn(self):
        keys = dict(_ALL_KEYS, ignored_authors="clean-bot")
        report = _uc(FakeStore(), FakeWorkflowSource(), _cfg(**keys), FakeWorkflowBundle()).execute(
            DoctorInput())
        self.assertEqual(report.problems["config"], [])

    def test_pin_missing_on_disk_reports_pins_problem_and_skips_contract(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha-gone")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertEqual(len(report.problems["pins"]), 1)
        self.assertIn(item, report.problems["pins"][0].node_id)
        self.assertEqual(report.problems["contract"], [])

    def test_resolvable_pin_with_mismatched_contract_reports_contract_problem(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 99)
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertEqual(report.problems["pins"], [])
        self.assertEqual(len(report.problems["contract"]), 1)
        problem = report.problems["contract"][0]
        self.assertIn("99", problem.message)
        self.assertIn("1", problem.message)

    def test_pin_differs_from_current_but_bodies_identical_reports_no_pins_problem(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "same body"},
            ("acme", "sha2"): {"write-code": "same body"},
        })
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(report.problems["pins"], [])

    def test_pin_differs_from_current_with_differing_step_body_reports_pins_problem(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "old body"},
            ("acme", "sha2"): {"write-code": "new body"},
        })
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(len(report.problems["pins"]), 1)
        problem = report.problems["pins"][0]
        self.assertEqual(problem.node_id, item)
        self.assertIn("acme/build@sha1", problem.message)
        self.assertIn("acme/build@sha2", problem.message)
        self.assertIn("write-code", problem.message)

    def _drifted_item(self, stage, changed_role):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        step = store.create_step(stage=stage, role="agent", item=item)
        store.update_state(step, "queued")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        old = {"write": "w", "review": "r"}
        new = dict(old)
        new[changed_role] = "changed"
        graph = "entry: write\nedges:\n  write done review\n"
        bundle = FakeWorkflowBundle(
            {("acme", "sha1"): old, ("acme", "sha2"): new},
            texts={(("acme", "sha1"), "build"): graph, (("acme", "sha2"), "build"): graph})
        return _uc(store, source, _cfg(**_ALL_KEYS), bundle).execute(DoctorInput())

    def test_changed_step_only_behind_the_item_is_no_pins_problem_and_stays_healthy(self):
        report = self._drifted_item("review", "write")
        self.assertEqual(report.problems["pins"], [])
        self.assertTrue(not any(report.problems["pins"]))

    def test_changed_step_ahead_of_the_item_is_still_reported_with_only_that_step(self):
        report = self._drifted_item("write", "review")
        self.assertEqual(len(report.problems["pins"]), 1)
        self.assertIn("changed steps: review", report.problems["pins"][0].message)

    def test_step_role_present_in_one_bundle_absent_in_other_counts_as_changed(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "body"},
            ("acme", "sha2"): {"write-code": "body", "review-code": "new step"},
        })
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(len(report.problems["pins"]), 1)
        self.assertIn("review-code", report.problems["pins"][0].message)

    def test_drift_check_parses_steps_with_the_engine_fragments_root(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "body"},
            ("acme", "sha2"): {"write-code": "body"},
        })
        config = _cfg(**_ALL_KEYS)
        _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertTrue(bundle.parsed_roots)
        for roots in bundle.parsed_roots:
            self.assertEqual(roots[-1], config.prompts_root())

    def test_unparseable_step_reports_pins_problem_instead_of_raising(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle(
            {("acme", "sha1"): {"write-code": "body"}, ("acme", "sha2"): {"write-code": "body"}},
            errors={"write-code": "fragment 'plain-language' included by steps/write-code.md not found"},
        )
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertEqual(len(report.problems["pins"]), 1)
        problem = report.problems["pins"][0]
        self.assertEqual(problem.node_id, item)
        self.assertIn("plain-language", problem.message)

    def test_current_sha_none_reports_no_drift_problem(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        bundle = FakeWorkflowBundle({("acme", "sha1"): {"write-code": "body"}})
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(report.problems["pins"], [])

    def test_current_sha_not_on_disk_reports_no_drift_problem(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.currents["acme"] = "sha-pruned"
        bundle = FakeWorkflowBundle({("acme", "sha1"): {"write-code": "body"}})
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(report.problems["pins"], [])

    def test_contract_incompatible_and_content_drifted_produce_both_problems(self):
        store = FakeStore()
        item = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(item, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 99)
        source.add_bundle("acme", "sha2", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "old body"},
            ("acme", "sha2"): {"write-code": "new body"},
        })
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(len(report.problems["contract"]), 1)
        self.assertEqual(len(report.problems["pins"]), 1)

    def test_drift_check_is_per_item_not_per_origin_pair(self):
        store = FakeStore()
        drifted = store.create_item("item", "a description", workflow="acme/build@sha1")
        store.update_state(drifted, "in_progress")
        clean = store.create_item("item", "another description", workflow="acme/build@sha2")
        store.update_state(clean, "in_progress")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1)
        source.add_bundle("acme", "sha2", 1)
        source.add_bundle("acme", "sha3", 1, current=True)
        bundle = FakeWorkflowBundle({
            ("acme", "sha1"): {"write-code": "old body"},
            ("acme", "sha2"): {"write-code": "same body"},
            ("acme", "sha3"): {"write-code": "same body"},
        })
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, bundle).execute(DoctorInput())
        self.assertEqual(len(report.problems["pins"]), 1)
        self.assertEqual(report.problems["pins"][0].node_id, drifted)

    def test_default_origin_set_but_unpulled_reports_origin_problem(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertEqual(len(report.problems["workflows"]), 1)
        self.assertIn("acme", report.problems["workflows"][0].message)

    def test_registered_origin_with_resolvable_ref_reports_no_origin_problem(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref="main")
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(report.problems["workflows"], [])

    def _behind_report(self, ref, current, remote):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref=ref, current=current)
        if remote is not None:
            source.remotes["acme"] = remote
        report = _uc(FakeStore(), source, _cfg(**_ALL_KEYS), FakeWorkflowBundle()).execute(DoctorInput())
        return source, report

    def test_origin_behind_its_ref_is_an_update_with_upgrade_fix_and_no_problem(self):
        source, report = self._behind_report("main", "a" * 40, "b" * 40)
        self.assertEqual(report.problems["workflows"], [])
        self.assertTrue(report.healthy())
        (update,) = report.updates
        self.assertEqual(update.kind, "origin-behind")
        self.assertEqual(update.fix, "lc workflow upgrade acme")
        self.assertIn("a" * 12, update.message)
        self.assertIn("b" * 12, update.message)
        self.assertEqual(source.probe_calls, ["acme"])

    def test_origin_at_remote_sha_reports_nothing(self):
        source, report = self._behind_report("main", "a" * 40, "a" * 40)
        self.assertEqual(report.updates, [])
        self.assertEqual(report.problems["workflows"], [])

    def test_origin_without_ref_is_never_behind(self):
        source, report = self._behind_report("", "a" * 40, "b" * 40)
        self.assertEqual(report.updates, [])
        self.assertEqual(report.problems["workflows"], [])

    def test_probe_with_no_sha_and_no_reason_is_not_behind(self):
        source, report = self._behind_report("main", "a" * 40, None)
        self.assertEqual(report.updates, [])
        self.assertEqual(report.problems["workflows"], [])

    def test_unreachable_origin_is_not_also_reported_behind(self):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref="main", current="a" * 40)
        source.remotes["acme"] = "b" * 40
        source.fail_resolve("acme", "acme is not reachable right now")
        report = _uc(FakeStore(), source, _cfg(**_ALL_KEYS), FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual([p.message for p in report.problems["workflows"]], ["acme: acme is not reachable right now"])
        self.assertIsNone(report.problems["workflows"][0].kind)

    def test_origin_without_a_registry_reports_a_problem_and_is_not_probed(self):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.registries["bare"] = None
        report = _uc(FakeStore(), source, _cfg(**_ALL_KEYS), FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual([p.message for p in report.problems["workflows"]], ["bare: origin has no registry"])
        self.assertEqual(source.probe_calls, [])

    def test_registered_origin_with_deleted_ref_reports_origin_problem(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref="gone-branch")
        source.fail_resolve("acme", "ref 'gone-branch' no longer resolves against acme")
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(len(report.problems["workflows"]), 1)
        problem = report.problems["workflows"][0]
        self.assertIn("acme", problem.message)
        self.assertIn("gone-branch", problem.message)

    def test_registered_origin_unreachable_reports_distinguishable_message(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref="main")
        source.fail_resolve("acme", "acme is not reachable right now")
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(len(report.problems["workflows"]), 1)
        message = report.problems["workflows"][0].message
        self.assertIn("not reachable", message)
        self.assertNotIn("no longer resolves", message)

    def test_only_the_failing_origin_among_two_is_reported(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        source.register_origin("acme", ref="main")
        source.register_origin("other", ref="gone-branch")
        source.fail_resolve("other", "ref 'gone-branch' no longer resolves against other")
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(len(report.problems["workflows"]), 1)
        self.assertIn("other", report.problems["workflows"][0].message)

    def test_unpulled_default_origin_and_separate_resolvable_registered_origin_coexist(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.register_origin("other", ref="main")
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(len(report.problems["workflows"]), 1)
        self.assertIn("acme", report.problems["workflows"][0].message)

    def test_default_origin_missing_from_config_reports_no_origin_problem(self):
        keys = dict(_ALL_KEYS)
        del keys["default_origin"]
        store = FakeStore()
        source = FakeWorkflowSource()
        config = _cfg(**keys)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(report.problems["workflows"], [])
        self.assertTrue(any("default-origin" in p.message for p in report.problems["config"]))

    def test_missing_required_config_key_reports_config_problem(self):
        keys = dict(_ALL_KEYS)
        del keys["max_agents"]
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**keys)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertTrue(any("max-agents" in p.message for p in report.problems["config"]))

    def test_obsolete_config_key_reports_config_problem(self):
        keys = dict(_ALL_KEYS)
        keys["retro_interval_items"] = "5"
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**keys)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        found = [p for p in report.problems["config"] if "retro-interval-items" in p.message]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].kind, "config-key-obsolete")
        self.assertEqual(
            found[0].fix,
            'delete the "retro-interval-items:" line with lc config --edit; '
            'this version does not read it')

    def test_all_seed_keys_reports_no_obsolete_key_problems(self):
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**_ALL_KEYS)
        self.assertEqual(config.obsolete_config_keys(), ())
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertEqual(report.problems["config"], [])

    def test_blank_required_key_reports_config_problem_distinct_from_missing_and_obsolete(self):
        keys = dict(_ALL_KEYS)
        keys["workflows_remote"] = ""
        store = FakeStore()
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**keys)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        problems = report.problems["config"]
        self.assertEqual(len(problems), 1)
        self.assertIn("workflows-remote", problems[0].message)
        self.assertIn("blank", problems[0].message)
        self.assertEqual(problems[0].kind, "config-key-blank")
        self.assertIn("lc config --edit", problems[0].fix)

    def _blank_problem(self, **blank):
        keys = dict(_ALL_KEYS)
        keys.update(blank)
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        report = _uc(FakeStore(), source, _cfg(**keys), FakeWorkflowBundle()).execute(DoctorInput())
        (problem,) = report.problems["config"]
        return problem

    def test_blank_trusted_authors_fix_names_what_it_does(self):
        problem = self._blank_problem(trusted_authors="")
        self.assertEqual(problem.kind, "config-key-blank")
        self.assertIn("PR comments", problem.fix)
        self.assertIn("trusted-authors: <github-login>", problem.fix)

    def test_blank_workflows_remote_has_its_own_fix(self):
        problem = self._blank_problem(workflows_remote="")
        self.assertIn("workflows-remote: <git url>", problem.fix)
        self.assertNotIn("PR comments", problem.fix)

    def test_blank_unlisted_key_gets_the_generic_fix(self):
        problem = self._blank_problem(backups_dir="")
        self.assertEqual(problem.fix, "set it with `lc config --edit`")

    def test_store_integrity_violation_surfaces_under_store(self):
        store = FakeStore()
        item = store.create_step(item="missing-parent")
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**_ALL_KEYS)
        report = _uc(store, source, config, FakeWorkflowBundle()).execute(DoctorInput())
        self.assertFalse(report.healthy())
        self.assertEqual(len(report.problems["store"]), 1)
        self.assertEqual(report.problems["store"][0].node_id, item)


class TestDoctorGithubBudget(unittest.TestCase):
    def _report(self, budget):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        return DoctorUseCase(
            FakeStore(), source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), FakeFs(), FakeMachine(),
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(),
            FakeLock(running=False), budget, lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0).execute(DoctorInput())

    def test_a_known_budget_above_the_reserve_is_ok_with_the_figures(self):
        report = self._report(FakeGithubBudget(remaining=4261, limit=5000, reset=1792503970))

        self.assertEqual(report.problems["github"], [])
        self.assertTrue(report.notes["github"].startswith("ok - 4261/5000 remaining, resets at "))

    def test_a_low_budget_is_one_problem_naming_the_figures(self):
        report = self._report(FakeGithubBudget(low=True, remaining=300, limit=5000, reset=1792503970))

        messages = [p.message for p in report.problems["github"]]
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("github budget low: 300 of 5000 remaining, resets at "))
        self.assertIn("github-heavy steps are not being claimed", messages[0])
        self.assertFalse(report.healthy())

    def test_no_reading_adds_nothing(self):
        report = self._report(FakeGithubBudget())

        self.assertEqual(report.problems["github"], [])
        self.assertEqual(report.notes, {})
        self.assertTrue(report.healthy())


class TestDoctorPrFeedbackConditions(unittest.TestCase):
    def _report(self, store):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        return DoctorUseCase(
            store, source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), FakeFs(), FakeMachine(),
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(),
            FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0).execute(DoctorInput())

    def _gate(self, store):
        item = store.create_item("feature", "d")
        step = store.create_step(stage="ready-merge", role="human", item=item)
        store.note_condition(step, "pr-feedback: not watching p - the poll has not read reviews yet")
        store.note_condition(step, "pr-feedback: not watching p - the poll has not read reviews yet")
        return item, step

    def test_an_open_step_with_the_line_yields_one_github_problem(self):
        store = FakeStore()
        item, step = self._gate(store)

        problems = self._report(store).problems["github"]

        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0].kind, "pr-feedback-unwatched")
        self.assertEqual(
            problems[0].message,
            "pr-feedback: not watching p - the poll has not read reviews yet")
        self.assertEqual(problems[0].node_id, item)
        self.assertNotIn("(x", problems[0].message)
        self.assertIn("run.log", problems[0].fix)

    def test_a_done_step_with_the_line_yields_none(self):
        store = FakeStore()
        item, step = self._gate(store)
        store.complete_node(step, "done")

        self.assertEqual(self._report(store).problems["github"], [])

    def test_the_summary_is_unchanged_by_the_problem(self):
        store = FakeStore()
        self._gate(store)

        report = self._report(store)

        self.assertEqual(doctor_summary(report.problems), "")


class TestDoctorOrphans(unittest.TestCase):
    def _report(self, store, fs, machine, worktrees, sleep=None):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        config = _cfg(**_ALL_KEYS)
        return DoctorUseCase(
            store, source, config, FakeWorkflowBundle(), fs, machine, worktrees,
            FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(),
            sleep if sleep is not None else (lambda seconds: None), FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0).execute(DoctorInput())

    def test_worktree_matching_a_claimed_items_path_reports_no_problem(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        item = store.create_item("item", "a description")
        step = store.create_step(item=item, role="agent")
        store.update_state(step, "in_progress")
        path = "/repo/.worktrees/%s-code" % item
        fs = FakeFs(dirs={"/repo/.worktrees": ["%s-code" % item]})
        report = self._report(store, fs, FakeMachine(), _Worktrees({item: path}))
        self.assertEqual(report.problems["orphans"], [])

    def test_two_claimed_steps_in_different_phases_expect_two_distinct_paths(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        item = store.create_item("item", "a description")
        code = store.create_step(stage="write-code", item=item, role="agent")
        spec = store.create_step(stage="spec-handle-feedback", item=item, role="agent")
        store.update_state(code, "in_progress")
        store.update_state(spec, "in_progress")
        code_path = "/repo/.worktrees/%s-code" % item
        spec_path = "/repo/.worktrees/%s-spec" % item

        class _ByStage:
            def worktree_path(self, node):
                return {"write-code": code_path, "spec-handle-feedback": spec_path}[node.stage]

        fs = FakeFs(dirs={"/repo/.worktrees": ["%s-code" % item, "%s-spec" % item]})
        machine = FakeMachine(cwd_pids={code_path: [1], spec_path: [2]})
        report = self._report(store, fs, machine, _ByStage())
        self.assertEqual(report.problems["orphans"], [])

    def test_unmatched_worktree_with_live_pids_reports_one_problem_naming_path_and_pids(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": ["stray-item-code"]})
        machine = FakeMachine(cwd_pids={"/repo/.worktrees/stray-item-code": [111, 222]})
        report = self._report(store, fs, machine, _Worktrees())
        self.assertEqual(len(report.problems["orphans"]), 1)
        problem = report.problems["orphans"][0]
        self.assertIn("/repo/.worktrees/stray-item-code", problem.message)
        self.assertIn("111", problem.message)
        self.assertIn("222", problem.message)

    def _clock(self, advance):
        ticks = iter([0.0, advance])
        return lambda: next(ticks, advance)

    def _stray(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": ["stray-item-code"]})
        machine = FakeMachine(cwd_pids={"/repo/.worktrees/stray-item-code": [111]})
        return store, fs, machine

    def _timed_report(self, advance):
        store, fs, machine = self._stray()
        slept = []
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        DoctorUseCase(
            store, source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), fs, machine, _Worktrees(),
            FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(), FakeLock(running=False),
            FakeGithubBudget(), slept.append, FakeCalloutPreflight(), FakePhaseHealthStatus(),
            self._clock(advance)).execute(DoctorInput())
        return slept

    def test_orphan_pause_is_the_remainder_after_the_other_checks(self):
        self.assertEqual(self._timed_report(1.5), [0.5])
        self.assertEqual(self._timed_report(3.0), [0])

    def test_unmatched_worktree_with_no_live_pids_reports_no_problem(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": ["idle-item-code"]})
        report = self._report(store, fs, FakeMachine(), _Worktrees())
        self.assertEqual(report.problems["orphans"], [])

    def test_process_in_a_deleted_worktree_reports_one_problem_naming_path_and_pids(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": []})
        machine = FakeMachine(cwd_pids={
            "/repo/.worktrees/LC-9-change": [41],
            "/repo/.worktrees/LC-9-change/src": [42, 43],
        })
        report = self._report(store, fs, machine, _Worktrees())
        self.assertEqual(len(report.problems["orphans"]), 1)
        message = report.problems["orphans"][0].message
        self.assertIn("/repo/.worktrees/LC-9-change", message)
        for pid in ("41", "42", "43"):
            self.assertIn(pid, message)

    def test_process_in_an_expected_live_worktree_is_not_reported_as_deleted(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        item = store.create_item("item", "a description")
        step = store.create_step(item=item, role="agent")
        store.update_state(step, "in_progress")
        path = "/repo/.worktrees/%s-code" % item
        fs = FakeFs(dirs={"/repo/.worktrees": ["%s-code" % item]})
        machine = FakeMachine(cwd_pids={path: [7], path + "/src": [8]})
        report = self._report(store, fs, machine, _Worktrees({item: path}))
        self.assertEqual(report.problems["orphans"], [])

    def test_process_in_an_existing_unexpected_worktree_is_reported_once(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": ["stray"]})
        machine = FakeMachine(cwd_pids={"/repo/.worktrees/stray": [5]})
        report = self._report(store, fs, machine, _Worktrees())
        self.assertEqual(len(report.problems["orphans"]), 1)

    def test_worktree_created_after_the_listing_is_not_reported_as_deleted(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")

        class _ListsStale(FakeFs):
            def list_dir(self, path):
                return []

        fs = _ListsStale(dirs={"/repo/.worktrees": ["AUD-170"], "/repo/.worktrees/AUD-170": []})
        machine = FakeMachine(cwd_pids={"/repo/.worktrees/AUD-170": [9]})
        report = self._report(store, fs, machine, _Worktrees())
        self.assertEqual(report.problems["orphans"], [])

    def test_claimed_step_worktree_missing_from_the_listing_is_not_reported_as_deleted(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        item = store.create_item("item", "a description")
        step = store.create_step(item=item, role="agent")
        store.update_state(step, "in_progress")
        path = "/repo/.worktrees/%s-code" % item
        fs = FakeFs(dirs={"/repo/.worktrees": []})
        machine = FakeMachine(cwd_pids={path: [7]})
        report = self._report(store, fs, machine, _Worktrees({item: path}))
        self.assertEqual(report.problems["orphans"], [])

    def test_orphans_check_reads_the_machine_cwd_table_once(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        fs = FakeFs(dirs={"/repo/.worktrees": ["a", "b", "c"]})

        class _Counting(FakeMachine):
            calls = 0

            def cwd_pids_under_roots(self, roots):
                type(self).calls += 1
                return super().cwd_pids_under_roots(roots)

        self._report(store, fs, _Counting(), _Worktrees())
        self.assertEqual(_Counting.calls, 1)

    def _stray_store(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        return store

    def test_a_candidate_gone_on_the_second_sample_reports_nothing_after_one_wait(self):
        waits = []
        fs = FakeFs(dirs={"/repo/.worktrees": ["stray"]})
        machine = FakeMachine(cwd_pids=[{"/repo/.worktrees/stray": [7]}, {}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees(), waits.append)
        self.assertEqual(report.problems["orphans"], [])
        self.assertEqual(waits, [2])

    def test_a_candidate_still_present_is_reported_with_the_second_samples_pids(self):
        waits = []
        fs = FakeFs(dirs={"/repo/.worktrees": ["stray"]})
        machine = FakeMachine(cwd_pids=[
            {"/repo/.worktrees/stray": [7, 8]}, {"/repo/.worktrees/stray": [8]}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees(), waits.append)
        messages = [p.message for p in report.problems["orphans"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("8", messages[0])
        self.assertNotIn("7", messages[0])
        self.assertEqual(waits, [2])

    def test_only_the_candidate_still_live_is_reported_when_two_are_listed(self):
        fs = FakeFs(dirs={"/repo/.worktrees": ["gone", "live"]})
        machine = FakeMachine(cwd_pids=[
            {"/repo/.worktrees/gone": [1], "/repo/.worktrees/live": [2]},
            {"/repo/.worktrees/live": [2]}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees())
        messages = [p.message for p in report.problems["orphans"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("/repo/.worktrees/live", messages[0])

    def test_a_refused_close_and_a_stray_worktree_land_in_their_own_categories(self):
        store = self._stray_store()
        item = store.create_item("stuck", "a description")
        store.add_artifact(item, "teardown-refused", "worktree /w has uncommitted paths: a.py", internal=True)
        fs = FakeFs(dirs={"/repo/.worktrees": ["live"]})
        machine = FakeMachine(cwd_pids={"/repo/.worktrees/live": [2]})
        report = self._report(store, fs, machine, _Worktrees())
        self.assertEqual(len(report.problems["orphans"]), 1)
        self.assertIn("/repo/.worktrees/live", report.problems["orphans"][0].message)
        self.assertEqual(len(report.problems["teardown"]), 1)
        self.assertIn(item, report.problems["teardown"][0].message)

    def test_two_projects_with_candidates_share_one_wait(self):
        waits = []
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        store.add_project("beta", local_path="/other")
        fs = FakeFs(dirs={"/repo/.worktrees": ["a"], "/other/.worktrees": ["b"]})
        both = {"/repo/.worktrees/a": [1], "/other/.worktrees/b": [2]}
        machine = FakeMachine(cwd_pids=[both, both])
        report = self._report(store, fs, machine, _Worktrees(), waits.append)
        self.assertEqual(len(report.problems["orphans"]), 2)
        self.assertEqual(waits, [2])
        self.assertEqual(len(machine.cwd_calls), 2)

    def test_only_projects_with_a_candidate_are_resampled(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        store.add_project("beta", local_path="/other")
        fs = FakeFs(dirs={"/repo/.worktrees": ["a"], "/other/.worktrees": []})
        machine = FakeMachine(cwd_pids=[{"/repo/.worktrees/a": [1]}, {"/repo/.worktrees/a": [1]}])
        self._report(store, fs, machine, _Worktrees())
        self.assertEqual(machine.cwd_calls, [["/repo/.worktrees", "/other/.worktrees"], ["/repo/.worktrees"]])

    def test_no_candidate_means_no_wait_and_one_machine_read(self):
        waits = []
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        store.add_project("beta", local_path="/other")
        fs = FakeFs(dirs={"/repo/.worktrees": ["a"], "/other/.worktrees": ["b"]})
        machine = FakeMachine()
        self._report(store, fs, machine, _Worktrees(), waits.append)
        self.assertEqual(waits, [])
        self.assertEqual(len(machine.cwd_calls), 1)

    def test_a_worktree_that_becomes_expected_during_the_wait_is_not_reported(self):
        store = FakeStore()
        store.add_project("acme", local_path="/repo")
        item = store.create_item("item", "a description")
        step = store.create_step(item=item, role="agent")
        path = "/repo/.worktrees/%s-code" % item
        fs = FakeFs(dirs={"/repo/.worktrees": ["%s-code" % item]})
        machine = FakeMachine(cwd_pids={path: [5]})
        report = self._report(
            store, fs, machine, _Worktrees({item: path}),
            lambda seconds: store.update_state(step, "in_progress"))
        self.assertEqual(report.problems["orphans"], [])

    def test_a_deleted_worktree_whose_pids_are_gone_reports_nothing_after_one_wait(self):
        waits = []
        fs = FakeFs(dirs={"/repo/.worktrees": []})
        machine = FakeMachine(cwd_pids=[{"/repo/.worktrees/LC-9-change": [41]}, {}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees(), waits.append)
        self.assertEqual(report.problems["orphans"], [])
        self.assertEqual(waits, [2])

    def test_a_deleted_worktree_still_live_is_reported_once_naming_the_second_samples_pids(self):
        fs = FakeFs(dirs={"/repo/.worktrees": []})
        machine = FakeMachine(cwd_pids=[
            {"/repo/.worktrees/LC-9-change": [41, 42]}, {"/repo/.worktrees/LC-9-change": [42]}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees())
        messages = [p.message for p in report.problems["orphans"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("42", messages[0])
        self.assertNotIn("41", messages[0])

    def test_an_existing_and_a_deleted_candidate_report_only_the_live_one_with_one_wait(self):
        waits = []
        fs = FakeFs(dirs={"/repo/.worktrees": ["kept"]})
        machine = FakeMachine(cwd_pids=[
            {"/repo/.worktrees/kept": [1], "/repo/.worktrees/removed": [2]},
            {"/repo/.worktrees/removed": [2]}])
        report = self._report(self._stray_store(), fs, machine, _Worktrees(), waits.append)
        messages = [p.message for p in report.problems["orphans"]]
        self.assertEqual(len(messages), 1)
        self.assertIn("/repo/.worktrees/removed", messages[0])
        self.assertEqual(waits, [2])


class TestDoctorFacets(unittest.TestCase):
    def _problems(self, store, fs, git=None):
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        report = DoctorUseCase(
            store, source, _cfg(**_ALL_KEYS), FakeWorkflowBundle(), fs, FakeMachine(), _Worktrees(),
            git if git is not None else FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0).execute(DoctorInput())
        return report.problems["facets"]

    def _kb(self, *pages):
        fs = FakeFs(
            files={"/kb/%s" % p: b"" for p in pages}, dirs={"/kb": ["languages"]},
        )
        git = FakeGit(ref="origin/main", ref_files={"origin/main": {p: b"" for p in pages}})
        store = FakeStore()
        store.add_project("guidance", local_path="/kb")
        return store, fs, git

    def test_both_identities_registered_is_one_problem_with_or_without_facets(self):
        for facets in (None, ("kotlin",)):
            store, fs, git = self._kb("kotlin.md")
            store.add_project("knowledge", local_path="/old")
            if facets:
                store.add_project("acme/x", facets=facets)
            problems = self._problems(store, fs, git)
            self.assertEqual(len(problems), 1)
            self.assertIn("knowledge", problems[0].message)
            self.assertIn("guidance", problems[0].message)

    def test_only_guidance_registered_reports_no_duplicate(self):
        store, fs, git = self._kb()
        self.assertEqual(self._problems(store, fs, git), [])

    def test_no_facets_anywhere_is_clean_with_or_without_a_guidance_repo(self):
        store = FakeStore()
        store.add_project("acme/x")
        self.assertEqual(self._problems(store, FakeFs()), [])
        kb_store, fs, git = self._kb()
        self.assertEqual(self._problems(kb_store, fs, git), [])

    def test_facets_without_a_registered_guidance_repo_is_one_problem(self):
        store = FakeStore()
        store.add_project("acme/x", facets=("kotlin", "spring"))
        problems = self._problems(store, FakeFs())
        self.assertEqual([p.message for p in problems], [
            "facets are declared but no guidance repo is registered - run `lc init`"
        ])

    def test_guidance_repo_registered_without_a_path_is_one_problem(self):
        store = FakeStore()
        store.add_project("guidance")
        store.add_project("acme/x", facets=("kotlin",))
        self.assertEqual(len(self._problems(store, FakeFs())), 1)

    def test_guidance_repo_path_missing_on_disk_is_one_problem(self):
        store = FakeStore()
        store.add_project("guidance", local_path="/kb")
        store.add_project("acme/x", facets=("kotlin", "spring"))
        problems = self._problems(store, FakeFs())
        self.assertEqual([p.message for p in problems], [
            "facets are declared but the guidance repo is missing at /kb - restore it, "
            "or run `lc project rm guidance` then `lc init`"
        ])

    def test_every_facet_with_a_page_is_clean(self):
        store, fs, git = self._kb("languages/kotlin.md", "frameworks/spring.md")
        store.add_project("acme/x", facets=("kotlin", "spring"))
        self.assertEqual(self._problems(store, fs, git), [])

    def test_a_missing_page_names_the_project_and_the_facet_only_for_that_facet(self):
        store, fs, git = self._kb("languages/kotlin.md")
        store.add_project("acme/x", facets=("kotlin", "spring"))
        problems = self._problems(store, fs, git)
        self.assertEqual([p.message for p in problems], [
            "project acme/x declares facet spring but the guidance repo has no concept page "
            "for it - add spring.md under the guidance repo, or remove the facet with "
            "`lc project set acme/x --facets <remaining>`"
        ])
        self.assertIsNone(problems[0].node_id)

    def test_index_md_is_not_a_concept_page(self):
        store, fs, git = self._kb("index.md", "languages/index.md")
        store.add_project("acme/x", facets=("index",))
        self.assertEqual(len(self._problems(store, fs, git)), 1)

    def test_page_match_is_case_sensitive(self):
        store, fs, git = self._kb("CONVENTIONS.md")
        store.add_project("acme/x", facets=("conventions",))
        self.assertEqual(len(self._problems(store, fs, git)), 1)

    def test_a_page_under_a_dot_directory_is_not_found(self):
        store, fs, git = self._kb(".git/kotlin.md")
        store.add_project("acme/x", facets=("kotlin",))
        self.assertEqual(len(self._problems(store, fs, git)), 1)




_LIBRARY = Path(__file__).resolve().parents[1] / "support" / "library"


class _DirectorySource(FakeWorkflowSource):
    def __init__(self, directory, names):
        super().__init__()
        self._directory = directory
        self._names = names
        self.add_bundle("acme", "sha1", 1, current=True)
        self.register_origin("acme", current="sha1")

    def pinned_bundle(self, origin, sha):
        return self._directory

    def read_manifest(self, bundle):
        return self.manifests[("acme", "sha1")]

    def workflow_names(self, origin, sha):
        return list(self._names)


def _directory_bundle(root, names, dropped=()):
    shutil.copytree(_LIBRARY / "steps", os.path.join(root, "steps"))
    for entry in os.scandir(os.path.join(root, "steps")):
        head = Path(entry.path).read_text()
        head = head.split("---")[1] if head.startswith("---") else ""
        Path(entry.path).write_text("---%s---\nDo the step.\n" % head)
    os.makedirs(os.path.join(root, "workflows"))
    text = (_LIBRARY / "workflows" / "spec-driven.md").read_text()
    for name in names:
        body = text
        if name in dropped:
            body = body.replace("  abandoned  abandoned\n", "")
        Path(root, "workflows", name + ".md").write_text(body)
    Path(root, "source.toml").write_text('name = "t"\ncontract = 1\n')
    return root


def _composition_report(names, dropped=(), bundle=None):
    from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter
    root = tempfile.mkdtemp()
    _directory_bundle(root, names, dropped)
    source = _DirectorySource(root, names)
    uc = _uc(FakeStore(), source, _cfg(**_ALL_KEYS), bundle or WorkflowBundleAdapter())
    report = uc.execute(DoctorInput())
    shutil.rmtree(root, ignore_errors=True)
    return report


def _composition_findings(names, dropped=(), bundle=None):
    report = _composition_report(names, dropped, bundle)
    return [p for p in report.problems["workflows"] if p.kind == "bundle-composition"]


class TestDoctorBundleComposition(unittest.TestCase):
    def test_bundle_with_no_disposition_for_a_closing_outcome_reports_each_problem(self):
        found = _composition_findings(["spec-driven"], dropped=["spec-driven"])
        self.assertEqual(len(found), 2)
        for problem in found:
            self.assertEqual(problem.category, "workflows")
            self.assertTrue(problem.message.startswith("acme/spec-driven: step '"), problem.message)
            self.assertIn("declares no disposition", problem.message)
            self.assertIn("lc workflow check acme/spec-driven", problem.fix)
        self.assertEqual(len({p.message for p in found}), 2)

    def test_a_clean_bundle_reports_no_composition_finding(self):
        self.assertEqual(_composition_findings(["spec-driven"]), [])

    def test_an_unloadable_workflow_adds_no_composition_finding(self):
        class Broken(FakeWorkflowBundle):
            def workflow_text(self, name, root):
                raise ValueError("cannot parse")

            def workflow_meta(self, name, root):
                return {}

        self.assertEqual(_composition_findings(["spec-driven"], dropped=["spec-driven"], bundle=Broken()), [])

    def test_findings_name_only_the_failing_workflow_of_two(self):
        found = _composition_findings(["clean-one", "broken-one"], dropped=["broken-one"])
        self.assertEqual(len(found), 2)
        for problem in found:
            self.assertTrue(problem.message.startswith("acme/broken-one: "), problem.message)

    def test_doctor_is_unhealthy_with_a_composition_finding(self):
        report = _composition_report(["spec-driven"], dropped=["spec-driven"])
        self.assertFalse(report.healthy())

if __name__ == "__main__":
    unittest.main()

class _ScheduleBundle(FakeWorkflowBundle):
    def __init__(self, known):
        super().__init__()
        self._known = known

    def workflow_text(self, name, root):
        return "" if "%s/%s" % (root, name) in self._known else None

    def workflow_meta(self, name, root):
        return self._known.get("%s/%s" % (root, name), {})


class _ScheduleSource(FakeWorkflowSource):
    def __init__(self, known, origin="acme"):
        super().__init__()
        self._known = known
        self.add_bundle(origin, "sha1", 1, current=True)
        self.register_origin(origin, current="sha1")

    def pinned_bundle(self, origin, sha):
        return origin

    def read_manifest(self, bundle):
        return self.manifests[(bundle, "sha1")]

    def workflow_names(self, origin, sha):
        return [k.split("/", 1)[1] for k in self._known]


class _ScheduleConfig:
    def __init__(self, config, blocks):
        self._config = config
        self._blocks = blocks

    def schedule_blocks(self):
        return self._blocks

    def __getattr__(self, name):
        return getattr(self._config, name)


def _schedule_doctor(blocks, known=None, projects=("acme/app",), origin="acme"):
    store = FakeStore()
    for p in projects:
        store.add_project(p, shortcode="APP")
    known = {"acme/audit": {}} if known is None else known
    config = _ScheduleConfig(_cfg(**_ALL_KEYS), blocks)
    uc = DoctorUseCase(
        store, _ScheduleSource(known, origin), config, _ScheduleBundle(known), FakeFs(),
        FakeMachine(), _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(), lambda seconds: None,
        FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)
    return uc.execute(DoctorInput())


def _block(**overrides):
    base = {"enabled": "true", "workflow": "acme/audit", "project": "acme/app",
            "cron": "0 9 * * 1", "guard": "materials-changed"}
    base.update(overrides)
    return base


class TestDoctorSchedules(unittest.TestCase):
    def _messages(self, report, category="config"):
        return [p.message for p in report.problems[category]]

    def test_a_schedule_free_config_reports_nothing_new(self):
        self.assertTrue(_schedule_doctor({}).healthy())

    def test_a_sound_schedule_reports_nothing(self):
        self.assertTrue(_schedule_doctor({"weekly": _block()}).healthy())

    def test_each_broken_enabled_schedule_is_flagged_in_config_with_its_id(self):
        cases = {
            "missing-workflow": _block(workflow="acme/ghost"),
            "bad-guard": _block(guard="shell-out"),
            "bad-cron": _block(cron="@daily"),
            "bad-param": _block(guard="pending-reflections", min="x"),
            "bad-project": _block(project="acme/ghost"),
        }
        report = _schedule_doctor(cases)
        messages = self._messages(report)
        for sid in cases:
            with self.subTest(sid):
                self.assertTrue(
                    any(m.startswith("schedule %s: " % sid) for m in messages), messages)

    def test_a_malformed_block_name_is_a_config_finding_naming_the_rule(self):
        report = _schedule_doctor({"weekly": _block(name="Bad Name")})
        self.assertIn(
            "schedule weekly: name must match [a-z0-9-]+", self._messages(report))

    def test_a_malformed_suggestion_name_is_a_contract_finding(self):
        known = {"acme/audit": {"schedule": {
            "cron": "0 9 * * 1", "guard": "materials-changed", "name": "Bad_Name"}}}
        report = _schedule_doctor({}, known=known)
        self.assertEqual(
            self._messages(report, "contract"),
            ["schedule acme/audit: name must match [a-z0-9-]+"])

    def test_the_json_category_keys_are_the_known_set(self):
        self.assertEqual(
            set(_schedule_doctor({}).problems),
            {"store", "pins", "contract", "workflows", "config", "orphans", "teardown", "pool",
             "facets", "guidance", "github"})

    def test_the_report_has_no_origin_category(self):
        self.assertNotIn("origin", _schedule_doctor({}).problems)

    def test_an_off_schedule_is_not_a_finding(self):
        report = _schedule_doctor({"weekly": _block(enabled="false", guard="shell-out")})
        self.assertEqual(self._messages(report), [])

    def test_a_bundle_suggestion_naming_an_unknown_guard_is_a_contract_finding(self):
        known = {"acme/audit": {"schedule": {"cron": "0 9 * * 1", "guard": "shell-out"}}}
        report = _schedule_doctor({}, known=known)
        messages = self._messages(report, "contract")
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("schedule acme/audit: "))
        self.assertIn("unknown guard", messages[0])

    def _retired(self, blocks, origin="lightcycle", names=("retro-audit", "material-audit", "daily-summary")):
        suggestion = {"schedule": {"cron": "0 9 * * 1", "guard": "materials-changed"}}
        known = {"%s/%s" % (origin, n): suggestion for n in names}
        report = _schedule_doctor(blocks, known=known, origin=origin)
        return [p for p in report.problems["config"] if p.kind == "schedule-not-enabled"]

    def test_each_retired_job_with_no_block_is_a_schedule_not_enabled_finding(self):
        found = self._retired({})
        self.assertEqual(len(found), 3)
        messages = sorted(p.message for p in found)
        self.assertIn(
            "workflow lightcycle/daily-summary has no schedule block in config; "
            "the engine no longer runs this job itself", messages)
        self.assertIn("lc schedule list", found[0].fix)
        self.assertIn("upgrade skill", found[0].fix)

    def test_a_block_naming_the_workflow_under_any_id_covers_it(self):
        blocks = {"mine": _block(workflow="lightcycle/retro-audit")}
        found = self._retired(blocks)
        self.assertEqual(
            sorted(p.message.split()[1] for p in found),
            ["lightcycle/daily-summary", "lightcycle/material-audit"])

    def test_a_block_recorded_as_off_still_covers_it(self):
        blocks = {"mine": _block(workflow="lightcycle/retro-audit", enabled="false")}
        self.assertEqual(len(self._retired(blocks)), 2)

    def test_another_origins_suggestion_is_never_reported(self):
        self.assertEqual(self._retired({}, origin="acme"), [])

    def test_another_workflow_of_the_lightcycle_origin_is_never_reported(self):
        self.assertEqual(self._retired({}, names=("audit",)), [])

    def test_a_schedule_block_is_not_reported_as_an_obsolete_key(self):
        config = _cfg(**_ALL_KEYS)
        text = Path(config.config_path()).read_text()
        Path(config.config_path()).write_text(
            text + "schedule-weekly:\n  enabled: false\n  workflow: acme/audit\n")
        config.reload()
        self.assertEqual(config.obsolete_config_keys(), ())

class TestDoctorCallouts(unittest.TestCase):
    def test_invalid_callout_block_is_reported(self):
        report = _lifecycle_doctor({}, "callout-x:\n  command: /bin/x\n  subject: step\n")

        found = [p for p in report.problems["config"] if p.kind == "callout-invalid"]

        self.assertTrue(any("subject" in p.message for p in found))
        self.assertTrue(any("timeout" in p.message for p in found))
        self.assertTrue(all("callout-x" in p.fix for p in found))
        self.assertFalse(any(p.kind == "config-key-obsolete" for p in report.problems["config"]))

    def test_a_block_without_principal_outputs_is_a_config_finding(self):
        block = "callout-x:\n  command: /bin/x\n  subject: pr\n  wait: false\n  timeout: 5\n"

        report = _lifecycle_doctor({}, block)

        found = [p for p in report.problems["config"] if p.kind == "callout-invalid"]
        self.assertTrue(found)
        self.assertTrue(any("principal-outputs" in p.message for p in found))
        self.assertTrue(all("callout-x" in p.fix and "principal-outputs" in p.fix for p in found))

    def test_a_valid_callout_block_reports_nothing(self):
        block = "callout-x:\n  command: /bin/x\n  subject: pr\n  principal-outputs: code\n  wait: false\n  timeout: 5\n"

        report = _lifecycle_doctor({}, block)

        self.assertFalse([p for p in report.problems["config"] if "callout" in p.message])

    def test_failed_callout_preflight_is_reported(self):
        valid = "callout-x:\n  command: /bin/x\n  subject: pr\n  principal-outputs: code\n  wait: false\n  timeout: 5\n"
        invalid = "callout-y:\n  command: /bin/y\n  subject: step\n"
        stub = FakeCalloutPreflight({"x": [
            CalloutError("pandoc is not installed", "brew install pandoc"),
            CalloutError("repo not set up", "run setup")]})

        report = _lifecycle_doctor({}, valid + invalid, preflight=stub)

        found = [p for p in report.problems["config"] if p.kind == "callout-preflight"]
        self.assertEqual(stub.calls, [("x", "doctor")])
        self.assertEqual([p.fix for p in found], ["brew install pandoc", "run setup"])
        self.assertTrue(all(p.category == "config" for p in found))
        self.assertIn("callout x: pandoc is not installed", found[0].message)

    def test_a_passing_callout_preflight_reports_nothing(self):
        valid = "callout-x:\n  command: /bin/x\n  subject: pr\n  principal-outputs: code\n  wait: false\n  timeout: 5\n"
        stub = FakeCalloutPreflight()

        report = _lifecycle_doctor({}, valid, preflight=stub)

        self.assertEqual(stub.calls, [("x", "doctor")])
        self.assertFalse([p for p in report.problems["config"] if p.kind == "callout-preflight"])


_LIFECYCLE_META = {
    "lifecycle": {"install": "scripts/install.sh"},
    "config": {"api-token": "required"},
    "config-example": {"api-token": "x"},
}


def _lifecycle_doctor(known, config_text="", present=("acme/scripts/install.sh",), executable=None, preflight=None):
    config = _cfg(**_ALL_KEYS)
    path = config.config_path()
    Path(path).write_text(Path(path).read_text() + config_text)
    config.reload()
    fs = FakeFs(
        files={p: b"#!/bin/sh\n" for p in present},
        executable=present if executable is None else executable)
    uc = DoctorUseCase(
        FakeStore(), _ScheduleSource(known), config, _ScheduleBundle(known), fs,
        FakeMachine(), _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(),
        FakeConfigReloadStatus(), FakeLock(running=False), FakeGithubBudget(), lambda seconds: None,
        preflight if preflight is not None else FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)
    return uc.execute(DoctorInput())


class TestDoctorWorkflowLifecycle(unittest.TestCase):
    def _messages(self, report, category):
        return [p.message for p in report.problems[category]]

    def test_a_sound_lifecycle_with_its_config_reports_nothing(self):
        report = _lifecycle_doctor(
            {"acme/build": _LIFECYCLE_META},
            "workflow-acme-build:\n  api-token: tok\n")
        self.assertTrue(report.healthy(), report.problems)

    def test_a_missing_required_key_is_a_config_finding_naming_block_and_key(self):
        report = _lifecycle_doctor({"acme/build": _LIFECYCLE_META})
        messages = self._messages(report, "config")
        self.assertEqual(len(messages), 1)
        self.assertIn("'api-token'", messages[0])
        self.assertIn("'workflow-acme-build'", messages[0])

    def test_a_blank_required_key_is_a_config_finding(self):
        report = _lifecycle_doctor(
            {"acme/build": _LIFECYCLE_META}, "workflow-acme-build:\n  api-token:\n")
        self.assertEqual(len(self._messages(report, "config")), 1)

    def test_an_absent_optional_key_is_not_a_finding(self):
        meta = dict(_LIFECYCLE_META, config={"api-token": "optional"})
        self.assertTrue(_lifecycle_doctor({"acme/build": meta}).healthy())

    def test_a_workflow_dict_block_is_not_reported_obsolete(self):
        report = _lifecycle_doctor(
            {"acme/build": _LIFECYCLE_META},
            "workflow-acme-build:\n  api-token: tok\nworkflow-stray: 1\n")
        messages = self._messages(report, "config")
        self.assertEqual(len(messages), 1)
        self.assertIn("workflow-stray", messages[0])

    def test_a_missing_script_is_a_contract_finding(self):
        report = _lifecycle_doctor(
            {"acme/build": _LIFECYCLE_META}, "workflow-acme-build:\n  api-token: tok\n",
            present=())
        messages = self._messages(report, "contract")
        self.assertEqual(len(messages), 1)
        self.assertIn("acme/build", messages[0])
        self.assertIn("does not exist", messages[0])

    def test_a_script_guard_with_no_script_is_a_contract_finding(self):
        meta = {"schedule": {"cron": "0 * * * *", "guard": "script:scripts/changed.sh"}}

        report = _lifecycle_doctor({"acme/build": meta}, present=())

        messages = self._messages(report, "contract")
        self.assertTrue(any(
            "acme/build" in m and "script guard" in m and "does not exist" in m
            for m in messages), messages)

    def test_a_workflow_with_config_and_no_hooks_still_reports_a_missing_required_key(self):
        meta = {"config": {"api-token": "required"}, "config-example": {"api-token": "x"}}

        report = _lifecycle_doctor({"acme/build": meta}, present=())

        messages = self._messages(report, "config")
        self.assertEqual(len(messages), 1)
        self.assertIn("'api-token'", messages[0])

    def test_two_workflows_mapping_to_one_block_are_a_config_finding(self):
        known = {"acme/b-c": {}, "acme/b": {}}
        source = _ScheduleSource(known)
        source.add_bundle("acme-b", "sha1", 1, current=True)
        source.register_origin("acme-b", current="sha1")
        source.workflow_names = lambda origin, sha: ["c"] if origin == "acme-b" else ["b-c"]
        config = _cfg(**_ALL_KEYS)
        uc = DoctorUseCase(
            FakeStore(), source, config, _ScheduleBundle(known), FakeFs(), FakeMachine(),
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(),
            FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)
        messages = [p.message for p in uc.execute(DoctorInput()).problems["config"]]
        self.assertTrue(any("workflow-acme-b-c" in m for m in messages), messages)



class TestReloadProblems(unittest.TestCase):
    def _report(self, state, pid=4242, mtime_matches=True):
        config = _cfg(**_ALL_KEYS)
        if state.rejected_mtime is not None and mtime_matches:
            state = replace(state, rejected_mtime=config.config_mtime())
        source = FakeWorkflowSource()
        source.add_bundle("acme", "sha1", 1, current=True)
        return DoctorUseCase(
            FakeStore(), source, config, FakeWorkflowBundle(), FakeFs(), FakeMachine(),
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(),
            FakeConfigReloadStatus(replace(state, pid=pid)),
            FakeLock(running=True, pid=4242), FakeGithubBudget(),
         lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0).execute(DoctorInput()).problems["config"]

    def _rejected(self, **kw):
        return self._report(
            ConfigReloadState(outcome="rejected", reason="bad value", rejected_mtime=1), **kw)

    def test_a_rejection_by_the_running_pool_is_reported(self):
        problems = self._rejected()
        self.assertEqual(len(problems), 1)
        self.assertIn("config edit rejected by the running pool (bad value)", problems[0].message)
        self.assertIn("last good config", problems[0].message)

    def test_a_rejection_is_dropped_once_the_file_changed_again(self):
        self.assertEqual(self._rejected(mtime_matches=False), [])

    def test_a_status_from_another_pid_is_ignored(self):
        self.assertEqual(self._rejected(pid=99), [])

    def test_restart_required_keys_are_reported(self):
        problems = self._report(
            ConfigReloadState(
                outcome="reloaded", restart_required=("poll-seconds", "spin-cap")))
        self.assertEqual(
            [p.message for p in problems],
            ["running pool needs a restart for: poll-seconds, spin-cap"])


class TestDoctorHealthIcons(unittest.TestCase):
    def _problems(self, on, files):
        from tests.support.png_bytes import png_bytes

        config = _cfg(**{**_ALL_KEYS, "tui_health_icons": on})
        paths = {
            s: config.tui_health_icon_path(s) for s in ("0", "1", "2", "3", "4", "busy")
        }
        fs = FakeFs(files={paths[s]: (png_bytes() if v == "png" else v) for s, v in files.items()})
        uc = DoctorUseCase(
            FakeStore(), FakeWorkflowSource(), config, FakeWorkflowBundle(), fs, FakeMachine(),
            _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(), FakeConfigReloadStatus(),
            FakeLock(running=False), FakeGithubBudget(), lambda seconds: None, FakeCalloutPreflight(), FakePhaseHealthStatus(), lambda: 0.0)
        report = uc.execute(DoctorInput())
        return [p.message for p in report.problems["config"] if "tui-health-icon" in p.message], paths

    def test_feature_off_reports_nothing_with_every_file_missing(self):
        messages, _ = self._problems("off", {})
        self.assertEqual(messages, [])

    def test_on_reports_one_missing_and_one_non_png_naming_key_and_path(self):
        files = {s: "png" for s in ("0", "1", "2", "3")}
        files["4"] = b"plain text, not a png image"
        messages, paths = self._problems("on", files)
        self.assertEqual(len(messages), 2)
        self.assertIn("tui-health-icon-4", messages[0])
        self.assertIn(paths["4"], messages[0])
        self.assertIn("not a readable PNG", messages[0])
        self.assertIn("tui-health-icon-busy", messages[1])
        self.assertIn(paths["busy"], messages[1])
        self.assertIn("is missing", messages[1])

    def test_on_with_all_six_valid_reports_none(self):
        messages, _ = self._problems("on", {s: "png" for s in ("0", "1", "2", "3", "4", "busy")})
        self.assertEqual(messages, [])


class TestDoctorPoolPhases(unittest.TestCase):
    def _problems(self, health, lock):
        return DoctorUseCase(
            FakeStore(), FakeWorkflowSource(), _cfg(**_ALL_KEYS), FakeWorkflowBundle(),
            FakeFs(), FakeMachine(), _Worktrees(), FakeGit(), FakeGuidanceSyncStatus(),
            FakeConfigReloadStatus(), lock, FakeGithubBudget(), lambda seconds: None,
            FakeCalloutPreflight(), FakePhaseHealthStatus(health), lambda: 0.0,
        ).execute(DoctorInput()).problems["pool"]

    def test_a_phase_failing_three_ticks_is_a_pool_problem(self):
        from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth
        record = PhaseFailureRecord("monitor", "RuntimeError: boom", 0, 10, 3)
        health = PhaseHealth(5, (record,))
        problems = self._problems(health, FakeLock(running=True, pid=5))
        self.assertEqual(len(problems), 1)
        self.assertIn("monitor", problems[0].message)
        self.assertIn("RuntimeError: boom", problems[0].message)
        self.assertEqual(self._problems(health, FakeLock(running=True, pid=6)), [])
        self.assertEqual(self._problems(health, FakeLock(running=False, pid=5)), [])
        two = PhaseHealth(5, (PhaseFailureRecord("monitor", "e", 0, 10, 2),))
        self.assertEqual(self._problems(two, FakeLock(running=True, pid=5)), [])

    def test_a_failing_read_is_a_pool_problem(self):
        from lightcycle.domain.pool import PhaseFailureRecord, PhaseHealth
        record = PhaseFailureRecord("list_prs acme/widget", "exit 1: boom", 0, 120, 3, "polls")
        health = PhaseHealth(5, (), (record,))
        problems = self._problems(health, FakeLock(running=True, pid=5))
        self.assertEqual(
            [p.message for p in problems],
            ["list_prs acme/widget has failed for 2m (3 polls): exit 1: boom"])
