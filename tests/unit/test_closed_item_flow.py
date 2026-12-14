import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from lightcycle import cli
from lightcycle.adapters.tui.hub_render import _workflow_text
from lightcycle.adapters.workflow_bundle import WorkflowBundleAdapter
from lightcycle.adapters.workflow_source import WorkflowSourceAdapter
from lightcycle.application.feedback import RetroInput, RetroUseCase
from lightcycle.application.services.closed_item_flow import ClosedItemFlowService
from lightcycle.application.work import ShowNodeInput, ShowNodeUseCase
from lightcycle.config import Config
from lightcycle.container import Container
from tests.support.fake_store import FakeStore
from tests.support.screen_render import capture

INSTALLED = "o/w@new"
GONE = "o/w@0ld"
UNINSTALLED = "p/w@0ld"
PR = "https://github.com/x/y/pull/1"
BRANCH = "feat/closed"

_WORKFLOW = """\
entry: write-code
edges:
  write-code  done
phase:
  write-code  code
signals:
  write-code  finished  done
"""

_STEP = """\
---
step: write-code
produces:
  findings: optional
---

Write the code.
"""


def _write(root, relative, text):
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class _Rig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Config(
            environ={"LC_HOME": tmp.name, "LC_CONFIG": os.path.join(tmp.name, "config")})
        installed = os.path.join(tmp.name, "workflows", "o", "new")
        _write(installed, "workflows/w.md", _WORKFLOW)
        _write(installed, "steps/write-code.md", _STEP)
        self.bundle = WorkflowBundleAdapter()
        self.source = WorkflowSourceAdapter(self.config, self.bundle)
        self.source.write_registry("o", "https://example.invalid/o", None, "new", False)
        self.store = FakeStore()
        self.flow = ClosedItemFlowService(self.bundle, self.store, self.config, self.source)

    def item(self, pin, done=True, stage="write-code"):
        item = self.store.create_item("closed", "d", workflow=pin)
        pid = self.store.open_pass(item)
        step = self.store.create_step(stage=stage, role="agent", item=item)
        self.store.set_step_pass(step, pid)
        run = self.store.open_run(item, pid, "code")
        self.store.set_pr(run, PR)
        self.store.set_branch(run, BRANCH)
        self.store.add_artifact(step, "findings", "a finding")
        self.store.complete_node(step, "done")
        if done:
            self.store.complete_node(item, "done")
        return item, step

    def node(self, node_id):
        return self.store.get_node(node_id)

    def show(self, node_id):
        return ShowNodeUseCase(self.store, self.flow).execute(ShowNodeInput(node_id)).surface

    def container(self):
        return Container(
            config=self.config, store=self.store, workflow_bundle=self.bundle,
            workflow_source=self.source)

    def run_command(self, command, *args):
        original = cli._container
        self.addCleanup(cli.set_container, original)
        cli.set_container(self.container())
        out = io.StringIO()
        with redirect_stdout(out):
            command(list(args))
        return out.getvalue()


class TestFallback(_Rig):
    def test_done_item_with_a_gone_pin_reads_the_installed_version(self):
        item, _step = self.item(GONE)
        self.assertEqual(self.flow.workflow_for(self.node(item)), INSTALLED)
        reading = self.flow.reading(self.node(item))
        self.assertEqual((reading.pinned, reading.loaded), (GONE, INSTALLED))
        self.assertTrue(reading.from_installed)
        self.assertFalse(reading.unreadable)

    def test_a_loading_pin_wins_and_a_gone_one_falls_back_in_the_same_service(self):
        older = os.path.join(self.config.data_root(), "workflows", "o", "kept")
        _write(older, "workflows/w.md", _WORKFLOW)
        _write(older, "steps/write-code.md", _STEP)
        kept, _step = self.item("o/w@kept")
        gone, _step = self.item(GONE)
        self.assertEqual(self.flow.workflow_for(self.node(kept)), "o/w@kept")
        self.assertEqual(self.flow.workflow_for(self.node(gone)), INSTALLED)
        self.assertFalse(self.flow.reading(self.node(kept)).from_installed)

    def test_an_open_item_with_a_gone_pin_does_not_fall_back(self):
        item, step = self.item(GONE, done=False)
        for node_id in (item, step):
            self.assertEqual(self.flow.workflow_for(self.node(node_id)), GONE)
            self.assertTrue(self.flow.reading(self.node(node_id)).unreadable)

    def test_a_stage_the_installed_version_lacks_is_unreadable(self):
        item, step = self.item(GONE, stage="retired-stage")
        self.assertTrue(self.flow.reading(self.node(step)).unreadable)
        self.assertTrue(self.flow.reading(self.node(item)).from_installed)

    def test_an_origin_with_no_installed_version_is_unreadable(self):
        item, _step = self.item(UNINSTALLED)
        self.assertTrue(self.flow.reading(self.node(item)).unreadable)

    def test_step_skill_is_withheld_under_fallback(self):
        _item, loading = self.item(INSTALLED)
        _item, gone = self.item(GONE)
        self.assertEqual(self.flow.step_skill(self.node(loading)), "Write the code.")
        self.assertIsNone(self.flow.step_skill(self.node(gone)))

    def test_an_item_with_no_workflow_is_neither(self):
        item, _step = self.item(None)
        reading = self.flow.reading(self.node(item))
        self.assertFalse(reading.from_installed)
        self.assertFalse(reading.unreadable)


