import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

import lightcycle
import lightcycle.cli as cli
from lightcycle.domain.money import Cost
from lightcycle.domain.pool import ToolUsage, UsageResume
from lightcycle.domain.work import State
from tests.support.fake_fs import FakeFs, graph_text_from_metas
from tests.support.sqlite_store_factory import make_sqlite_store, plant_legacy_db
from tests.support.step_factory import create_owned_step
from tests.support.store_contract import StoreContractBase
from lightcycle.adapters.sqlite_store import (
    _LAST_VERSION_ABLE_TO_MIGRATE_NODES_STORES, _SCHEMA_VERSION, BUSY_TIMEOUT_MS, SchemaVersionRefused,
    SqliteStore,
)
from lightcycle.application.services.flow import FlowService
from lightcycle.application.work.activate_item import ActivateItemInput, ActivateItemUseCase
from lightcycle.application.work.status import StatusUseCase
from lightcycle.config import Config
from lightcycle.container import Container
from lightcycle.ports.store import StoreError

_INSTALL = "pipx install --force git+https://github.com/kenmclennan/lightcycle@v%s"
PRE_FLOOR_INSTALL = _INSTALL % "0.2.27"
NODES_INSTALL = _INSTALL % "0.6.263"


class TestSqliteStoreContract(StoreContractBase, unittest.TestCase):
    def make_store(self, now=None):
        return make_sqlite_store(now=now)

    def make_store_with_context_artifact_types(self, types):
        return make_sqlite_store(extra_config={"context-artifact-types": " ".join(types)})


class TestSqliteStepSessions(unittest.TestCase):
    def _legacy_step(self, path):
        s = make_sqlite_store()
        step = create_owned_step(s, "x", role="agent")
        s._conn.execute("UPDATE steps SET log_path = ? WHERE id = ?", (path, step))
        s._conn.commit()
        return s, step

    def test_a_step_with_only_a_log_path_reads_as_one_session(self):
        s, step = self._legacy_step("/l/old.log")

        sessions = s.step_sessions(step)

        self.assertEqual(s._conn.execute("SELECT COUNT(*) FROM step_sessions").fetchone()[0], 0)
        self.assertEqual([(x.n, x.log_path, x.started_at, x.ended_reason) for x in sessions],
                         [(1, "/l/old.log", None, None)])

    def test_set_log_on_a_legacy_step_keeps_the_old_path_as_session_one(self):
        s, step = self._legacy_step("/l/old.log")

        s.set_log(step, "/l/new.log")

        self.assertEqual([(x.n, x.log_path) for x in s.step_sessions(step)],
                         [(1, "/l/old.log"), (2, "/l/new.log")])

    def test_removing_a_step_removes_its_sessions(self):
        s = make_sqlite_store()
        step = create_owned_step(s, "x", role="agent")
        s.set_log(step, "/l/a.log")
        s.set_log(step, "/l/b.log")
        count = "SELECT COUNT(*) FROM step_sessions WHERE step = ?"
        self.assertEqual(s._conn.execute(count, (step,)).fetchone()[0], 2)

        s.delete(step)

        self.assertEqual(s._conn.execute(count, (step,)).fetchone()[0], 0)

    def test_step_sessions_table_has_only_its_primary_key_index(self):
        s = make_sqlite_store()

        indexes = [r[1] for r in s._conn.execute("PRAGMA index_list(step_sessions)").fetchall()]

        self.assertEqual(indexes, ["sqlite_autoindex_step_sessions_1"])
        self.assertEqual(s._conn.execute("PRAGMA foreign_key_list(step_sessions)").fetchall(), [])


class TestBusyTimeout(unittest.TestCase):
    def test_the_connection_waits_for_a_lock_for_the_shared_busy_timeout(self):
        s = make_sqlite_store()
        self.assertEqual(s._conn.execute("PRAGMA busy_timeout").fetchone()[0], BUSY_TIMEOUT_MS)


class TestConsistentNodeRead(unittest.TestCase):
    def test_a_child_and_parent_closing_mid_read_never_show_the_child_open_under_a_closed_parent(self):
        from lightcycle.domain.health import fsck

        s = make_sqlite_store()
        step = create_owned_step(s, "x", role="agent")
        item = s.get_step(step).item
        writer = sqlite3.connect(s._db_path)
        original = s.all_items_including_done

        def close_child_then_parent_then_read():
            writer.execute("UPDATE steps SET state = 'done' WHERE id = ?", (step,))
            writer.commit()
            writer.execute("UPDATE items SET state = 'done' WHERE id = ?", (item,))
            writer.commit()
            return original()

        with patch.object(s, "all_items_including_done", close_child_then_parent_then_read):
            nodes = s.all_nodes_including_done()
        writer.close()

        self.assertEqual(fsck(nodes), [])


class TestHeldCommentsSchema(unittest.TestCase):
    def test_the_two_named_indexes_exist_and_there_is_no_foreign_key(self):
        s = make_sqlite_store()
        names = {
            r[0] for r in s._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'held_comments'"
            ).fetchall()
        }
        self.assertTrue({
            "idx_held_comments_step_id", "idx_held_comments_run_id_state"} <= names)
        self.assertEqual(
            s._conn.execute("PRAGMA foreign_key_list(held_comments)").fetchall(), [])

    def test_the_ledger_columns_match_the_design(self):
        s = make_sqlite_store()
        columns = [r[1] for r in s._conn.execute("PRAGMA table_info(held_comments)").fetchall()]
        self.assertEqual(columns, [
            "run_id", "key", "author", "body", "path", "line", "created_at", "state",
            "item_id", "step_id", "decided_at",
        ])

    def test_approved_holds_are_read_through_the_run_state_index(self):
        s = make_sqlite_store()
        plan = " ".join(r[-1] for r in s._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM held_comments WHERE run_id = ? AND state = ?",
            ("R-1", "approved"),
        ).fetchall())
        self.assertIn("idx_held_comments_run_id_state", plan)

    def test_an_existing_store_without_the_table_gains_it_on_reopen(self):
        s = make_sqlite_store()
        s._conn.execute("DROP TABLE held_comments")
        s._conn.commit()
        s.release()
        reopened = SqliteStore(s._config)
        self.assertTrue(reopened.file_hold("R-1", "inline:1", "m", "b", None, None, 1.0))


class TestReviewEscapesSchema(unittest.TestCase):
    def test_the_table_has_its_key_and_two_indexes_and_no_foreign_key(self):
        conn = make_sqlite_store()._conn
        columns = [r[1] for r in conn.execute("PRAGMA table_info(review_escapes)")]
        self.assertEqual(columns, [
            "trigger_step", "item", "run_id", "verdict_step", "via", "at", "note",
            "source", "authors", "comments"])
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(review_escapes)")
                   if not r[1].startswith("sqlite_autoindex")}
        self.assertEqual(indexes, {"idx_review_escapes_item", "idx_review_escapes_verdict"})
        self.assertEqual(list(conn.execute("PRAGMA foreign_key_list(review_escapes)")), [])
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], _SCHEMA_VERSION)
        self.assertEqual(_SCHEMA_VERSION, 3)

    def test_an_existing_table_without_comments_gains_it_on_reopen(self):
        s = make_sqlite_store()
        s._conn.execute("ALTER TABLE review_escapes DROP COLUMN comments")
        s._conn.execute(
            "INSERT INTO review_escapes (trigger_step, item, run_id, verdict_step, via, at, "
            "note, source, authors) VALUES ('t', 'i', 'r', 'v', 'pr-comment', "
            "'2026-10-02T10:00:00+01:00', 'n', 'unknown', NULL)")
        s._conn.commit()
        s.release()
        reopened = SqliteStore(s._config)
        (row,) = reopened.escapes_since("")
        self.assertIsNone(row.comments)
        self.assertEqual(
            reopened._conn.execute("PRAGMA user_version").fetchone()[0], 3)


