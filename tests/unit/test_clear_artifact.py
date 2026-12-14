import json
import unittest

from lightcycle import cli
from lightcycle.application.errors import UseCaseError
from lightcycle.application.work.clear_artifact import ClearArtifactInput, ClearArtifactUseCase
from lightcycle.application.work.item_outputs import ItemOutputs
from lightcycle.application.work.step_inputs import StepInputs
from lightcycle.domain.work import State
from tests.support.fake_store import FakeStore
from tests.unit.test_cmd_source_links import _Container, call


class _Flow:
    def meta_for_step(self, stage, name=None):
        return {"produces": {"pr-outcome": "optional"}}

    def workflow_for(self, node):
        return "wf"


class _FailingStore(FakeStore):
    fail_snapshot_writes = False

    def save_step_inputs(self, step, frozen_at, body):
        if self.fail_snapshot_writes:
            raise RuntimeError("disk full")
        super().save_step_inputs(step, frozen_at, body)


class TestClearArtifact(unittest.TestCase):
    def setUp(self):
        self._use(FakeStore())

    def _use(self, store):
        self.store = store
        cli.set_container(_Container(store))
        self.flow = _Flow()
        self.item = store.create_item("t", "d", shortcode="LC", workflow="wf")
        self.outputs = ItemOutputs(store, self.flow)
        self.inputs = StepInputs(store, self.flow, self.outputs, now=lambda: "2026-01-01T00:00:00")

    def _clear(self, node, atype, label=None, worker=False, step=None):
        return ClearArtifactUseCase(self.store, self.flow).execute(
            ClearArtifactInput(node=node, atype=atype, label=label, worker=worker, step=step))

    def _refused(self, node, atype, **kw):
        with self.assertRaises(UseCaseError) as cm:
            self._clear(node, atype, **kw)
        return str(cm.exception)

    def _step(self, stage="build", item=None, previous=None, pass_id=None):
        step = self.store.create_step(
            stage=stage, role="agent", item=item or self.item, previous=previous)
        if pass_id:
            self.store.set_step_pass(step, pass_id)
        return step

    def _two_passes(self):
        first_pass = self.store.open_pass(self.item)
        first = self._step(pass_id=first_pass)
        self.store.add_artifact(first, "pr-outcome", "old")
        self.store.close_pass(first_pass)
        second = self._step(pass_id=self.store.open_pass(self.item))
        self.store.add_artifact(second, "pr-outcome", "none")
        return first, second

    def _rows(self, node):
        return [(a.type, a.label, a.value) for a in self.store.item_artifacts(node)]

    def _current(self):
        outputs = self.outputs.for_item(self.item)
        return [
            (e.name, e.value, [h.value for h in outputs.history_of(e)])
            for e in outputs.artifacts
        ]

    def test_clearing_an_item_artifact_removes_it(self):
        self.store.add_artifact(self.item, "design", "d")
        self.store.add_artifact(self.item, "findings", "f")
        self.assertEqual(len(self._rows(self.item)), 2)

        self.assertEqual(self._clear(self.item, "design"), (self.item,))

        self.assertEqual(self._rows(self.item), [("findings", None, "f")])

    def test_clearing_an_output_through_the_item_removes_every_version(self):
        first, second = self._two_passes()
        self.store.add_artifact(first, "note", "a record")
        self.assertEqual(self._current(), [("pr-outcome", "none", ["old"])])

        self.assertEqual(self._clear(self.item, "pr-outcome"), tuple(sorted((first, second))))

        self.assertEqual(self._current(), [])
        self.assertEqual(self._rows(first), [("note", None, "a record")])

    def test_clearing_on_a_step_leaves_the_earlier_version_current(self):
        _first, second = self._two_passes()
        self.assertEqual(self._current(), [("pr-outcome", "none", ["old"])])

        self.assertEqual(self._clear(second, "pr-outcome"), (second,))

        self.assertEqual(self._current(), [("pr-outcome", "old", [])])

    def test_clear_is_by_label(self):
        for label in (None, "x"):
            with self.subTest(label=label):
                self._use(FakeStore())
                self.store.add_artifact(self.item, "design", "plain")
                self.store.add_artifact(self.item, "design", "labelled", label="x")
                self.assertEqual(len(self._rows(self.item)), 2)

                self._clear(self.item, "design", label=label)

                survivor = "x" if label is None else None
                self.assertEqual([r[1] for r in self._rows(self.item)], [survivor])

    def test_clearing_an_absent_type_is_refused(self):
        rc, _out, err = call(cli.cmd_attach, self.item, "spec", "--clear")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "'%s' has no 'spec' artifact to clear\n" % self.item)

        rc, _out, err = call(cli.cmd_attach, self.item, "spec", "--clear", "--label", "x")
        self.assertEqual(rc, 1)
        self.assertEqual(err, "'%s' has no 'spec' artifact labeled 'x' to clear\n" % self.item)

        self.assertEqual(self._refused("LC-999", "spec"), "unknown node 'LC-999'")

    def test_a_step_record_is_not_cleared_through_the_item(self):
        step = self._step()
        self.store.add_artifact(step, "note", "a record")
        self.assertEqual(len(self._rows(step)), 1)

        self.assertEqual(
            self._refused(self.item, "note"),
            "'%s' has no 'note' artifact to clear" % self.item)
        self.assertEqual(len(self._rows(step)), 1)

        self.assertEqual(self._clear(step, "note"), (step,))
        self.assertEqual(self._rows(step), [])

    def test_a_field_that_is_not_an_artifact_is_refused(self):
        rid = self.store.open_run(self.item, self.store.open_pass(self.item), "code")
        self.store.set_branch(rid, "feat/x")
        self.store.set_pr(rid, "https://github.com/acme/widget/pull/1")
        self.store.set_comments_handled_through(rid, "2026-01-01T00:00:00Z")
        self.store.add_artifact(self.item, "repo", "acme/widget")
        self.store.add_artifact(self.item, "caused-by", "LC-1")
        self.store.add_artifact(self.item, "found-by", "audit")
        run = self.store.get_run(rid).as_dict()
        rows = self._rows(self.item)
        repo = self.store.get_item(self.item).repo
        self.assertEqual(len(rows), 2)
        self.assertEqual(repo, "acme/widget")

        link = "'%s' is set when creating or editing an item: use `lc set <item> --unset %s`"
        expected = {
            "pr": "'pr' is a phase-run field, not an artifact; it cannot be cleared",
            "branch": "'branch' is a phase-run field, not an artifact; it cannot be cleared",
            "comments-handled":
                "'comments-handled' is a phase-run field, not an artifact; it cannot be cleared",
            "repo": "'repo' is a field of the item, not an artifact; it cannot be cleared",
            "caused-by": link % ("caused-by", "caused-by"),
            "found-by": link % ("found-by", "found-by"),
        }
        for atype, message in expected.items():
            with self.subTest(atype=atype):
                self.assertEqual(self._refused(self.item, atype), message)

        self.assertEqual(self.store.get_run(rid).as_dict(), run)
        self.assertEqual(self._rows(self.item), rows)
        self.assertEqual(self.store.get_item(self.item).repo, repo)

    def test_a_worker_may_clear_only_on_its_own_item(self):
        first, second = self._two_passes()
        other_item = self.store.create_item("other", "d", shortcode="LC", workflow="wf")
        foreign = self._step(item=other_item)
        mine = self._step()

        self.assertEqual(
            self._refused(self.item, "pr-outcome", worker=True, step=foreign),
            "a worker may clear only artifacts on its own item; '%s' is not on it" % self.item)
        self.assertEqual(
            self._refused(second, "pr-outcome", worker=True, step=foreign),
            "a worker may clear only artifacts on its own item; '%s' is not on it" % second)
        for step in (None, "LC-999", self.item):
            self.assertEqual(
                self._refused(self.item, "pr-outcome", worker=True, step=step),
                "cannot tell which step this worker is running, so nothing was cleared")
        self.assertEqual(self._current(), [("pr-outcome", "none", ["old"])])

        self.assertEqual(
            self._clear(first, "pr-outcome", worker=True, step=mine), (first,))
        self.assertEqual(self._current(), [("pr-outcome", "none", [])])

    def test_a_worker_may_not_clear_an_internal_row(self):
        mine = self._step()
        self.store.add_artifact(self.item, "hold", "h", internal=True)
        self.assertEqual(len(self._rows(self.item)), 1)

        self.assertEqual(
            self._refused(self.item, "hold", worker=True, step=mine),
            "'hold' is internal on %s; a worker may not clear it" % self.item)
        self.assertEqual(len(self._rows(self.item)), 1)

        self._clear(self.item, "hold")
        self.assertEqual(self._rows(self.item), [])

    def test_a_clear_that_fails_part_way_removes_nothing(self):
        self._use(_FailingStore())
        self.store.add_artifact(self.item, "design", "d")
        gate = self._step(stage="gate")
        self.inputs.freeze(self.store.get_node(gate))
        self.assertEqual(len(self._rows(self.item)), 1)
        self.store.fail_snapshot_writes = True

        with self.assertRaises(RuntimeError):
            self._clear(self.item, "design")

        self.assertEqual(self._rows(self.item), [("design", None, "d")])

    def test_clear_takes_only_label(self):
        self.store.add_artifact(self.item, "design", "d")
        for extra in (["--replace"], ["--internal"], ["--kind", "x"]):
            with self.subTest(extra=extra):
                rc, _out, err = call(cli.cmd_attach, self.item, "design", "--clear", *extra)
                self.assertEqual(rc, 1)
                self.assertEqual(
                    err, "--clear takes only --label; drop --replace, --internal and --kind\n")
                self.assertEqual(self._rows(self.item), [("design", None, "d")])

    def test_clear_prints_the_nodes_it_removed_from(self):
        self.store.add_artifact(self.item, "design", "d")
        self.store.add_artifact(self.item, "design", "e", label="x")

        rc, out, err = call(cli.cmd_attach, self.item, "design", "--clear")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            out, "cleared 'design' on %s (removed from %s)\n" % (self.item, self.item))

        rc, out, err = call(cli.cmd_attach, self.item, "design", "--clear", "--label", "x")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            out, "cleared 'design' labeled 'x' on %s (removed from %s)\n" % (self.item, self.item))

    def test_a_gate_already_open_no_longer_reads_a_cleared_artifact(self):
        build = self._step()
        self.store.add_artifact(build, "pr-outcome", "none")
        self.store.complete_node(build, "done")
        gate = self._step(stage="gate", previous=build)
        self.store.update_state(gate, State.WAITING)
        self.inputs.freeze(self.store.get_node(gate))
        before = self.inputs.read(self.store.get_node(gate))
        self.assertEqual([e["value"] for e in before["item"]], ["none"])
        self.assertEqual([e["value"] for e in before["previous"]["outputs"]], ["none"])

        self._clear(self.item, "pr-outcome")

        after = self.inputs.read(self.store.get_node(gate))
        self.assertEqual(after["item"], [])
        self.assertEqual(after["previous"]["outputs"], [])
        self.assertEqual(after["frozen_at"], before["frozen_at"])
        self.assertTrue(after["frozen"])

    def test_a_closed_step_and_a_running_step_keep_their_frozen_inputs(self):
        self.store.add_artifact(self.item, "design", "d")
        closed = self._step(stage="gate")
        running = self._step(stage="review")
        for step in (closed, running):
            self.inputs.freeze(self.store.get_node(step))
        self.store.complete_node(closed, "done")
        self.store.assign(running, "w1")
        self.assertEqual(self.store.get_node(running).state, State.RUNNING)
        before = [self.store.step_inputs(s) for s in (closed, running)]
        for _frozen_at, body in before:
            self.assertEqual([e["value"] for e in json.loads(body)["item"]], ["d"])

        self._clear(self.item, "design")

        self.assertEqual([self.store.step_inputs(s) for s in (closed, running)], before)


if __name__ == "__main__":
    unittest.main()
