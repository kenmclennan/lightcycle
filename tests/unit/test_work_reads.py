import os
import unittest

from lightcycle.application.work import (
    ActiveStepsUseCase,
    BacklogInput,
    BacklogUseCase,
    InboxInput,
    InboxUseCase,
    QueueInput,
    QueueUseCase,
    ShowNodeInput,
    ShowNodeUseCase,
    StatusUseCase,
    TraceInput,
    TraceUseCase,
)
from lightcycle.application.services.flow import FlowService
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.application.work.node_read_surface import node_read_surface
from lightcycle.application.work.project_of import short_project_label
from lightcycle.application.work.step_inputs import StepInputs
from lightcycle.domain.pool.worker import Worker
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.fake_store import FakeStore
from tests.support.step_factory import create_owned_step


def _empty_flow(store):
    return FlowService(FakeFs({}), store)


def _flow_with_step(store, step_name):
    return FlowService(FakeFs({"some-role": {"step": step_name}}), store)



def plant_pr(store, item, url, phase=None):
    pid = store.current_pass(item)
    pid = pid.id if pid else store.open_pass(item)
    rid = store.open_run(item, pid, phase)
    store.set_pr(rid, url)
    return rid


class _Workers:
    def __init__(self, workers=None):
        self._workers = workers or []

    def workers_state(self):
        return [Worker.from_state(d) for d in self._workers]


class _Config:
    def __init__(self, root="/grid"):
        self._root = root

    def data_root(self):
        return self._root


class TestShowNode(unittest.TestCase):
    def test_returns_task_view(self):
        s = FakeStore()
        tid = create_owned_step(s, "build: x", stage="build", role="agent")
        resp = ShowNodeUseCase(s, _empty_flow(s)).execute(ShowNodeInput(step=tid))
        self.assertEqual(resp.view.step.id, tid)
        self.assertIn("item_artifacts", resp.as_dict())


