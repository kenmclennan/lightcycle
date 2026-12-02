import unittest
from pathlib import Path

from lightcycle.application.flow.flow_check import FlowCheckInput, FlowCheckUseCase
from lightcycle.application.flow.engine_steps import AUDIT_STEP, FINDINGS_STEP
from lightcycle.application.services.flow import FlowService
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step

METAS = {
    "coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}},
    "reviewer": {
        "model": "opus",
        "step": "review",
        "routes": {"done": "open-pr", "rejected": "build"},
    },
}


def svc(store=None):
    return FlowService(FakeFs(METAS), store or FakeStore())


class _WFSource:
    def __init__(self, names, sha="abc"):
        self._names = names
        self._sha = sha

    def current_sha(self, origin):
        return self._sha

    def workflow_names(self, origin, sha):
        return list(self._names)

    def pinned_bundle(self, origin, sha):
        return "/bundle"


class _RefCfg:
    def default_origin(self):
        return "lightcycle"


def _ref_svc(names):
    return FlowService(
        FakeFs(METAS), FakeStore(), config=_RefCfg(), workflow_source=_WFSource(names),
    )


class TestWorkflowMeta(unittest.TestCase):
    def test_reads_summary_and_when_to_use_frontmatter(self):
        fs = FakeFs(METAS, workflow="---\nsummary: spec to merged\nwhen-to-use: default flow\n---\nentry: build\n")
        svc = FlowService(fs, FakeStore())
        self.assertEqual(
            svc.workflow_meta(),
            {"summary": "spec to merged", "when-to-use": "default flow"},
        )

    def test_no_frontmatter_is_empty(self):
        svc = FlowService(FakeFs(METAS, workflow="entry: build\n"), FakeStore())
        self.assertEqual(svc.workflow_meta(), {})


class TestDefaultPin(unittest.TestCase):
    def test_single_workflow_infers_a_pin(self):
        self.assertEqual(_ref_svc(["spec-driven"])._default_pin(), "lightcycle/spec-driven@abc")

    def test_multiple_workflows_yield_no_default_pin_rather_than_raising(self):
        self.assertIsNone(_ref_svc(["spec-driven", "bdd-driven"])._default_pin())


class TestNodeHelpersTolerateWorkflowLessNodes(unittest.TestCase):
    def _svc_node(self):
        store = FakeStore()
        step = create_owned_step(store, "audit: x", stage="audit", role="agent")
        svc = FlowService(FakeFs({}), store, config=_RefCfg(), workflow_source=_WFSource(["a", "b"]))
        return svc, store.get_node(step)

    def test_flow_for_a_service_step_is_empty_and_never_reaches_default_pin(self):
        svc, node = self._svc_node()
        self.assertEqual(svc.flow_for(node).steps(), [])

    def test_phase_for_a_service_step_is_none_without_a_crash(self):
        svc, node = self._svc_node()
        self.assertIsNone(svc.phase_for(node))
        svc.workspace_for_node(node)


class _BrokenStore(FakeStore):
    def item_workflow(self, item_id):
        raise RuntimeError("store is locked")


class TestOwningItemPropagatesStoreErrors(unittest.TestCase):
    def test_workflow_for_raises_rather_than_returning_none_on_a_read_failure(self):
        store = _BrokenStore()
        step = create_owned_step(store, "audit: x", stage="audit", role="agent")
        service = svc(store)
        with self.assertRaises(RuntimeError):
            service.workflow_for(store.get_node(step))


class _GetItemCountingStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.get_item_calls = 0

    def get_item(self, tid):
        self.get_item_calls += 1
        return super().get_item(tid)


class TestWorkflowResolutionSkipsGetItem(unittest.TestCase):
    def _setup(self):
        store = _GetItemCountingStore()
        item = store.create_item("i", "d", workflow="wf")
        step = store.create_step(stage="gate", role="human", item=item)
        return store, item, step

    def test_workflow_for_a_step_returns_the_pin_without_get_item(self):
        store, item, step = self._setup()
        self.assertEqual(svc(store).workflow_for(store.get_node(step)), "wf")
        self.assertEqual(store.get_item_calls, 0)

    def test_workflow_owner_returns_pin_and_item_id_without_get_item(self):
        store, item, step = self._setup()
        self.assertEqual(svc(store).workflow_owner(store.get_node(step)), ("wf", item))
        self.assertEqual(store.get_item_calls, 0)

    def test_workflow_owner_is_none_for_an_unpinned_item(self):
        store = _GetItemCountingStore()
        item = store.create_item("i", "d")
        self.assertEqual(svc(store).workflow_owner(store.get_node(item)), (None, None))