class TestPrFeedbackSchema(unittest.TestCase):
    def test_the_tables_have_the_designed_columns_and_only_autoindexes(self):
        s = make_sqlite_store()

        def columns(table):
            return [r[1] for r in s._conn.execute("PRAGMA table_info(%s)" % table)]

        self.assertEqual(
            columns("pr_feedback_cutoffs"), ["pr", "cutoff", "cutoff_head", "updated_at"])
        self.assertEqual(columns("pr_pool_updates"), ["pr", "head_sha", "updated_at"])
        names = {
            r[0] for r in s._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name IN ('pr_feedback_cutoffs', 'pr_pool_updates')"
            ).fetchall()
        }
        self.assertEqual(names, {
            "sqlite_autoindex_pr_feedback_cutoffs_1", "sqlite_autoindex_pr_pool_updates_1"})
        for table in ("pr_feedback_cutoffs", "pr_pool_updates"):
            self.assertEqual(
                s._conn.execute("PRAGMA foreign_key_list(%s)" % table).fetchall(), [])

    def test_a_store_without_the_tables_regains_them_on_reopen(self):
        s = make_sqlite_store()
        s._conn.execute("DROP TABLE pr_feedback_cutoffs")
        s._conn.execute("DROP TABLE pr_pool_updates")
        s._conn.commit()
        s.release()
        reopened = SqliteStore(s._config)
        reopened.save_feedback_cutoff("pr-1", 1.0, "h0")
        reopened.record_pool_update("pr-1", "h0")
        self.assertEqual(reopened.feedback_cutoff("pr-1"), (1.0, "h0"))