class TestShowNodeSteps(unittest.TestCase):
    def _shown(self, s, node):
        return ShowNodeUseCase(s, _empty_flow(s)).execute(ShowNodeInput(step=node)).as_dict()

    def test_an_item_lists_every_step_with_id_stage_state_and_outcome(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        closed = s.create_step(stage="spec-writer", role="agent", item=item)
        s.complete_node(closed, "done")
        queued = s.create_step(stage="write-code", role="agent", item=item)
        other = s.create_item("other", "a description")
        s.create_step(stage="build", role="agent", item=other)

        self.assertEqual(self._shown(s, item)["steps"], [
            {"id": closed, "stage": "spec-writer", "state": "done", "outcome": "done"},
            {"id": queued, "stage": "write-code", "state": "queued", "outcome": None},
        ])

    def test_an_item_with_no_steps_lists_an_empty_list(self):
        s = FakeStore()
        item = s.create_item("st", "a description")

        self.assertEqual(self._shown(s, item)["steps"], [])

    def test_a_step_carries_no_steps_key(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        step = s.create_step(stage="build", role="agent", item=item)

        self.assertNotIn("steps", self._shown(s, step))

    def test_an_item_carries_no_item_artifacts_key(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        s.update_metadata(item, {"artifacts": [{"type": "spec", "value": "specs/X.md"}]})

        shown = self._shown(s, item)

        self.assertEqual([a["value"] for a in shown["artifacts"]], ["specs/X.md"])
        self.assertNotIn("item_artifacts", shown)

    def test_a_step_lists_an_artifact_attached_after_its_claim_in_item_artifacts_only(self):
        s = FakeStore()
        flow = _empty_flow(s)
        item = s.create_item("st", "a description")
        step = s.create_step(stage="build", role="agent", item=item)
        StepInputs(s, flow, ItemOutputs(s, flow)).freeze(s.get_node(step))
        s.update_metadata(item, {"artifacts": [{"type": "spec-amendment", "value": "amended"}]})

        shown = self._shown(s, step)

        self.assertEqual([a["value"] for a in shown["item_artifacts"]], ["amended"])
        self.assertEqual(shown["inputs"]["item"], [])
        self.assertEqual(shown["outputs"]["artifacts"], [])


class TestShowNodeValidOutcomes(unittest.TestCase):
    def _valid(self, s, flow, sid):
        resp = ShowNodeUseCase(s, flow).execute(ShowNodeInput(step=sid))
        return node_read_surface(s, flow, resp.view, ItemOutputs(s, flow))["valid_outcomes"]

    def test_engine_step_lists_its_declared_outcomes(self):
        s = FakeStore()
        item = s.create_item("batch", "a description")
        s.label_add(item, "retro-origin")
        sid = s.create_step(stage="audit", role="agent", item=item)
        self.assertEqual(self._valid(s, _empty_flow(s), sid), ["findings", "clean"])

    def test_workflow_step_lists_exactly_its_routed_outcomes(self):
        s = FakeStore()
        metas = {"reviewer": {"step": "review", "routes": {"done": "open-pr", "rejected": "build"}}}
        flow = FlowService(FakeFs(metas), s)
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        sid = s.create_step(stage="review", role="reviewer", item=item)
        self.assertEqual(self._valid(s, flow, sid), ["done", "rejected"])

    def test_workflow_step_with_no_routes_lists_nothing(self):
        s = FakeStore()
        sid = create_owned_step(s, "build: x", stage="build", role="agent")
        self.assertEqual(self._valid(s, _flow_with_step(s, "build"), sid), [])


class TestShowNodeRoutes(unittest.TestCase):
    def _surface(self, s, flow, sid):
        resp = ShowNodeUseCase(s, flow).execute(ShowNodeInput(step=sid))
        return node_read_surface(s, flow, resp.view, ItemOutputs(s, flow))

    def test_workflow_step_shows_each_outcome_with_its_target_stage(self):
        s = FakeStore()
        metas = {"reviewer": {"step": "review", "routes": {"done": "open-pr", "rejected": "build"}}}
        flow = FlowService(FakeFs(metas), s)
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        sid = s.create_step(stage="review", role="reviewer", item=item)
        self.assertEqual(
            self._surface(s, flow, sid)["routes"], {"done": "open-pr", "rejected": "build"})

    def test_engine_step_shows_no_routes(self):
        s = FakeStore()
        item = s.create_item("batch", "a description")
        s.label_add(item, "retro-origin")
        sid = s.create_step(stage="audit", role="agent", item=item)
        self.assertEqual(self._surface(s, _empty_flow(s), sid)["routes"], {})

    def test_step_with_no_workflow_shows_no_routes(self):
        s = FakeStore()
        sid = create_owned_step(s, "build: x", stage="build", role="agent")
        self.assertEqual(self._surface(s, _flow_with_step(s, "build"), sid)["routes"], {})

    def test_step_whose_workflow_failed_to_resolve_shows_no_routes(self):
        s = FakeStore()
        item = s.create_item("st", "a description", workflow="spec-driven", shortcode="GRID")
        sid = s.create_step(stage="review", role="reviewer", item=item)

        class _Broken(FlowService):
            def resolve_selection(self, selector):
                raise ValueError("cannot resolve")

        out = self._surface(s, _Broken(FakeFs({}), s), sid)
        self.assertEqual(out["routes"], {})
        self.assertEqual(out["workflow_error"], "cannot resolve")

    def test_non_step_node_carries_no_routes(self):
        s = FakeStore()
        item = s.create_item("st", "a description")
        resp = ShowNodeUseCase(s, _empty_flow(s)).execute(ShowNodeInput(step=item))
        self.assertNotIn("routes", node_read_surface(s, _empty_flow(s), resp.view, ItemOutputs(s, _empty_flow(s))))


class TestTrace(unittest.TestCase):
    def test_assembles_story_artifacts_tasks_and_logs(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        s.add_artifact(sid, "spec", "specs/x.md")
        k = s.create_step(stage="build", role="agent", item=sid)
        workers = _Workers([{"role": "agent", "step": k, "log": "/l/k.log"}])
        resp = TraceUseCase(s, workers, FakeFs(), _Config()).execute(TraceInput(item=sid))
        self.assertEqual(resp.item.id, sid)
        self.assertEqual(resp.artifacts[0].type, "spec")
        self.assertEqual(resp.steps[0].id, k)
        self.assertEqual(resp.steps[0].log, "/l/k.log")

    def test_the_trace_json_item_block_carries_prs_and_prs_merged(self):
        s = FakeStore()
        sid = s.create_item("st", "d")
        pid = s.open_pass(sid)
        rid = s.open_run(sid, pid, "code")
        s.set_pr(rid, "https://github.com/a/b/pull/3")
        s.close_run(rid, "merged")
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))
        item = resp.as_dict()["item"]
        self.assertEqual((item["prs"], item["prs_merged"]), (1, 1))

    def test_step_artifacts_appear_under_their_step_in_the_trace(self):
        s = FakeStore()
        sid = s.create_item("st", "d")
        k = s.create_step(stage="audit", role="agent", item=sid)
        s.add_artifact(k, "findings", "the digest")
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))
        self.assertEqual(
            resp.as_dict()["steps"][0]["artifacts"][0]["type"], "findings")
        self.assertEqual(
            resp.as_dict()["steps"][0]["artifacts"][0]["value"], "the digest")

    def test_a_steps_api_calls_reach_the_trace_text_and_json(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        metered = s.create_step(stage="build", role="agent", item=sid)
        s.create_step(stage="review", role="agent", item=sid)
        s.record_gh_calls("sp-1", metered, 6)
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))
        self.assertEqual([t.api_calls for t in resp.steps], [6, None])
        self.assertEqual([t["api_calls"] for t in resp.as_dict()["steps"]], [6, None])

    def test_step_role_survives_to_the_trace(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        s.create_step(stage="build", role="agent", item=sid)
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))
        self.assertEqual(resp.steps[0].role, "agent")

    def test_human_role_survives_to_the_trace_unchanged(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        s.create_step(stage="ready-merge", role="human", item=sid)
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))
        self.assertEqual(resp.steps[0].role, "human")

    def test_resolves_log_from_disk_when_registry_entry_is_pruned(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        k = s.create_step(stage="build", role="agent", item=sid)
        s.assign(k, "sp1")
        root = "/grid"
        log_path = os.path.join(root, "logs", "worker-agent-sp1.log")
        resp = TraceUseCase(s, _Workers([]), FakeFs(files={log_path: b"log\n"}), _Config(root=root)).execute(TraceInput(item=sid))
        self.assertEqual(resp.steps[0].log, log_path)

    def test_resolves_no_log_when_pruned_and_nothing_on_disk(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        k = s.create_step(stage="build", role="agent", item=sid)
        s.assign(k, "sp1")
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config(root="/grid")).execute(TraceInput(item=sid))
        self.assertIsNone(resp.steps[0].log)

    def test_resolves_no_log_for_a_step_never_claimed(self):
        s = FakeStore()
        sid = s.create_item("st", "a description")
        s.create_step(stage="build", role="agent", item=sid)
        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config(root="/grid")).execute(TraceInput(item=sid))
        self.assertIsNone(resp.steps[0].log)