class TestStepSkill(unittest.TestCase):
    def _svc_store(self):
        metas = {"reviewer": {"model": "opus", "step": "review"}, "gate": {"step": "gate"}}
        wf = "entry: gate\n\nedges:\n  gate  done  review\n\nnodes:\n  review  reviewer\n"
        store = FakeStore()
        svc = FlowService(
            FakeFs(metas, workflow=wf, bodies={"gate": "GATE SKILL BODY", "reviewer": "REVIEWER BODY"}),
            store,
        )
        return svc, store

    def test_human_gate_step_returns_its_skill_body(self):
        svc, store = self._svc_store()
        item = store.create_item("i", "a description", workflow="wf")
        step = store.create_step(stage="gate", role="human", item=item)
        self.assertEqual(svc.step_skill(store.get_node(step)), "GATE SKILL BODY")

    def test_agent_step_has_no_skill(self):
        svc, store = self._svc_store()
        item = store.create_item("i", "a description", workflow="wf")
        step = store.create_step(stage="review", role="agent", item=item)
        self.assertIsNone(svc.step_skill(store.get_node(step)))

    def test_workflow_less_node_has_no_skill(self):
        svc, store = self._svc_store()
        item = store.create_item("i", "a description")
        step = store.create_step(stage="gate", role="human", item=item)
        self.assertIsNone(svc.step_skill(store.get_node(step)))


class TestFlowCheckSelectsWorkflow(unittest.TestCase):
    def _svc(self):
        wfs = {
            "wf-a": "entry: coder\n\nedges:\n  coder  done  reviewer\n",
            "wf-b": "entry: reviewer\n\nedges:\n  reviewer  done  open-pr\n",
        }
        return FlowService(FakeFs(METAS, workflow=wfs), FakeStore())

    def test_named_workflow_is_loaded(self):
        a = FlowCheckUseCase(self._svc()).execute(FlowCheckInput(workflow="wf-a"))
        b = FlowCheckUseCase(self._svc()).execute(FlowCheckInput(workflow="wf-b"))
        self.assertIn("coder", a.analysis["steps"])
        self.assertNotIn("coder", b.analysis["steps"])


class TestFlowService(unittest.TestCase):
    def test_role_metas(self):
        self.assertEqual(svc().role_metas(), METAS)

    def test_load_flow_returns_assembled_flow(self):
        flow = svc().load_flow()
        self.assertEqual(flow.step_def("build").owner, "agent")
        self.assertEqual(flow.step_def("review").owner, "agent")
        self.assertEqual(flow.next("build", "done").to_stage, "review")

    def test_flow_next_derives_owner_of_target(self):
        t = svc().flow_next("build", "done")
        self.assertEqual((t.to_stage, t.to_role), ("review", "agent"))
        t2 = svc().flow_next("review", "rejected")
        self.assertEqual((t2.to_stage, t2.to_role), ("build", "agent"))

    def test_flow_next_unknown_outcome_is_none(self):
        self.assertIsNone(svc().flow_next("build", "nope"))

    def test_meta_for_step_returns_owning_role_meta(self):
        self.assertEqual(svc().meta_for_step("build"), METAS["coder"])

    def test_meta_for_step_unowned_is_empty(self):
        self.assertEqual(svc().meta_for_step("ready-merge"), {})

    def test_meta_for_step_resolves_bare_human_step_by_file_not_role(self):
        metas = {
            "review-plan": {
                "step": "review-plan",
                "accepts": {"spec": "required"},
                "routes": {"approved": "build"},
            },
            "coder": {"model": "sonnet", "step": "build"},
        }
        fs = FakeFs(metas, workflow=graph_text_from_metas(metas, entry="review-plan"))
        service = FlowService(fs, FakeStore())
        self.assertEqual(service.load_flow().step_def("review-plan").owner, "human")
        self.assertEqual(service.meta_for_step("review-plan"), metas["review-plan"])

    def test_meta_for_unpinned_step_reads_the_step_file_from_prompts_root(self):
        class _PromptsCfg:
            def prompts_root(self):
                return "/prompts"

        fs = FakeFs({AUDIT_STEP: {"model": "sonnet", "step": AUDIT_STEP}})
        service = FlowService(fs, FakeStore(), config=_PromptsCfg())
        self.assertEqual(
            service.meta_for_unpinned_step(AUDIT_STEP), {"model": "sonnet", "step": AUDIT_STEP}
        )

    def test_meta_for_unpinned_step_unknown_stage_is_empty(self):
        class _PromptsCfg:
            def prompts_root(self):
                return "/prompts"

        service = FlowService(FakeFs({}), FakeStore(), config=_PromptsCfg())
        self.assertEqual(service.meta_for_unpinned_step("ghost"), {})

    def test_meta_for_unpinned_step_without_config_is_empty(self):
        service = FlowService(FakeFs({AUDIT_STEP: {"model": "sonnet"}}), FakeStore())
        self.assertEqual(service.meta_for_unpinned_step(AUDIT_STEP), {})

    def test_ready_roles_from_store(self):
        store = FakeStore()
        create_owned_step(store, "b", stage="build", role="agent")
        self.assertIn("agent", svc(store).ready_roles())