class TestSqliteStoreItemStateMatchesStepRollUp(unittest.TestCase):
    def _item_with(self, shape):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        done = s.create_step(stage="done-one", role="agent", item=item)
        s.claim_ready("agent")
        s.complete_node(done, "done")
        other = {
            "queued": lambda: s.create_step(stage="x", role="agent", item=item),
            "waiting": lambda: s.create_step(stage="x", role="human", item=item),
            "running": lambda: self._running(s, item),
            "blocked": lambda: self._blocked(s, item, done),
        }[shape]()
        return s, item, other

    def _running(self, s, item):
        sid = s.create_step(stage="x", role="agent", item=item)
        s.claim_ready("agent")
        return sid

    def _blocked(self, s, item, done):
        gate = s.create_step(stage="gate", role="agent", item=item)
        sid = s.create_step(stage="x", role="agent", item=item)
        s.dep_add(sid, gate)
        return sid

    def test_item_state_equals_the_roll_up_of_its_steps_states(self):
        from lightcycle.domain.work.rollup import roll_up

        for shape in ("queued", "waiting", "running", "blocked"):
            with self.subTest(shape=shape):
                s, item, _ = self._item_with(shape)
                step_states = [st.state for st in s.children(item) if st.type == "step"]
                self.assertEqual(s.get_item(item).state, roll_up(step_states))

    def test_an_item_with_no_steps_rolls_up_to_backlogged(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        self.assertEqual(s.get_item(item).state, State.BACKLOGGED)


class TestSqliteStoreNarrowReads(unittest.TestCase):
    def _mixed_item(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        done = s.create_step(stage="a", role="agent", item=item)
        s.claim_ready("agent")
        s.complete_node(done, "done")
        s.create_step(stage="b", role="agent", item=item)
        running = s.create_step(stage="c", role="agent", item=item)
        s.claim_ready("agent")
        gate = s.create_step(stage="gate", role="agent", item=item)
        blocked = s.create_step(stage="d", role="agent", item=item)
        s.dep_add(blocked, gate)
        s.create_step(stage="e", role="human", item=item)
        s.add_artifact(item, "repo", "kenmclennan/lightcycle")
        return s, item, running

    def test_item_fields_equal_the_matching_get_item_fields(self):
        s, item, _ = self._mixed_item()
        empty = s.create_item("bare", "no steps", shortcode="BARE")
        for item_id in (item, empty):
            with self.subTest(item=item_id):
                got = s.item_fields(item_id)
                full = s.get_item(item_id)
                self.assertEqual(
                    (got.id, got.title, got.description, got.repo, got.workflow),
                    (full.id, full.title, full.description, full.repo, full.workflow),
                )

    def test_step_stamps_return_one_stamp_per_step_with_the_closed_or_created_time(self):
        s, item, _ = self._mixed_item()
        steps = [st for st in s.children(item) if st.type == "step"]
        stamps = {st.id: st for st in s.step_stamps(item)}

        self.assertEqual(set(stamps), {st.id for st in steps})
        for st in steps:
            self.assertEqual(stamps[st.id].at, st.closed_at or st.created_at)
            self.assertEqual(stamps[st.id].stage, st.stage)
            self.assertEqual(stamps[st.id].pass_id, st.pass_id)

    def test_an_item_with_no_steps_has_no_stamps(self):
        s = make_sqlite_store()
        item = s.create_item("bare", "no steps", shortcode="BARE")

        self.assertEqual(s.step_stamps(item), [])

    def test_item_fields_on_an_unknown_id_raises_not_found(self):
        from lightcycle.ports.store import NodeNotFoundError

        with self.assertRaises(NodeNotFoundError):
            make_sqlite_store().item_fields("NOPE")


class TestSqliteStoreCompletionSuccessor(unittest.TestCase):
    def _spec(self, item, previous):
        from lightcycle.domain.work.node_spec import NodeSpec

        return NodeSpec(stage="next", role="agent", item=item, previous=previous)

    def test_completing_a_step_with_no_open_successor_creates_the_next_step(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "d", shortcode="GRID")
        first = s.create_step(stage="a", role="agent", item=item)

        ok, new_id = s.complete_step_atomic(first, "done", None, self._spec(item, first))

        self.assertTrue(ok)
        self.assertIsNotNone(new_id)

    def test_an_open_successor_suppresses_a_second_next_step(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "d", shortcode="GRID")
        first = s.create_step(stage="a", role="agent", item=item)
        s.create_step(stage="b", role="agent", item=item, previous=first)

        ok, new_id = s.complete_step_atomic(first, "done", None, self._spec(item, first))

        self.assertTrue(ok)
        self.assertIsNone(new_id)

    def test_a_done_successor_does_not_suppress_the_next_step(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "d", shortcode="GRID")
        first = s.create_step(stage="a", role="agent", item=item)
        later = s.create_step(stage="b", role="agent", item=item, previous=first)
        s.complete_node(later, "done")

        ok, new_id = s.complete_step_atomic(first, "done", None, self._spec(item, first))

        self.assertTrue(ok)
        self.assertIsNotNone(new_id)


class TestSqliteStoreRoundtrips(unittest.TestCase):
    def _store(self):
        return make_sqlite_store()

    def test_create_task_roundtrips_structured_attrs(self):
        s = self._store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        tid = s.create_step(stage="build", role="agent", item=item)
        t = s.get_step(tid)
        self.assertEqual((t.role, t.stage, t.item), ("agent", "build", item))
        self.assertEqual(t.state, State.QUEUED)

    def test_claim_and_close_map_status(self):
        s = self._store()
        create_owned_step(s, "build: x", stage="build", role="agent")
        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.state, State.RUNNING)
        s.complete_node(claimed.id, "done")
        self.assertEqual(s.get_node(claimed.id).state, "done")
        self.assertEqual(s.get_node(claimed.id).outcome, "done")

    def test_story_artifacts_roundtrip(self):
        s = self._store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "specs/foo.md", "the spec")
        arts = s.item_artifacts(sid)
        self.assertEqual(
            (arts[0].type, arts[0].value, arts[0].label), ("spec", "specs/foo.md", "the spec")
        )

    def test_ready_reflects_deps_and_closes(self):
        s = self._store()
        blocker = create_owned_step(s, "blocker", role="agent")
        blocked = create_owned_step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        ready = [t.id for t in s.ready_steps()]
        self.assertIn(blocker, ready)
        self.assertNotIn(blocked, ready)
        s.complete_node(blocker, "done")
        self.assertIn(blocked, [t.id for t in s.ready_steps()])

    def test_status_queue_lane_reflects_open_blocker(self):
        s = self._store()
        blocker = create_owned_step(s, "blocker", role="agent")
        blocked = create_owned_step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        lanes = StatusUseCase(s).execute().lanes
        self.assertNotIn("blocked", lanes)
        queued = {t.id: t for t in lanes["queue"]}
        self.assertIn(blocked, queued)
        self.assertTrue(queued[blocked].blocked_by)
        self.assertIn(blocker, queued)
        s.complete_node(blocker, "done")
        lanes = StatusUseCase(s).execute().lanes
        queued = {t.id: t for t in lanes["queue"]}
        self.assertIn(blocked, queued)
        self.assertFalse(queued[blocked].blocked_by)

    def test_tasks_closed_since_returns_closed_tasks_on_or_after_date(self):
        s = self._store()
        tid = create_owned_step(s, "build: x", stage="build", role="agent")
        s.complete_node(tid, "done")
        results = s.nodes_closed_since("2000-01-01")
        self.assertIn(tid, [t.id for t in results])

    def test_tasks_closed_since_excludes_open_tasks(self):
        s = self._store()
        create_owned_step(s, "open step", role="agent")
        results = s.nodes_closed_since("2000-01-01")
        self.assertEqual(results, [])

    def test_tasks_closed_since_excludes_stories(self):
        s = self._store()
        sid = s.create_item("closed item", "a description", shortcode="GRID")
        s.complete_node(sid, "merged")
        results = s.nodes_closed_since("2000-01-01")
        self.assertNotIn(sid, [t.id for t in results])

    def test_closed_unretroed_items_returns_closed_items(self):
        s = self._store()
        sid = s.create_item("closed item", "a description", shortcode="GRID")
        s.complete_node(sid, "merged")
        self.assertIn(sid, [t.id for t in s.closed_unretroed_items()])

    def test_closed_unretroed_items_excludes_open_and_retroed_and_origin(self):
        s = self._store()
        s.create_item("open item", "a description", shortcode="GRID")
        retroed = s.create_item("retroed item", "a description", shortcode="GRID")
        s.complete_node(retroed, "merged")
        s.label_add(retroed, "retroed")
        origin = s.create_item("origin item", "a description", shortcode="GRID")
        s.complete_node(origin, "merged")
        s.label_add(origin, "retro-origin")
        ids = [t.id for t in s.closed_unretroed_items()]
        self.assertNotIn(retroed, ids)
        self.assertNotIn(origin, ids)

    def test_closed_unretroed_passes_returns_a_closed_pass_of_a_still_open_item(self):
        s = self._store()
        item = s.create_item("looping item", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        s.close_pass(pid)
        self.assertIn(pid, [p.id for p in s.closed_unretroed_passes()])

    def test_closed_unretroed_passes_excludes_closed_item_open_retroed_and_origin(self):
        s = self._store()

        closed_item = s.create_item("closed item", "a description", shortcode="GRID")
        closed_item_pass = s.open_pass(closed_item)
        s.close_pass(closed_item_pass)
        s.complete_node(closed_item, "merged")

        open_item = s.create_item("open item", "a description", shortcode="GRID")
        open_pass = s.open_pass(open_item)

        retroed_item = s.create_item("retroed pass item", "a description", shortcode="GRID")
        retroed_pass = s.open_pass(retroed_item)
        s.close_pass(retroed_pass)
        s.label_add(retroed_pass, "retroed")

        origin_item = s.create_item("origin pass item", "a description", shortcode="GRID")
        origin_pass = s.open_pass(origin_item)
        s.close_pass(origin_pass)
        s.label_add(origin_pass, "retro-origin")

        ids = [p.id for p in s.closed_unretroed_passes()]
        self.assertNotIn(closed_item_pass, ids)
        self.assertNotIn(open_pass, ids)
        self.assertNotIn(retroed_pass, ids)
        self.assertNotIn(origin_pass, ids)

    def test_last_n_closed_items_returns_closed_items(self):
        s = self._store()
        first = s.create_item("first", "a description", shortcode="GRID")
        s.complete_node(first, "merged")
        second = s.create_item("second", "a description", shortcode="GRID")
        s.complete_node(second, "merged")
        results = s.last_n_closed_items(1)
        self.assertEqual(len(results), 1)

    def test_last_n_closed_items_excludes_open_items(self):
        s = self._store()
        s.create_item("open item", "a description", shortcode="GRID")
        results = s.last_n_closed_items(10)
        self.assertEqual(results, [])

    def test_last_n_closed_items_excludes_nested_steps(self):
        s = self._store()
        item = s.create_item("item", "a description", shortcode="GRID")
        step = s.create_step(item=item)
        s.complete_node(step, "done")
        s.complete_node(item, "merged")
        result_ids = [t.id for t in s.last_n_closed_items(10)]
        self.assertIn(item, result_ids)
        self.assertNotIn(step, result_ids)

    def test_all_tasks_returns_many(self):
        s = self._store()
        created = [create_owned_step(s, "step %d" % i, role="agent") for i in range(51)]
        result_ids = {t.id for t in s.all_nodes()}
        for tid in created:
            self.assertIn(tid, result_ids)

    def test_edit_keeps_a_steps_id_and_everything_hanging_off_it(self):
        s = self._store()
        item = s.create_item("item", "a description", shortcode="GRID")
        blocker = s.create_step(item=item)
        step = s.create_step(item=item)
        s.dep_add(step, blocker)
        s.label_add(step, "retro-origin")

        new_id = s.edit_node(step)

        self.assertEqual(new_id, step)
        self.assertEqual(s.get_step(step).item, item)
        self.assertEqual(s.get_step(step).blocked_by, [blocker])
        labels = [
            row[0] for row in s._conn.execute(
                "SELECT label FROM labels WHERE node_id = ?", (step,)
            ).fetchall()
        ]
        self.assertIn("retro-origin", labels)

    def test_activate_item_use_case_files_the_entry_step_under_the_item(self):
        s = self._store()
        metas = {"coder": {"model": "sonnet", "step": "build", "routes": {"done": "review"}}}
        workflow = graph_text_from_metas(metas, entry="build")
        flow = FlowService(FakeFs(metas, workflow=workflow), s)

        item = s.create_item("add refunds", "a description", shortcode="GRID")
        resp = ActivateItemUseCase(s, flow, None, None, scaffold=None).execute(
            ActivateItemInput(item=item, workflow="standard")
        )

        self.assertEqual(s.get_node(item).state, State.QUEUED)
        self.assertEqual(s.get_node(resp.step).item, item)

    def test_cmd_set_backlog_links_the_resolved_backlog_to_the_item(self):
        s = self._store()
        cli.set_container(Container(store=s))
        item = s.create_item("owning item", "a description", shortcode="GRID")
        backlog_item = s.create_item("a backlog todo", "a description", shortcode="GRID")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.cmd_set([item, "--backlog", backlog_item]) or 0
        self.assertEqual(rc, 0, err.getvalue())

        arts = s.item_artifacts(item)
        self.assertTrue(
            any(a.type == "resolves" and a.value == backlog_item for a in arts)
        )


class TestSqliteStoreLegacyArtifactTypeMigration(unittest.TestCase):
    def _count(self, store, atype):
        return store._conn.execute(
            "SELECT count(*) FROM artifacts WHERE atype = ?", (atype,)
        ).fetchone()[0]

    def test_reopening_a_schema_2_store_deletes_brief_design_and_backlog_artifacts_only(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        for atype in ("brief", "design", "backlog", "pr"):
            s._conn.execute(
                "INSERT INTO artifacts (item_id, atype, value) VALUES (?, ?, ?)",
                (item, atype, "v"),
            )
        s._conn.execute("PRAGMA user_version = 2")
        s._conn.commit()
        s.release()

        reopened = SqliteStore(config)

        for atype in ("brief", "design", "backlog"):
            self.assertEqual(self._count(reopened, atype), 0)
        self.assertEqual(self._count(reopened, "pr"), 1)
        self.assertEqual(reopened._conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_a_brief_attached_at_schema_3_survives_reopening(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.add_artifact(item, "brief", "lightcycle/X-brief.md")
        s.release()
        first = SqliteStore(config)
        first.release()

        second = SqliteStore(config)

        briefs = [a for a in second.item_artifacts(item) if a.type == "brief"]
        self.assertEqual([a.value for a in briefs], ["lightcycle/X-brief.md"])

    def test_reopening_a_schema_3_store_keeps_design_and_backlog_artifacts(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.add_artifact(item, "design", "d")
        s.add_artifact(item, "backlog", "b")
        s.release()

        reopened = SqliteStore(config)

        self.assertEqual(self._count(reopened, "design"), 1)
        self.assertEqual(self._count(reopened, "backlog"), 1)


class TestSqliteStoreAbandonedDispositionMigration(unittest.TestCase):
    def _reopen(self, config):
        return SqliteStore(config)

    def test_a_legacy_aborted_disposition_is_migrated_to_abandoned_on_reopen(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.complete_node(item, "wontfix", disposition="aborted")
        s.release()

        reopened = self._reopen(config)

        self.assertEqual(reopened.get_node(item).disposition, "abandoned")

    def test_the_migration_is_idempotent_on_a_second_reopen(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.complete_node(item, "wontfix", disposition="aborted")
        s.release()
        first = self._reopen(config)
        first.release()

        second = self._reopen(config)

        self.assertEqual(second.get_node(item).disposition, "abandoned")

    def test_a_completed_item_is_untouched_by_the_migration(self):
        s = make_sqlite_store()
        config = s._config
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.complete_node(item, "done", disposition="completed")
        s.release()

        reopened = self._reopen(config)

        self.assertEqual(reopened.get_node(item).disposition, "completed")


class TestSqliteStoreRenamesTheKnowledgeProject(unittest.TestCase):
    def _seeded(self, *identities):
        s = make_sqlite_store()
        config = s._config
        db_path = s._db_path
        s.release()
        conn = sqlite3.connect(db_path)
        for identity in identities:
            conn.execute(
                "INSERT INTO projects (identity, shortcode, local_path, remote, facets) "
                "VALUES (?, ?, ?, ?, ?)",
                (identity, "SC-" + identity, "/path/" + identity, "git@x:" + identity, "a,b"),
            )
        conn.commit()
        conn.close()
        return config

    def _row(self, store, identity):
        project = store.get_project(identity)
        if project is None:
            return None
        return (project.shortcode, project.local_path, project.remote, project.facets)

    def test_knowledge_only_is_renamed_to_guidance_keeping_every_field(self):
        config = self._seeded("knowledge", "acme/x")

        reopened = SqliteStore(config)

        self.assertEqual(
            self._row(reopened, "guidance"),
            ("SC-knowledge", "/path/knowledge", "git@x:knowledge", ("a", "b")),
        )
        self.assertIsNone(reopened.get_project("knowledge"))
        self.assertEqual(
            self._row(reopened, "acme/x"), ("SC-acme/x", "/path/acme/x", "git@x:acme/x", ("a", "b"))
        )

    def test_both_registered_are_left_exactly_as_seeded(self):
        config = self._seeded("knowledge", "guidance", "acme/x")

        reopened = SqliteStore(config)

        self.assertEqual(
            self._row(reopened, "knowledge"),
            ("SC-knowledge", "/path/knowledge", "git@x:knowledge", ("a", "b")),
        )
        self.assertEqual(
            self._row(reopened, "guidance"),
            ("SC-guidance", "/path/guidance", "git@x:guidance", ("a", "b")),
        )
        self.assertIsNotNone(reopened.get_project("acme/x"))

    def test_a_second_reopen_is_a_no_op(self):
        config = self._seeded("knowledge")
        SqliteStore(config).release()

        again = SqliteStore(config)

        self.assertEqual(
            self._row(again, "guidance"),
            ("SC-knowledge", "/path/knowledge", "git@x:knowledge", ("a", "b")),
        )
        self.assertIsNone(again.get_project("knowledge"))


class TestSqliteStoreAddsColumnsToTablesThatAlreadyExist(unittest.TestCase):
    def _store_without_the_ledger_columns(self):
        s = make_sqlite_store()
        s._conn.execute("DROP TABLE phase_runs")
        s._conn.execute(
            "CREATE TABLE phase_runs ("
            "  id TEXT PRIMARY KEY, item TEXT NOT NULL, pass_id TEXT NOT NULL, phase TEXT,"
            "  branch TEXT, pr TEXT, content_pin TEXT,"
            "  state TEXT NOT NULL DEFAULT 'open', opened_at TEXT, closed_at TEXT)"
        )
        s._conn.commit()
        s.release()
        return SqliteStore(s._config)

    def test_a_phase_four_runs_table_gains_the_comment_ledger(self):
        s = self._store_without_the_ledger_columns()
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(phase_runs)").fetchall()}
        self.assertIn("comments_dispatched_through", cols)
        self.assertIn("comments_handled_through", cols)

    def test_reading_a_run_works_after_the_columns_are_added(self):
        s = self._store_without_the_ledger_columns()
        item = s.create_item("an item", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        s.open_run(item, pid, "code")
        self.assertIsNone(s.runs_of(item)[0].comments_handled_through)


class TestSqliteStoreAddsTheHistoryIndex(unittest.TestCase):
    def _step(self, s, title="t", **kw):
        return create_owned_step(s, title, **kw)

    def _find_history_index(self, conn):
        for row in conn.execute("PRAGMA index_list(history)").fetchall():
            name = row[1]
            cols = [r[2] for r in conn.execute("PRAGMA index_info(%s)" % name).fetchall()]
            if cols == ["node_id", "seq"]:
                return name
        return None

    def _store_without_the_history_index(self):
        s = make_sqlite_store()
        s._conn.execute("DROP TABLE history")
        s._conn.execute(
            "CREATE TABLE history (node_id TEXT NOT NULL, seq INTEGER NOT NULL, "
            "state TEXT NOT NULL, ts TEXT)"
        )
        s._conn.commit()
        s.release()
        return SqliteStore(s._config)

    def test_an_existing_store_missing_the_index_gains_it_on_reopen(self):
        s = self._store_without_the_history_index()
        self.assertIsNotNone(self._find_history_index(s._conn))

    def test_reopening_the_migrated_store_a_second_time_is_idempotent(self):
        s = self._store_without_the_history_index()
        s.release()
        s = SqliteStore(s._config)
        name = self._find_history_index(s._conn)
        self.assertIsNotNone(name)
        count = s._conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_history_returns_the_same_rows_in_the_same_order(self):
        s = make_sqlite_store()
        self.assertIsNotNone(self._find_history_index(s._conn))
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_node(tid, "done")
        states = [state for state, _ in s.history(tid)]
        self.assertEqual(states, ["running", "done"])

    def test_the_read_query_uses_the_index_not_a_scan(self):
        s = make_sqlite_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_node(tid, "done")

        plan = s._conn.execute(
            "EXPLAIN QUERY PLAN SELECT state, ts FROM history WHERE node_id = ? ORDER BY seq ASC",
            (tid,),
        ).fetchall()
        plan_text = " ".join(row[-1] for row in plan)
        self.assertIn("USING INDEX", plan_text)
        self.assertNotIn("SCAN history", plan_text)


class TestSqliteStoreAddsDispositionToItems(unittest.TestCase):
    def _store_without_disposition(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.complete_node(item, "done")
        s._conn.execute("ALTER TABLE items RENAME TO items_old")
        s._conn.execute(
            "CREATE TABLE items ("
            "  id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', description TEXT,"
            "  state TEXT NOT NULL DEFAULT 'backlogged', repo TEXT, workflow TEXT,"
            "  outcome TEXT, project TEXT, created_at TEXT, closed_at TEXT)"
        )
        s._conn.execute(
            "INSERT INTO items (id, title, description, state, repo, workflow, outcome, "
            "project, created_at, closed_at) "
            "SELECT id, title, description, state, repo, workflow, outcome, project, "
            "created_at, closed_at FROM items_old"
        )
        s._conn.execute("DROP TABLE items_old")
        s._conn.commit()
        s.release()
        return item, SqliteStore(s._config)

    def test_a_pre_disposition_items_table_gains_the_column(self):
        _, s = self._store_without_disposition()
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(items)").fetchall()}
        self.assertIn("disposition", cols)

    def test_the_column_is_null_for_an_existing_closed_item_until_it_is_reclosed(self):
        item, s = self._store_without_disposition()
        self.assertIsNone(s.get_node(item).disposition)

    def test_reopening_the_migrated_store_is_idempotent(self):
        item, s = self._store_without_disposition()
        s.release()
        s = SqliteStore(s._config)
        self.assertIsNone(s.get_node(item).disposition)


class TestSqliteStoreAddsNoteToItems(unittest.TestCase):
    def _store_without_note(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        s.complete_node(item, "done")
        s._conn.execute("ALTER TABLE items RENAME TO items_old")
        s._conn.execute(
            "CREATE TABLE items ("
            "  id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', description TEXT,"
            "  state TEXT NOT NULL DEFAULT 'backlogged', repo TEXT, workflow TEXT,"
            "  outcome TEXT, disposition TEXT, project TEXT, created_at TEXT, closed_at TEXT)"
        )
        s._conn.execute(
            "INSERT INTO items (id, title, description, state, repo, workflow, outcome, "
            "disposition, project, created_at, closed_at) "
            "SELECT id, title, description, state, repo, workflow, outcome, disposition, "
            "project, created_at, closed_at FROM items_old"
        )
        s._conn.execute("DROP TABLE items_old")
        s._conn.commit()
        s.release()
        return item, SqliteStore(s._config)

    def test_a_pre_note_items_table_gains_the_column(self):
        _, s = self._store_without_note()
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(items)").fetchall()}
        self.assertIn("note", cols)

    def test_the_column_is_null_for_an_existing_closed_item(self):
        item, s = self._store_without_note()
        self.assertIsNone(s.get_node(item).note)


class TestSqliteStoreAddsClaimEpochToSteps(unittest.TestCase):
    def _store_without_claim_epoch(self):
        s = make_sqlite_store()
        tid = create_owned_step(s, "write-code: x", role="agent")
        s.claim_ready("agent")
        cols = [
            r for r in s._conn.execute("PRAGMA table_info(steps)").fetchall()
            if r[1] != "claim_epoch"
        ]
        names = ", ".join(c[1] for c in cols)
        col_defs = ", ".join(
            "%s %s%s%s"
            % (
                c[1],
                c[2],
                " NOT NULL" if c[3] else "",
                (" DEFAULT %s" % c[4]) if c[4] is not None else "",
            )
            for c in cols
        )
        pk_cols = [c[1] for c in cols if c[5]]
        if pk_cols:
            col_defs += ", PRIMARY KEY (%s)" % ", ".join(pk_cols)
        s._conn.execute("ALTER TABLE steps RENAME TO steps_old")
        s._conn.execute("CREATE TABLE steps (%s)" % col_defs)
        s._conn.execute(
            "INSERT INTO steps (%s) SELECT %s FROM steps_old" % (names, names)
        )
        s._conn.execute("DROP TABLE steps_old")
        s._conn.commit()
        s.release()
        return tid, SqliteStore(s._config)

    def test_a_pre_claim_epoch_steps_table_gains_the_column(self):
        _, s = self._store_without_claim_epoch()
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertIn("claim_epoch", cols)

    def test_the_column_defaults_to_zero_for_an_existing_row(self):
        tid, s = self._store_without_claim_epoch()
        row = s._conn.execute(
            "SELECT claim_epoch FROM steps WHERE id = ?", (tid,)
        ).fetchone()
        self.assertEqual(row[0], 0)

    def test_reopening_the_migrated_store_a_second_time_is_idempotent(self):
        tid, s = self._store_without_claim_epoch()
        s.release()
        s = SqliteStore(s._config)
        row = s._conn.execute(
            "SELECT claim_epoch FROM steps WHERE id = ?", (tid,)
        ).fetchone()
        self.assertEqual(row[0], 0)


class TestSqliteStoreTranslatesSqliteErrors(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def test_corrupt_store_surfaces_store_error_not_sqlite_operational_error(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        store._conn.execute("DROP TABLE items")

        with self.assertRaises(StoreError):
            store.all_items()


class TestSqliteStoreSchemaVersionFloor(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def test_fresh_store_is_stamped_current_and_usable(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))

        version = store._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, _SCHEMA_VERSION)

        tid = create_owned_step(store, "write-code: x", role="agent")
        self.assertEqual(store.get_item(store.get_node(tid).item).title, "write-code: x")

    def test_unstamped_current_store_is_retro_stamped_with_data_intact(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        tid = create_owned_step(store, "write-code: x", role="agent")
        store._conn.execute("PRAGMA user_version = 0")
        store._conn.commit()
        store._conn.close()

        reopened = SqliteStore(self._config(root))

        version = reopened._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, _SCHEMA_VERSION)
        self.assertEqual(reopened.get_item(reopened.get_node(tid).item).title, "write-code: x")

    def test_reopening_a_stamped_store_does_not_churn(self):
        root = tempfile.mkdtemp()
        SqliteStore(self._config(root))
        store = SqliteStore(self._config(root))

        version = store._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, _SCHEMA_VERSION)

    def _legacy(self, root, alter=None, rows=()):
        config = self._config(root)
        db_path = plant_legacy_db(config, rows)
        conn = sqlite3.connect(db_path)
        if alter:
            conn.execute(alter)
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()
        return config

    def test_legacy_projects_table_without_facets_migrates_and_reads_no_facets(self):
        root = tempfile.mkdtemp()
        config = self._config(root)
        first = SqliteStore(config)
        db_path = first._db_path
        first.release()
        conn = sqlite3.connect(db_path)
        conn.execute("DROP TABLE projects")
        conn.execute(
            "CREATE TABLE projects (identity TEXT PRIMARY KEY, shortcode TEXT, "
            "local_path TEXT, remote TEXT)"
        )
        conn.execute("INSERT INTO projects VALUES ('acme/old', 'OLD', '/p/old', NULL)")
        conn.commit()
        conn.close()

        store = SqliteStore(config)

        self.assertEqual(store.get_project("acme/old").facets, ())
        self.assertEqual(store.list_projects()[0].facets, ())

    def test_store_with_status_column_present_is_refused(self):
        root = tempfile.mkdtemp()
        self._legacy(root, "ALTER TABLE nodes ADD COLUMN status TEXT")

        with self.assertRaises(SchemaVersionRefused) as cm:
            SqliteStore(self._config(root))
        self.assertIn(PRE_FLOOR_INSTALL, str(cm.exception))

        conn = sqlite3.connect(os.path.join(root, "store.db"))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
        self.assertIn("status", cols)

    def test_store_missing_workflow_column_is_refused(self):
        root = tempfile.mkdtemp()
        self._legacy(root, "ALTER TABLE nodes DROP COLUMN workflow")

        with self.assertRaises(SchemaVersionRefused):
            SqliteStore(self._config(root))

    def test_history_status_without_state_is_refused(self):
        root = tempfile.mkdtemp()
        self._legacy(root, "ALTER TABLE history RENAME COLUMN state TO status")

        with self.assertRaises(SchemaVersionRefused):
            SqliteStore(self._config(root))

    def test_history_missing_ts_is_refused(self):
        root = tempfile.mkdtemp()
        self._legacy(root, "ALTER TABLE history DROP COLUMN ts")

        with self.assertRaises(SchemaVersionRefused):
            SqliteStore(self._config(root))

    def _plant_nodes_store(self, root, user_version, alter=None):
        config = self._config(root)
        db_path = plant_legacy_db(config, [{"id": "GRID-1.1", "type": "step", "title": "old style",
                                            "state": "ready", "step": "build", "role": "agent",
                                            "parent": "GRID-1"}])
        conn = sqlite3.connect(db_path)
        if alter:
            conn.execute(alter)
        conn.execute("PRAGMA user_version = %d" % user_version)
        conn.commit()
        conn.close()
        return db_path

    def _assert_nodes_store_untouched(self, db_path, user_version):
        conn = sqlite3.connect(db_path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], user_version)
        rows = conn.execute("SELECT id, type, step, role, parent FROM nodes").fetchall()
        self.assertEqual(rows, [("GRID-1.1", "step", "build", "agent", "GRID-1")])
        cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
        self.assertIn("workflow", cols)
        self.assertNotIn("status", cols)
        conn.close()

    def test_unstamped_store_with_current_shaped_nodes_table_is_refused_naming_the_nodes_release(self):
        root = tempfile.mkdtemp()
        db_path = self._plant_nodes_store(root, 0)

        with self.assertRaises(SchemaVersionRefused) as cm:
            SqliteStore(self._config(root))

        message = str(cm.exception)
        self.assertIn(NODES_INSTALL, message)
        self.assertIn("pre-split nodes table", message)
        self.assertNotIn("0.2.27", message)
        self._assert_nodes_store_untouched(db_path, 0)

    def test_stamped_store_with_nodes_table_is_refused_naming_the_nodes_release(self):
        root = tempfile.mkdtemp()
        db_path = self._plant_nodes_store(root, _SCHEMA_VERSION)

        with self.assertRaises(SchemaVersionRefused) as cm:
            SqliteStore(self._config(root))

        message = str(cm.exception)
        self.assertIn(NODES_INSTALL, message)
        self.assertIn("pre-split nodes table", message)
        self._assert_nodes_store_untouched(db_path, _SCHEMA_VERSION)

    def test_legacy_shaped_nodes_table_keeps_the_pre_floor_message(self):
        root = tempfile.mkdtemp()
        self._plant_nodes_store(root, 0, "ALTER TABLE nodes ADD COLUMN status TEXT")

        with self.assertRaises(SchemaVersionRefused) as cm:
            SqliteStore(self._config(root))

        self.assertIn(PRE_FLOOR_INSTALL, str(cm.exception))
        self.assertNotIn("pre-split nodes table", str(cm.exception))

    def test_nodes_release_is_a_semver_after_the_floor_and_not_ahead_of_the_engine(self):
        def parse(v):
            major, minor, patch = v.split(".")
            return (int(major), int(minor), int(patch))

        named = parse(_LAST_VERSION_ABLE_TO_MIGRATE_NODES_STORES)

        self.assertGreater(named, parse("0.2.27"))
        self.assertLessEqual(named, parse(lightcycle.__version__))

    def test_store_stamped_below_the_floor_is_refused(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        store._conn.execute("PRAGMA user_version = %d" % _SCHEMA_VERSION)
        store._conn.commit()
        store._conn.close()

        with patch("lightcycle.adapters.sqlite_store._SCHEMA_VERSION", _SCHEMA_VERSION + 1):
            with self.assertRaises(SchemaVersionRefused) as cm:
                SqliteStore(self._config(root))

        self.assertIn(PRE_FLOOR_INSTALL, str(cm.exception))


class TestSqliteStoreSchema2Migration(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def _version_1_store(self, root):
        store = SqliteStore(self._config(root))
        db_path = store._db_path
        store.release()
        conn = sqlite3.connect(db_path)
        for column in ("previous_step", "report", "log_path"):
            conn.execute("ALTER TABLE steps DROP COLUMN %s" % column)
        conn.execute("DROP TABLE step_inputs")
        conn.execute("INSERT INTO items (id, title, state) VALUES ('APP-1', 't', 'ready')")
        for sid, stage, outcome, state, created, closed, notes in (
            ("APP-1.1", "build", "done", "done", "2026-01-01T09:00:00+00:00",
             "2026-01-01T10:00:00+00:00", "outcome: done"),
            ("APP-1.2", "gate", "approved", "done", "2026-01-01T11:00:00+00:00",
             "2026-01-01T11:30:00+00:00",
             "from build (done): fix the tests\nand the lint\noutcome: approved"),
            ("APP-1.3", "review", "rejected", "done", "2026-01-01T09:00:00+00:00",
             "2026-01-01T10:00:00+00:00", None),
            ("APP-1.4", "review", "rejected", "done", "2026-01-01T09:30:00+00:00",
             "2026-01-01T12:00:00+00:00", None),
            ("APP-1.5", "review", "rejected", "done", "2026-01-01T09:45:00+00:00",
             "2026-01-01T14:00:00+00:00", None),
            ("APP-1.6", "rework", "done", "ready", "2026-01-01T13:00:00+00:00", None,
             "from review (rejected): add tests"),
            ("APP-1.7", "orphan", None, "ready", "2026-01-01T13:30:00+00:00", None,
             "from ghost (done): nothing wrote this"),
        ):
            conn.execute(
                "INSERT INTO steps (id, item, stage, outcome, state, created_at, closed_at, notes) "
                "VALUES (?, 'APP-1', ?, ?, ?, ?, ?, ?)",
                (sid, stage, outcome, state, created, closed, notes))
        conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, internal) VALUES ('APP-1.1', 'log', '/l/old.log', 1)")
        conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, internal) VALUES ('APP-1.1', 'log', '/l/new.log', 1)")
        conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, internal) VALUES ('APP-1', 'log', '/l/item.log', 0)")
        conn.execute("INSERT INTO items (id, title, state) VALUES ('APP-2', 't', 'ready')")
        conn.execute(
            "INSERT INTO steps (id, item, stage, state, created_at) "
            "VALUES ('APP-2.1', 'APP-2', 'poll', 'ready', '2026-01-02T09:00:00+00:00')")
        conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, internal) VALUES ('APP-2', 'log', '/l/guard.log', 0)")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        conn.close()
        return db_path

    def _open(self, root):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            store = SqliteStore(self._config(root))
        return store, err.getvalue()

    def test_a_version_1_store_opens_migrates_and_is_stamped_3(self):
        root = tempfile.mkdtemp()
        self._version_1_store(root)

        store, _err = self._open(root)

        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], 3)
        columns = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertLessEqual({"previous_step", "report", "log_path"}, columns)
        self.assertEqual(store.step_inputs("APP-1.1"), None)

    def test_the_backfill_matches_by_stage_and_outcome_and_counts_the_unmatched(self):
        root = tempfile.mkdtemp()
        self._version_1_store(root)

        store, err = self._open(root)

        self.assertEqual(store.last_migration, {"matched": 2, "unmatched": 1, "logs": 2})
        self.assertIn(
            "schema 2: backfilled 2 reports (1 unmatched), copied 2 logs", err)
        self.assertEqual(store.get_node("APP-1.1").report, "fix the tests\nand the lint")
        self.assertEqual(store.get_node("APP-1.2").previous_step, "APP-1.1")
        self.assertEqual(store.get_node("APP-1.4").report, "add tests")
        self.assertIsNone(store.get_node("APP-1.3").report)
        self.assertIsNone(store.get_node("APP-1.5").report)
        self.assertEqual(store.get_node("APP-1.6").previous_step, "APP-1.4")
        self.assertIsNone(store.get_node("APP-1.7").previous_step)

    def test_the_backfill_leaves_the_original_notes_untouched(self):
        root = tempfile.mkdtemp()
        self._version_1_store(root)

        store, _err = self._open(root)

        self.assertEqual(
            store.get_node("APP-1.2").notes,
            "from build (done): fix the tests\nand the lint\noutcome: approved")
        self.assertEqual(
            store.get_node("APP-1.7").notes, "from ghost (done): nothing wrote this")

    def test_log_rows_are_copied_onto_the_step_and_left_in_place(self):
        root = tempfile.mkdtemp()
        self._version_1_store(root)

        store, _err = self._open(root)

        self.assertEqual(store.get_node("APP-1.1").log_path, "/l/new.log")
        self.assertEqual(
            len([a for a in store.item_artifacts("APP-1.1") if a.type == "log"]), 2)
        self.assertEqual(
            len([a for a in store.item_artifacts("APP-1") if a.type == "log"]), 1)
        self.assertEqual(store.get_node("APP-2.1").log_path, "/l/guard.log")
        self.assertIsNone(store.get_node("APP-1.2").log_path)

    def test_reopening_a_version_2_store_runs_no_backfill(self):
        root = tempfile.mkdtemp()
        self._version_1_store(root)
        first, _err = self._open(root)
        first.release()

        second, err = self._open(root)

        self.assertIsNone(second.last_migration)
        self.assertEqual(err, "")

    def test_a_fresh_store_is_stamped_3_with_no_backfill(self):
        root = tempfile.mkdtemp()

        store, err = self._open(root)

        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertIsNone(store.last_migration)
        self.assertEqual(_goal_tables(store), set())
        self.assertEqual(err, "")

    def _plant_goal_tables(self, db_path, version):
        conn = sqlite3.connect(db_path)
        conn.executescript(_GOAL_TABLES_SQL)
        conn.execute("INSERT INTO counters (namespace, next) VALUES ('goal', 4)")
        conn.execute("PRAGMA user_version = %d" % version)
        conn.commit()
        conn.close()

    def test_a_version_2_store_is_not_refused_and_loses_its_goal_tables(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        db_path = store._db_path
        kept = store.create_item("kept", "d", shortcode="APP")
        store.release()
        self._plant_goal_tables(db_path, 2)

        store, err = self._open(root)

        self.assertEqual(_goal_tables(store), set())
        self.assertEqual(
            store._conn.execute("SELECT COUNT(*) FROM counters WHERE namespace = 'goal'").fetchone()[0], 0)
        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertEqual(store.get_node(kept).title, "kept")
        self.assertIsNone(store.last_migration)
        self.assertEqual(err, "")

    def test_a_version_1_store_with_goal_tables_chains_through_to_3(self):
        root = tempfile.mkdtemp()
        db_path = self._version_1_store(root)
        self._plant_goal_tables(db_path, 1)

        store, err = self._open(root)

        self.assertEqual(_goal_tables(store), set())
        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertEqual(store.last_migration, {"matched": 2, "unmatched": 1, "logs": 2})
        self.assertIn("schema 2: backfilled 2 reports", err)

    def test_an_unstamped_store_with_goal_tables_is_cleaned_and_stamped_3(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        db_path = store._db_path
        store.release()
        self._plant_goal_tables(db_path, 0)

        store, _err = self._open(root)

        self.assertEqual(_goal_tables(store), set())
        self.assertEqual(store._conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_step_inputs_round_trip_and_replace(self):
        root = tempfile.mkdtemp()
        store, _err = self._open(root)
        step = create_owned_step(store, "x", role="agent")

        store.save_step_inputs(step, "t1", '{"a": 1}')
        store.save_step_inputs(step, "t2", '{"a": 2}')

        self.assertEqual(store.step_inputs(step), ("t2", '{"a": 2}'))

    def test_report_log_and_previous_survive_the_real_store(self):
        root = tempfile.mkdtemp()
        store, _err = self._open(root)
        first = create_owned_step(store, "x", role="agent")
        item = store.get_node(first).item
        second = store.create_step(stage="review", role="agent", item=item, previous=first)

        store.set_report(first, "the report")
        store.set_log(second, "/l/s.log")

        self.assertEqual(store.get_node(first).report, "the report")
        self.assertEqual(store.get_node(second).previous_step, first)
        self.assertEqual(store.get_node(second).log_path, "/l/s.log")
        self.assertEqual([r.node_id for r in store.artifact_log(item)], [])


_GOAL_TABLES_SQL = """
CREATE TABLE goals (id TEXT PRIMARY KEY, title TEXT NOT NULL);
CREATE TABLE goal_log (id INTEGER PRIMARY KEY AUTOINCREMENT, goal_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE INDEX idx_goal_log_goal_id ON goal_log(goal_id);
CREATE TABLE goal_items (goal_id TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (goal_id, item_id));
CREATE INDEX idx_goal_items_item_id ON goal_items(item_id);
INSERT INTO goals (id, title) VALUES ('G-1', 'old');
INSERT INTO goal_log (goal_id, body) VALUES ('G-1', 'old');
INSERT INTO goal_items (goal_id, item_id) VALUES ('G-1', 'APP-1');
"""


def _goal_tables(store):
    return {
        r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'goal%'"
        ).fetchall()
    }


_PRE_USAGE_STEPS_SCHEMA = """
CREATE TABLE steps (
    id TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    stage TEXT,
    pass_id TEXT,
    role TEXT,
    state TEXT NOT NULL DEFAULT 'ready',
    assignee TEXT,
    model TEXT,
    outcome TEXT,
    notes TEXT,
    reflection TEXT,
    watched_step TEXT,
    park_reason TEXT,
    park_needs TEXT,
    park_tried TEXT,
    created_at TEXT,
    fired_at TEXT,
    closed_at TEXT,
    active_seconds REAL
);

CREATE TABLE items (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    description TEXT,
    state TEXT NOT NULL DEFAULT 'backlogged',
    repo TEXT,
    workflow TEXT,
    outcome TEXT,
    project TEXT,
    created_at TEXT,
    closed_at TEXT
);
"""


class TestSqliteStoreUsageColumnsMigration(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def _seed_pre_usage_store(self, root):
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.executescript(_PRE_USAGE_STEPS_SCHEMA)
        conn.execute(
            "INSERT INTO steps (id, item, state, created_at) "
            "VALUES ('s-1', 'i-1', 'ready', '2026-01-01')"
        )
        conn.commit()
        conn.close()

    def test_existing_store_gains_usage_columns_defaulted_and_the_outcome_index(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        for col in (
            "usage_input_tokens", "usage_output_tokens", "usage_cache_read_tokens",
            "usage_cache_creation_tokens", "usage_cost_usd", "usage_cost_basis",
            "usage_rates_used", "usage_thinking_tokens", "turn_count",
        ):
            self.assertIn(col, cols)

        t = store.get_step("s-1")
        self.assertEqual(t.usage_input_tokens, 0)
        self.assertEqual(t.usage_output_tokens, 0)
        self.assertEqual(t.usage_cache_read_tokens, 0)
        self.assertEqual(t.usage_cache_creation_tokens, 0)
        self.assertEqual(t.usage_cost_usd, Cost())
        self.assertIsNone(t.usage_cost_basis)
        self.assertIsNone(t.usage_rates_used)
        self.assertIsNone(t.usage_thinking_tokens)
        self.assertEqual(t.turn_count, 0)

        idx = store._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_steps_outcome'"
        ).fetchone()
        self.assertIsNotNone(idx)

    def test_the_step_gh_calls_table_has_its_indexes_and_steps_gain_usage_api_calls(self):
        store = make_sqlite_store()
        names = {r[1] for r in store._conn.execute("PRAGMA index_list(step_gh_calls)").fetchall()}
        self.assertIn("idx_step_gh_calls_step", names)
        self.assertIn("sqlite_autoindex_step_gh_calls_1", names)
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertIn("usage_api_calls", cols)

    def test_delete_clears_the_removed_steps_gh_call_and_tool_usage_rows(self):
        store = make_sqlite_store()
        item = store.create_item("owning item", "a description", shortcode="GRID")
        step = create_owned_step(store, "a step", item=item)
        store.record_gh_calls("sp-1", step, 4)
        store._conn.execute(
            "INSERT INTO step_tool_usage (step, tool, calls, bytes) VALUES (?, 'Bash', 1, 1)", (step,)
        )
        store.delete(step)
        for table in ("step_gh_calls", "step_tool_usage"):
            n = store._conn.execute("SELECT COUNT(*) FROM %s WHERE step = ?" % table, (step,)).fetchone()[0]
            self.assertEqual(n, 0, table)

    def test_existing_store_gains_usage_api_calls_and_the_step_gh_calls_table(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertIn("usage_api_calls", cols)
        self.assertIsNone(store.get_step("s-1").usage_api_calls)
        table = store._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'step_gh_calls'"
        ).fetchone()
        self.assertIsNotNone(table)

    def test_existing_store_gains_the_effort_column(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertIn("effort", cols)
        self.assertIsNone(store.get_step("s-1").effort)

    def test_existing_store_gains_step_tool_usage_and_backfill_log_tables(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        for table in ("step_tool_usage", "usage_backfill_log"):
            self.assertTrue(store._has_table(table))

        idx = store._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_step_tool_usage_tool'"
        ).fetchone()
        self.assertIsNotNone(idx)

    def test_existing_store_gains_artifacts_item_index(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        idx = store._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_artifacts_item'"
        ).fetchone()
        self.assertIsNotNone(idx)
        plan = " ".join(
            row[3]
            for row in store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM artifacts WHERE item_id = 'x'"
            )
        )
        self.assertIn("idx_artifacts_item", plan)

    def test_migration_is_idempotent_on_reopen(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        SqliteStore(self._config(root))
        store = SqliteStore(self._config(root))

        t = store.get_step("s-1")
        self.assertEqual(t.usage_input_tokens, 0)

    def test_existing_backfill_log_row_gains_had_result_line_as_null(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        SqliteStore(self._config(root))
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.execute(
            "INSERT INTO usage_backfill_log (log_file, step, ingested_at) "
            "VALUES ('/l/legacy.log', 's-1', '2026-01-01')"
        )
        conn.commit()
        conn.close()

        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(usage_backfill_log)").fetchall()}
        self.assertIn("had_result_line", cols)
        self.assertEqual(store.unclassified_backfill_logs(), [("/l/legacy.log", "s-1")])


class TestSqliteStoreDropsStepReflectionColumn(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def _seed_pre_usage_store(self, root):
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.executescript(_PRE_USAGE_STEPS_SCHEMA)
        conn.execute(
            "INSERT INTO steps (id, item, state, created_at, reflection) "
            "VALUES ('s-1', 'i-1', 'ready', '2026-01-01', 'a stale value')"
        )
        conn.commit()
        conn.close()

    def test_existing_store_drops_the_reflection_column(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertNotIn("reflection", cols)

    def test_drop_is_idempotent_on_reopen(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        SqliteStore(self._config(root))
        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertNotIn("reflection", cols)

    def test_other_step_fields_survive_the_drop(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        t = store.get_step("s-1")
        self.assertFalse(hasattr(t, "reflection"))
        self.assertEqual(t.created_at, "2026-01-01")


class TestSqliteStoreDropsStepTitleColumn(unittest.TestCase):
    def _config(self, root):
        cfg_path = os.path.join(root, "config")
        return Config(environ={"LC_HOME": root, "LC_CONFIG": cfg_path})

    def _seed_pre_usage_store(self, root):
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.executescript(_PRE_USAGE_STEPS_SCHEMA)
        conn.execute(
            "INSERT INTO steps (id, item, state, created_at, title) "
            "VALUES ('s-1', 'i-1', 'ready', '2026-01-01', 'build: a stale composite title')"
        )
        conn.commit()
        conn.close()

    def test_fresh_store_has_no_title_column(self):
        root = tempfile.mkdtemp()
        store = SqliteStore(self._config(root))
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertNotIn("title", cols)

    def test_existing_store_drops_the_title_column(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertNotIn("title", cols)

    def test_drop_is_idempotent_on_reopen(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        SqliteStore(self._config(root))
        store = SqliteStore(self._config(root))

        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(steps)").fetchall()}
        self.assertNotIn("title", cols)

    def test_other_step_fields_survive_the_drop(self):
        root = tempfile.mkdtemp()
        self._seed_pre_usage_store(root)
        store = SqliteStore(self._config(root))

        t = store.get_step("s-1")
        self.assertFalse(hasattr(t, "title"))
        self.assertEqual(t.created_at, "2026-01-01")


class TestSqliteStoreDropsTheStackData(unittest.TestCase):
    STACK_TYPES = (
        "ci-judged-layers",
        "ci-not-run",
        "feedback-layers",
        "pr-layer-heads",
        "layer-ci-wait",
        "layer-ci-moved",
        "layer-ci-merged",
        "merge-next",
        "stack-base",
        "stack-retargeted",
    )
    KEPT_TYPES = ("pr", "ci-judged-sha", "spec")
    RUN_COLUMNS = (
        "id, item, pass_id, phase, branch, pr, content_pin, comments_dispatched_through, "
        "comments_handled_through, state, opened_at, closed_at"
    )

    def _stacked_store(self):
        s = make_sqlite_store()
        item = s.create_item("an item", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        stacked = s.open_run(item, pid, "code")
        s.open_run(item, pid, "spec")
        for atype in self.STACK_TYPES + self.KEPT_TYPES:
            s.add_artifact(item, atype, "value of %s" % atype)
        self._add_stack_columns(s)
        s._conn.execute(
            "UPDATE phase_runs SET stack = 's', stack_seen = '[]' WHERE id = ?", (stacked,)
        )
        s._conn.commit()
        return s, item

    def _add_stack_columns(self, s):
        s._conn.execute("ALTER TABLE phase_runs ADD COLUMN stack TEXT")
        s._conn.execute("ALTER TABLE phase_runs ADD COLUMN stack_seen TEXT")
        s._conn.commit()

    def _reopen(self, s):
        s.release()
        return SqliteStore(s._config)

    def _columns(self, s):
        return {r[1] for r in s._conn.execute("PRAGMA table_info(phase_runs)").fetchall()}

    def _artifact_types(self, s):
        return sorted(r[0] for r in s._conn.execute("SELECT atype FROM artifacts").fetchall())

    def _run_rows(self, s):
        return s._conn.execute(
            "SELECT %s FROM phase_runs ORDER BY id" % self.RUN_COLUMNS
        ).fetchall()

    def _kept_artifact_rows(self, s):
        return s._conn.execute(
            "SELECT * FROM artifacts WHERE atype IN (?, ?, ?) ORDER BY rowid", self.KEPT_TYPES
        ).fetchall()

    def _index_columns(self, s, name):
        return [r[2] for r in s._conn.execute("PRAGMA index_info(%s)" % name).fetchall()]

    def test_the_columns_and_every_stack_artifact_type_are_gone_after_reopening(self):
        s, _ = self._stacked_store()

        reopened = self._reopen(s)

        self.assertFalse({"stack", "stack_seen"} & self._columns(reopened))
        self.assertEqual(self._artifact_types(reopened), sorted(self.KEPT_TYPES))

    def test_other_runs_and_artifacts_are_unchanged(self):
        s, _ = self._stacked_store()
        runs = self._run_rows(s)
        artifacts = self._kept_artifact_rows(s)
        self.assertEqual((len(runs), len(artifacts)), (2, 3))

        reopened = self._reopen(s)

        self.assertEqual(self._run_rows(reopened), runs)
        self.assertEqual(self._kept_artifact_rows(reopened), artifacts)

    def test_an_index_naming_a_dropped_column_is_rebuilt_without_it(self):
        s, _ = self._stacked_store()
        s._conn.execute("CREATE INDEX probe_mixed ON phase_runs(item, stack)")
        s._conn.execute("CREATE INDEX probe_only ON phase_runs(stack_seen)")
        s._conn.commit()

        reopened = self._reopen(s)

        indexes = {r[1] for r in reopened._conn.execute("PRAGMA index_list(phase_runs)").fetchall()}
        self.assertNotIn("probe_only", indexes)
        self.assertEqual(self._index_columns(reopened, "probe_mixed"), ["item"])
        self.assertEqual(self._index_columns(reopened, "idx_phase_runs_item"), ["item"])

    def test_a_migrated_store_keeps_an_artifact_of_a_dropped_type_attached_later(self):
        s, item = self._stacked_store()
        migrated = self._reopen(s)
        migrated.add_artifact(item, "merge-next", "attached by hand")

        again = self._reopen(migrated)

        self.assertIn("merge-next", self._artifact_types(again))


class TestSqliteStoreAtomicity(unittest.TestCase):
    def _store(self):
        return make_sqlite_store()

    def test_reclaim_rolls_back_state_when_history_write_fails(self):
        s = self._store()
        tid = create_owned_step(s, "t", role="agent")
        s.claim_ready("agent")
        with patch.object(s, "_record_history", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                s.reclaim(tid)
        self.assertEqual(s.get_node(tid).state, State.RUNNING)

    def test_record_live_usage_rolls_back_checkpoint_when_attribution_write_fails(self):
        s = self._store()
        tid = create_owned_step(s, "t", role="agent")
        with patch.object(
            s, "_record_attribution_nocommit", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                s.record_live_usage(
                    spawnid="sp1",
                    resume=UsageResume(
                        log_file="/l/x.log", offset=100, message_ids=[],
                        pending_tool_use={}, posted_turn_count=1, posted_tool_usage={},
                        posted_input_tokens=5, posted_output_tokens=0,
                        posted_cache_read_tokens=0, posted_cache_creation_tokens=0,
                        posted_cost=Cost.from_usd(0.0),
                    ),
                    tid=tid, input_tokens=5, output_tokens=0, cache_read_tokens=0,
                    cache_creation_tokens=0, cost_usd=0.0, cost_basis=None,
                    thinking_tokens=None, turn_count=1,
                    tool_usage={"Read": ToolUsage(calls=1, bytes=10)},
                )
        self.assertIsNone(s.usage_accrual_state("sp1"))
        self.assertEqual(s.get_node(tid).usage_input_tokens, 0)


if __name__ == "__main__":
    unittest.main()