class TestSessionLogs(unittest.TestCase):
    def _resumed(self):
        s = FakeStore()
        sid = s.create_item("st", "d")
        k = s.create_step(stage="build", role="agent", item=sid)
        s.set_log(k, "/l/a.log")
        s.end_session(k, "stalled")
        s.set_log(k, "/l/b.log")
        return s, sid, k

    def test_show_lists_every_session_log(self):
        s, _sid, k = self._resumed()

        out = ShowNodeUseCase(s, _empty_flow(s)).execute(ShowNodeInput(step=k)).as_dict()

        self.assertEqual([e["log"] for e in out["logs"]], ["/l/a.log", "/l/b.log"])
        self.assertEqual([e["ended"] for e in out["logs"]], ["stalled", None])
        self.assertEqual([e["n"] for e in out["logs"]], [1, 2])

    def test_a_step_with_no_log_shows_an_empty_logs_list(self):
        s = FakeStore()
        sid = s.create_item("st", "d")
        k = s.create_step(stage="build", role="agent", item=sid)

        out = ShowNodeUseCase(s, _empty_flow(s)).execute(ShowNodeInput(step=k)).as_dict()

        self.assertEqual(out["logs"], [])

    def test_trace_json_lists_every_session_log(self):
        s, sid, _k = self._resumed()

        resp = TraceUseCase(s, _Workers([]), FakeFs(), _Config()).execute(TraceInput(item=sid))

        logs = resp.as_dict()["steps"][0]["logs"]
        self.assertEqual([e["log"] for e in logs], ["/l/a.log", "/l/b.log"])

    def _trace_text(self, s, sid):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest import mock

        from lightcycle.commands import inspect as inspect_commands

        fake = SimpleNamespace(store=s, workers=_Workers([]), fs=FakeFs(), config=_Config())
        out = io.StringIO()
        with mock.patch.object(inspect_commands, "container", lambda: fake), contextlib.redirect_stdout(out):
            inspect_commands.cmd_trace([sid])
        return out.getvalue()

    def test_trace_text_prints_one_line_per_session_beyond_the_first(self):
        s, sid, _k = self._resumed()

        text = self._trace_text(s, sid)

        session_lines = [l for l in text.splitlines() if l.strip().startswith("session ")]
        self.assertEqual(len(session_lines), 2)
        self.assertIn("/l/a.log", session_lines[0])
        self.assertIn("ended: stalled", session_lines[0])
        self.assertIn("ended: unknown", session_lines[1])

    def test_trace_text_prints_no_session_line_for_a_single_session(self):
        s = FakeStore()
        sid = s.create_item("st", "d")
        k = s.create_step(stage="build", role="agent", item=sid)
        s.set_log(k, "/l/a.log")

        text = self._trace_text(s, sid)

        self.assertNotIn("session ", text)