class TestPhaseFor(unittest.TestCase):
    def _step(self, metas):
        store = FakeStore()
        item = store.create_item("st", "a description", workflow="w")
        step = store.get_node(store.create_step(stage="build", role="agent", item=item))
        return FlowService(FakeFs(metas, workflow=graph_text_from_metas(metas)), store), step

    def test_returns_the_steps_declared_phase(self):
        service, step = self._step(
            {"coder": {"model": "sonnet", "step": "build", "phase": "code"}})
        self.assertEqual(service.phase_for(step), "code")

    def test_is_none_when_the_step_declares_no_phase(self):
        service, step = self._step({"coder": {"model": "sonnet", "step": "build"}})
        self.assertIsNone(service.phase_for(step))


class TestProvidedTypes(unittest.TestCase):
    def _step(self, store, workflow):
        item = store.create_item("st", "a description", workflow=workflow)
        return store.get_node(store.create_step(stage="build", role="agent", item=item))

    def test_the_library_spec_driven_workflow_provides_spec(self):
        store = FakeStore()
        text = Path("tests/support/library/workflows/spec-driven.md").read_text()
        step = self._step(store, "spec-driven")
        service = FlowService(FakeFs({}, workflow=text), store)
        self.assertEqual(service.provided_types(step), frozenset({"spec"}))

    def test_a_workflow_without_provides_provides_nothing(self):
        store = FakeStore()
        step = self._step(store, "w")
        self.assertEqual(FlowService(FakeFs(METAS), store).provided_types(step), frozenset())

    def test_an_item_with_no_workflow_has_none(self):
        store = FakeStore()
        step = self._step(store, None)
        self.assertIsNone(FlowService(FakeFs(METAS), store).provided_types(step))

    def test_a_workflow_that_cannot_be_loaded_has_none(self):
        store = FakeStore()
        step = self._step(store, "ghost/whatever")
        service = FlowService(
            FakeFs(METAS), store, config=_RefCfg(), workflow_source=_WFSource(["a"], sha=None)
        )
        self.assertIsNone(service.provided_types(step))