class TestShow(_Rig):
    def test_show_step_restores_outputs_detail_and_phase(self):
        _item, step = self.item(GONE)
        surface = self.show(step)
        self.assertEqual([a["name"] for a in surface["outputs"]["artifacts"]], ["findings"])
        self.assertEqual(surface["records"], [])
        detail = {entry["key"]: entry["value"] for entry in surface["detail"]}
        self.assertEqual((detail["pr"], detail["branch"]), (PR, BRANCH))
        self.assertEqual(surface["phase"], "code")
        self.assertEqual(surface["workflow_fallback"], INSTALLED)
        self.assertIsNotNone(surface["workflow_error"])
        self.assertEqual(surface["valid_outcomes"], [])

    def test_show_item_restores_step_outputs(self):
        item, _step = self.item(GONE)
        surface = self.show(item)
        self.assertEqual([a["name"] for a in surface["outputs"]["artifacts"]], ["findings"])
        self.assertEqual(surface["workflow_fallback"], INSTALLED)

    def test_show_reports_no_fallback_when_nothing_loads(self):
        _item, step = self.item(UNINSTALLED)
        surface = self.show(step)
        self.assertIsNone(surface["workflow_fallback"])
        self.assertIsNotNone(surface["workflow_error"])

    def test_show_reads_through_the_fallback_service(self):
        _item, step = self.item(GONE)
        surface = json.loads(self.run_command(cli.cmd_show, step))
        self.assertEqual(surface["workflow_fallback"], INSTALLED)


class TestRetro(_Rig):
    def test_retro_tallies_from_the_installed_version_and_marks_each_row(self):
        loading, _step = self.item(INSTALLED)
        fallback, _step = self.item(GONE)
        unreadable, _step = self.item(UNINSTALLED)
        response = RetroUseCase(self.store, self.flow).execute(RetroInput(last=10))
        rows = {row.item.id: row for row in response.item_signals}
        for item in (loading, fallback):
            self.assertEqual(sum(rows[item].signals["finished"].values()), 1)
        self.assertEqual(rows[unreadable].signals, {})
        self.assertFalse(rows[loading].flow_reading.from_installed)
        self.assertTrue(rows[fallback].flow_reading.from_installed)
        self.assertTrue(rows[unreadable].flow_reading.unreadable)

    def test_retro_prints_which_items_fell_back_or_could_not_be_read(self):
        loading, _step = self.item(INSTALLED)
        fallback, _step = self.item(GONE)
        unreadable, _step = self.item(UNINSTALLED)
        lines = self.run_command(cli.cmd_retro, "--last", "10").split("\n")
        following = {
            item: lines[next(i for i, line in enumerate(lines)
                             if line.startswith("  %s " % item)) + 1]
            for item in (loading, fallback, unreadable)
        }
        self.assertEqual(
            following[fallback],
            "    signals read from %s: %s no longer loads" % (INSTALLED, GONE))
        self.assertEqual(
            following[unreadable], "    signals unreadable: %s no longer loads" % UNINSTALLED)
        self.assertNotIn("signals ", following[loading])


class TestHeader(_Rig):
    def test_header_text_says_fallback_or_unreadable(self):
        cases = (
            (INSTALLED, "o/w (new)"),
            (GONE, "o/w (0ld) no longer loads, read from new"),
            (UNINSTALLED, "p/w (0ld) no longer loads, flow unreadable"),
        )
        for pin, expected in cases:
            item, step = self.item(pin)
            for node_id in (item, step):
                with self.subTest(pin=pin, node=node_id):
                    self.assertEqual(_workflow_text(self.flow, self.node(node_id)), expected)

    def test_the_fallback_note_survives_a_narrow_screen(self):
        note = "lightcycle/spec-driven (abfb01d) no longer loads, read from c0ffee1"
        for width, after_stat_line in ((80, False), (140, True)):
            with self.subTest(width=width):
                frame = capture("hub#done-item-flow-fallback", (width, 30))
                rows = ["".join(s.text for s in strip) for strip in frame.strips]
                (row,) = [r for r in rows if note in r]
                self.assertEqual("Done · " in row, after_stat_line)