def _seed_mixed_store():
    s = FakeStore()
    todo_item = s.create_item("todo item", "a description")
    active_item = s.create_item("active item", "a description")
    ready = create_owned_step(s, "ready one", stage="build", role="agent")
    human = create_owned_step(s, "needs me", role="human")
    running = create_owned_step(s, "running", stage="build", role="agent")
    s.assign(running, "worker-1")
    non_steps = [todo_item, active_item]
    return s, non_steps, {"ready": ready, "human": human, "running": running}


class TestStatus(unittest.TestCase):
    def test_lanes_tasks_by_status(self):
        s = FakeStore()
        ready = create_owned_step(s, "ready one", stage="build", role="agent")
        human = create_owned_step(s, "needs me", role="human")
        running = create_owned_step(s, "running", stage="build", role="agent")
        s.assign(running, "worker-1")
        lanes = StatusUseCase(s).execute().lanes
        self.assertEqual([t.id for t in lanes["queue"]], [ready])
        self.assertEqual([t.id for t in lanes["inbox"]], [human])
        self.assertEqual([t.id for t in lanes["active"]], [running])

    def test_watched_step_leaves_the_inbox_lane_while_its_feedback_step_is_open(self):
        s = FakeStore()
        watched = create_owned_step(s, "await-merge: thing", stage="await-merge", role="human")
        fb = s.create_step(stage="handle-feedback", role="agent",
                           item=s.get_node(watched).item)
        s.set_watched_step(fb, watched)

        lanes = StatusUseCase(s).execute().lanes

        self.assertNotIn(watched, [t.id for t in lanes["inbox"]])

    def test_watched_step_returns_to_the_inbox_lane_once_its_feedback_step_closes(self):
        s = FakeStore()
        watched = create_owned_step(s, "await-merge: thing", stage="await-merge", role="human")
        fb = s.create_step(stage="handle-feedback", role="agent",
                           item=s.get_node(watched).item)
        s.set_watched_step(fb, watched)
        s.complete_node(fb, "done")

        lanes = StatusUseCase(s).execute().lanes

        self.assertIn(watched, [t.id for t in lanes["inbox"]])

    def test_dep_blocked_task_lands_in_queue(self):
        s = FakeStore()
        blocker = create_owned_step(s, "blocker", stage="build", role="agent")
        blocked = create_owned_step(s, "blocked", stage="build", role="agent", deps=[blocker])
        lanes = StatusUseCase(s).execute().lanes
        self.assertIn(blocked, [t.id for t in lanes["queue"]])
        self.assertNotIn("blocked", lanes)

    def test_lanes_contain_only_steps_never_items(self):
        s, non_steps, steps = _seed_mixed_store()
        lanes = StatusUseCase(s).execute().lanes
        self.assertEqual([t.id for t in lanes["queue"]], [steps["ready"]])
        self.assertEqual([t.id for t in lanes["inbox"]], [steps["human"]])
        self.assertEqual([t.id for t in lanes["active"]], [steps["running"]])
        all_lane_ids = {t.id for lane in lanes.values() for t in lane}
        for non_step in non_steps:
            self.assertNotIn(non_step, all_lane_ids)