class TestDisplayFor(unittest.TestCase):
    def _step(self, metas):
        store = FakeStore()
        item = store.create_item("st", "a description", workflow="w")
        step = store.get_node(store.create_step(stage="build", role="agent", item=item))
        return FlowService(FakeFs(metas, workflow=graph_text_from_metas(metas)), store), step

    def test_returns_the_steps_declared_display_phrase(self):
        service, step = self._step(
            {"coder": {"model": "sonnet", "step": "build", "display": "Coding"}})
        self.assertEqual(service.display_for(step), "Coding")

    def test_is_none_when_the_step_declares_no_display_phrase(self):
        service, step = self._step({"coder": {"model": "sonnet", "step": "build"}})
        self.assertIsNone(service.display_for(step))

    def test_is_the_engine_phrase_for_a_workflow_less_audit_node_without_a_crash(self):
        store = FakeStore()
        service = FlowService(
            FakeFs({}), store, config=_RefCfg(), workflow_source=_WFSource(["a", "b"]))
        step = store.get_node(create_owned_step(store, "audit: x", stage=AUDIT_STEP, role="agent"))
        self.assertEqual(service.display_for(step), "Auditing recent work")

    def test_is_the_engine_phrase_for_a_workflow_less_findings_node_without_a_crash(self):
        store = FakeStore()
        service = FlowService(
            FakeFs({}), store, config=_RefCfg(), workflow_source=_WFSource(["a", "b"]))
        step = store.get_node(create_owned_step(store, "findings: x", stage=FINDINGS_STEP, role="human"))
        self.assertEqual(service.display_for(step), "Review the findings")

    def test_declared_display_wins_over_the_engine_phrase_for_a_stage_named_audit(self):
        metas = {"auditor": {"model": "sonnet", "step": "audit", "display": "Custom audit label"}}
        store = FakeStore()
        item = store.create_item("st", "a description", workflow="w")
        step = store.get_node(store.create_step(stage="audit", role="agent", item=item))
        service = FlowService(FakeFs(metas, workflow=graph_text_from_metas(metas)), store)
        self.assertEqual(service.display_for(step), "Custom audit label")


class TestGraphResolutionIsCachedPerPinPerInstance(unittest.TestCase):
    def test_resolves_the_bundle_text_once_across_nodes_sharing_a_pin(self):
        store = FakeStore()
        fs = FakeFs(METAS)
        service = FlowService(fs, store)
        build_node = store.get_node(create_owned_step(store, "a", stage="build", role="agent"))
        review_node = store.get_node(create_owned_step(store, "b", stage="review", role="agent"))

        service.flow_for(build_node)
        service.flow_for(review_node)
        service.display_for(build_node)

        self.assertEqual(len(fs.workflow_text_calls), 1)

    def test_a_fresh_flow_service_instance_re_resolves(self):
        store = FakeStore()
        fs = FakeFs(METAS)
        node = store.get_node(create_owned_step(store, "a", stage="build", role="agent"))

        FlowService(fs, store).flow_for(node)
        FlowService(fs, store).flow_for(node)

        self.assertEqual(len(fs.workflow_text_calls), 2)


class _PromptsCfg(_RefCfg):
    def prompts_root(self):
        return "/prompts"


class _ShaRootSource(_WFSource):
    def pinned_bundle(self, origin, sha):
        return "/bundle-" + sha


class _CountingFromGraph:
    def __enter__(self):
        from lightcycle.application.services import flow as flow_module
        from lightcycle.domain.flow.flow import Flow

        self.calls = 0
        self._module = flow_module
        self._original = Flow.from_graph.__func__
        counter = self

        def counted(cls, *args, **kwargs):
            counter.calls += 1
            return counter._original(cls, *args, **kwargs)

        self._flow = Flow
        Flow.from_graph = classmethod(counted)
        return self

    def __exit__(self, *exc):
        self._flow.from_graph = classmethod(self._original)


def _surface(flow):
    stages = sorted(flow.steps())
    return (
        stages,
        [flow.step_def(s) for s in stages],
        [flow.workspace_of(s) for s in stages],
        [flow.declared(s) for s in stages],
        [flow.disposition_for(o) for o in ("done", "rejected", "merged")],
        flow.hooks(),
        flow.merge_stages(),
    )


RICH_METAS = {
    "coder": {
        "model": "sonnet",
        "step": "build",
        "routes": {"done": "review"},
        "presents": "report",
        "github": "pr",
    },
    "reviewer": {
        "model": "opus",
        "step": "review",
        "routes": {"done": "open-pr", "rejected": "build"},
        "disposition": {"done": "approved"},
    },
}