class TestActiveTasks(unittest.TestCase):
    def test_returns_only_in_progress(self):
        s = FakeStore()
        create_owned_step(s, "waiting", stage="build", role="agent")
        running = create_owned_step(s, "running", stage="build", role="agent")
        s.assign(running, "worker-1")
        self.assertEqual([t.id for t in ActiveStepsUseCase(s).execute().steps], [running])

    def test_active_contains_only_steps_never_items(self):
        s, non_steps, steps = _seed_mixed_store()
        result_ids = [t.id for t in ActiveStepsUseCase(s).execute().steps]
        self.assertEqual(result_ids, [steps["running"]])
        for non_step in non_steps:
            self.assertNotIn(non_step, result_ids)


class TestQueue(unittest.TestCase):
    def test_lists_ready_capped_at_n(self):
        s = FakeStore()
        ids = [create_owned_step(s, "t%d" % i, stage="build", role="agent") for i in range(3)]
        out = QueueUseCase(s).execute(QueueInput(n=2)).steps
        self.assertEqual(len(out), 2)
        self.assertTrue(set(t.id for t in out).issubset(set(ids)))

    def test_default_n_is_ten(self):
        s = FakeStore()
        for i in range(12):
            create_owned_step(s, "t%d" % i, stage="build", role="agent")
        self.assertEqual(len(QueueUseCase(s).execute(QueueInput()).steps), 10)

    def test_queue_contains_only_steps_never_items(self):
        s, non_steps, steps = _seed_mixed_store()
        result_ids = [t.id for t in QueueUseCase(s).execute(QueueInput()).steps]
        self.assertEqual(result_ids, [steps["ready"]])
        for non_step in non_steps:
            self.assertNotIn(non_step, result_ids)


class TestInboxPerItemWorkflow(unittest.TestCase):
    def test_each_human_step_is_classified_against_its_own_workflow(self):
        s = FakeStore()
        a_metas = {"gate": {"step": "gate", "routes": {"approve": "done", "reject": "build"}}}
        b_metas = {"gate": {"step": "gate", "routes": {"merge": "done"}}}
        fs = FakeFs(a_metas, workflows={
            "wfA": graph_text_from_metas(a_metas),
            "wfB": graph_text_from_metas(b_metas),
        })
        flow_svc = FlowService(fs, s)
        item_a = s.create_item("iA", "a description", workflow="wfA")
        a = s.create_step(stage="gate", role="human", item=item_a)
        item_b = s.create_item("iB", "a description", workflow="wfB")
        b = s.create_step(stage="gate", role="human", item=item_b)
        rows = InboxUseCase(s, flow_svc).execute(InboxInput()).rows
        outcomes = {row.step.id: row.outcomes for row in rows}
        self.assertEqual(outcomes[a], ["approve", "reject"])
        self.assertEqual(outcomes[b], ["merge"])


class TestInboxBehindMarker(unittest.TestCase):
    def test_only_the_marked_gate_carries_behind(self):
        s = FakeStore()
        marked = create_owned_step(s, "marked", stage="gate", role="human")
        plain = create_owned_step(s, "plain", stage="gate", role="human")
        s.add_artifact(marked, "behind-not-updated", "update-branch refused", internal=True)
        rows = InboxUseCase(s, _empty_flow(s)).execute(InboxInput()).rows
        behind = {row.step.id: row.behind for row in rows}
        self.assertEqual(behind, {marked: "update-branch refused", plain: None})


class TestInboxGateHold(unittest.TestCase):
    def test_only_the_held_gate_carries_held(self):
        s = FakeStore()
        held = create_owned_step(s, "held", stage="gate", role="human")
        plain = create_owned_step(s, "plain", stage="gate", role="human")
        s.add_artifact(held, "gate-hold", "wait for the stack", internal=True)
        rows = InboxUseCase(s, _empty_flow(s)).execute(InboxInput()).rows
        self.assertEqual(
            {row.step.id: row.held for row in rows}, {held: "wait for the stack", plain: None})


class TestShowNodeGateHold(unittest.TestCase):
    def test_a_held_step_lists_the_gate_hold_artifact(self):
        s = FakeStore()
        step = create_owned_step(s, "held", stage="gate", role="human")
        s.replace_artifact(step, "gate-hold", "wait", internal=True)
        flow = _empty_flow(s)
        resp = ShowNodeUseCase(s, flow).execute(ShowNodeInput(step=step))
        surface = node_read_surface(s, flow, resp.view, ItemOutputs(s, flow))
        self.assertIn(
            {"type": "gate-hold", "value": "wait", "internal": True},
            [{k: a[k] for k in ("type", "value", "internal")} for a in surface["artifacts"]],
        )


class TestInboxBacklog(unittest.TestCase):
    def _store(self):
        s = FakeStore()
        self.todo = s.create_item("todo item", "a description")
        self.gate = create_owned_step(s, "a gate", stage="review", role="human")
        return s

    def test_inbox_has_stepped_human_tasks_not_todos(self):
        s = self._store()
        resp = InboxUseCase(s, _empty_flow(s)).execute(InboxInput())
        ids = [row.step.id for row in resp.rows]
        self.assertIn(self.gate, ids)
        self.assertNotIn(self.todo, ids)

    def test_backlog_has_todos_not_stepped(self):
        s = self._store()
        ids = [
            row.step.id for row in BacklogUseCase(s, _empty_flow(s)).execute(BacklogInput()).rows
        ]
        self.assertIn(self.todo, ids)
        self.assertNotIn(self.gate, ids)

    def test_todo_item_in_backlog_appears_in_no_status_lane(self):
        s = self._store()
        backlog_ids = [
            row.step.id for row in BacklogUseCase(s, _empty_flow(s)).execute(BacklogInput()).rows
        ]
        self.assertIn(self.todo, backlog_ids)
        lanes = StatusUseCase(s).execute().lanes
        lane_ids = {t.id for lane in lanes.values() for t in lane}
        self.assertNotIn(self.todo, lane_ids)