class TestFlowObjectIsCached(unittest.TestCase):
    def test_repeat_calls_return_the_identical_flow_and_build_once(self):
        service = svc()
        with _CountingFromGraph() as counter:
            first = service.load_flow()
            second = service.load_flow()

        self.assertIs(first, second)
        self.assertEqual(counter.calls, 1)

    def test_cached_flow_has_the_same_public_surface_as_an_uncached_one(self):
        fresh = FlowService(FakeFs(RICH_METAS), FakeStore()).load_flow()
        cached_service = FlowService(FakeFs(RICH_METAS), FakeStore())
        cached_service.load_flow()
        cached = cached_service.load_flow()

        self.assertEqual(_surface(cached), _surface(fresh))

    def test_clear_cache_makes_the_next_load_build_a_new_flow(self):
        service = svc()
        first = service.load_flow()
        service.clear_cache()

        self.assertIsNot(service.load_flow(), first)

    def test_different_pinned_roots_do_not_share_an_entry(self):
        service = FlowService(
            FakeFs(METAS), FakeStore(), config=_PromptsCfg(), workflow_source=_ShaRootSource(["wf"]),
        )
        a = service.load_flow("lightcycle/wf@aaa")
        b = service.load_flow("lightcycle/wf@bbb")

        self.assertIsNot(a, b)
        self.assertIs(a, service.load_flow("lightcycle/wf@aaa"))

    def test_different_workflow_names_do_not_share_an_entry(self):
        service = FlowService(
            FakeFs(METAS),
            FakeStore(),
            config=_PromptsCfg(),
            workflow_source=_WFSource(["wf-a", "wf-b"]),
        )

        self.assertIsNot(
            service.load_flow("lightcycle/wf-a@abc"), service.load_flow("lightcycle/wf-b@abc"),
        )

    def test_an_unknown_workflow_raises_every_time(self):
        service = FlowService(
            FakeFs(METAS, workflow={"known": graph_text_from_metas(METAS)}), FakeStore(),
        )

        for _ in range(2):
            with self.assertRaises(ValueError):
                service.load_flow("unknown")


class _CountingFs(FakeFs):
    def __init__(self, metas):
        super().__init__(metas)
        self.parse_calls = []

    def parse_step(self, role, root=None):
        self.parse_calls.append((role, root))
        return super().parse_step(role, root)


class TestParsedStepPromptsAreCached(unittest.TestCase):
    def test_two_load_flow_calls_parse_each_role_once(self):
        fs = _CountingFs(METAS)
        service = FlowService(fs, FakeStore())

        service.load_flow()
        service.load_flow()

        self.assertEqual(len(fs.parse_calls), len(METAS))

    def test_clear_cache_makes_the_next_load_parse_again(self):
        fs = _CountingFs(METAS)
        service = FlowService(fs, FakeStore())

        service.load_flow()
        service.clear_cache()
        service.load_flow()

        self.assertEqual(len(fs.parse_calls), 2 * len(METAS))

    def test_different_roots_do_not_share_an_entry(self):
        fs = _CountingFs(METAS)
        service = FlowService(fs, FakeStore())

        service._parse_step("coder", "/a")
        service._parse_step("coder", "/b")
        service._parse_step("coder", ["/a", "/p"])
        service._parse_step("coder", ["/a", "/p"])

        self.assertEqual(len(fs.parse_calls), 3)


if __name__ == "__main__":
    unittest.main()


class TestRoleMetasResolveEngineFragments(unittest.TestCase):
    def test_bundle_step_include_of_an_engine_fragment_does_not_raise(self):
        import os
        import tempfile

        from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter

        bundle, prompts = tempfile.mkdtemp(), tempfile.mkdtemp()
        for root, relpath, text in (
            (bundle, "steps/a.md", "---\nmodel: sonnet\n---\n@include plain-language\n"),
            (prompts, "fragments/plain-language.md", "the rule\n"),
        ):
            path = os.path.join(root, relpath)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)

        class _Cfg(_RefCfg):
            def prompts_root(self):
                return prompts

        class _Source(_WFSource):
            def pinned_bundle(self, origin, sha):
                return bundle

        flow = FlowService(
            WorkflowBundleAdapter(), FakeStore(), config=_Cfg(), workflow_source=_Source(["w"]),
        )
        self.assertEqual(flow.role_metas("lightcycle/w@abc"), {"a": {"model": "sonnet"}})