class TestInboxProjectAndPr(unittest.TestCase):
    def _item_with_step(self, s, step_name="ready-merge", project=None, repo=None, pr=None):
        item = s.create_item("an item", "a description", project=project)
        if repo:
            s.add_artifact(item, "repo", repo)
        if pr:
            plant_pr(s, item, pr)
        tid = s.create_step(stage=step_name, role="human", item=item)
        return item, tid

    def test_service_step_with_human_role_is_an_action_not_blocked(self):
        s = FakeStore()
        _, tid = self._item_with_step(s, step_name="review-findings")
        resp = InboxUseCase(s, _empty_flow(s)).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.kind, "action")

    def test_row_project_from_item_project_field(self):
        s = FakeStore()
        _, tid = self._item_with_step(s, project="proj-a")
        resp = InboxUseCase(s, _flow_with_step(s, "ready-merge")).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.project, "proj-a")

    def test_row_project_none_when_item_has_no_project(self):
        s = FakeStore()
        _, tid = self._item_with_step(s)
        resp = InboxUseCase(s, _flow_with_step(s, "ready-merge")).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertIsNone(row.project)

    def test_row_repo_from_item_repo_artifact_independent_of_project(self):
        s = FakeStore()
        _, tid = self._item_with_step(s, project="proj-a", repo="org/repo-a")
        resp = InboxUseCase(s, _flow_with_step(s, "ready-merge")).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.repo, "org/repo-a")
        self.assertEqual(row.project, "proj-a")

    def test_row_pr_from_item_pr_artifact(self):
        s = FakeStore()
        _, tid = self._item_with_step(s, pr="https://example.com/pr/9")
        resp = InboxUseCase(s, _flow_with_step(s, "ready-merge")).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.pr, "https://example.com/pr/9")

    def test_row_pr_none_when_item_has_no_pr_artifact(self):
        s = FakeStore()
        _, tid = self._item_with_step(s)
        resp = InboxUseCase(s, _flow_with_step(s, "ready-merge")).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertIsNone(row.pr)

    def test_pr_resolves_regardless_of_step_name(self):
        s = FakeStore()
        _, tid = self._item_with_step(
            s, step_name="totally-arbitrary-step-name", pr="https://example.com/pr/3"
        )
        resp = InboxUseCase(s, _flow_with_step(s, "totally-arbitrary-step-name")).execute(
            InboxInput()
        )
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.pr, "https://example.com/pr/3")

    def test_workflow_less_service_step_classifies_from_role_without_a_default(self):
        s = FakeStore()
        tid = create_owned_step(s, "review-findings: x", stage="review-findings", role="human")
        resp = InboxUseCase(s, FlowService(FakeFs({}), s)).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.kind, "action")
        self.assertIsNone(row.pr)

    def test_row_pr_prefers_current_phase_over_earlier_phase(self):
        s = FakeStore()
        item = s.create_item("an item", "a description", workflow="wf")
        plant_pr(s, item, "https://example.com/pr/spec", "spec")
        plant_pr(s, item, "https://example.com/pr/code", "code")
        tid = s.create_step(stage="code-await-merge", role="human", item=item)
        flow = FlowService(FakeFs({"some-role": {"step": "code-await-merge", "phase": "code"}}), s)
        resp = InboxUseCase(s, flow).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.pr, "https://example.com/pr/code")

    def test_row_pr_prefers_spec_phase_at_a_spec_await_merge_step(self):
        s = FakeStore()
        item = s.create_item("an item", "a description", workflow="wf")
        plant_pr(s, item, "https://example.com/pr/code", "code")
        plant_pr(s, item, "https://example.com/pr/spec", "spec")
        tid = s.create_step(stage="spec-await-merge", role="human", item=item)
        fs = FakeFs(
            metas={"await-merge": {"step": "spec-await-merge"}},
            workflow=(
                "workspace:\n"
                "  spec-await-merge  specs\n\n"
                "phase:\n"
                "  spec-await-merge  spec\n\n"
                "nodes:\n"
                "  spec-await-merge  await-merge\n"
            ),
        )
        flow = FlowService(fs, s)
        resp = InboxUseCase(s, flow).execute(InboxInput())
        row = next(r for r in resp.rows if r.step.id == tid)
        self.assertEqual(row.pr, "https://example.com/pr/spec")

    def test_watched_step_excluded_while_its_feedback_step_is_open(self):
        s = FakeStore()
        _, watched = self._item_with_step(s, step_name="await-merge")
        item = s.get_node(watched).item
        fb = s.create_step(stage="handle-feedback", role="agent",
                            item=item)
        s.set_watched_step(fb, watched)
        resp = InboxUseCase(s, _flow_with_step(s, "await-merge")).execute(InboxInput())
        self.assertNotIn(watched, [r.step.id for r in resp.rows])

    def test_watched_step_returns_once_its_feedback_step_closes(self):
        s = FakeStore()
        _, watched = self._item_with_step(s, step_name="await-merge")
        item = s.get_node(watched).item
        fb = s.create_step(stage="handle-feedback", role="agent",
                            item=item)
        s.set_watched_step(fb, watched)
        s.complete_node(fb, "done")
        resp = InboxUseCase(s, _flow_with_step(s, "await-merge")).execute(InboxInput())
        self.assertIn(watched, [r.step.id for r in resp.rows])


class TestShortProjectLabel(unittest.TestCase):
    def test_shortens_a_slash_qualified_value(self):
        self.assertEqual(short_project_label("kenmclennan/lightcycle"), "lightcycle")

    def test_leaves_a_bare_value_unchanged(self):
        self.assertEqual(short_project_label("lightcycle"), "lightcycle")

    def test_empty_for_none(self):
        self.assertEqual(short_project_label(None), "")

    def test_empty_for_empty_string(self):
        self.assertEqual(short_project_label(""), "")


if __name__ == "__main__":
    unittest.main()


class TestRealSpecDrivenChangesRoutes(unittest.TestCase):
    def _spec_driven(self):
        from pathlib import Path

        here = Path(__file__).resolve()
        for base in here.parents:
            candidate = base / "lightcycle-workflows" / "workflows" / "spec-driven.md"
            if candidate.is_file():
                return candidate.read_text()
        self.skipTest("no sibling lightcycle-workflows checkout to read spec-driven.md from")

    def test_gates_route_changes_to_their_reworker(self):
        from lightcycle.domain.flow.graph import parse_graph
        from lightcycle.domain.flow.step_def import StepDef

        graph = parse_graph(self._spec_driven())
        self.assertEqual(StepDef.from_graph(graph, "code-await-merge").routes["changes"], "write-code")
        self.assertEqual(StepDef.from_graph(graph, "spec-await-merge").routes["changes"], "spec-writer")
