import sqlite3
import unittest

from tests.support.sqlite_store_factory import make_sqlite_store
from tests.support.store_contract import StoreContractBase
from lightcycle.adapters import sqlite_store
from lightcycle.adapters.sqlite_store import SqliteStore
from lightcycle.ports.store import StoreError
from tests.support.query_counter import QueryCounter
from tests.support.step_factory import create_owned_step


class TestSqliteStoreContract(StoreContractBase, unittest.TestCase):
    def make_store(self, now=None):
        return make_sqlite_store(now=now)

    def test_review_yield_bulk_reads_of_no_ids_return_an_empty_dict(self):
        s = make_sqlite_store()
        counter = QueryCounter(s._conn)
        self.assertEqual(s.item_workflows_of_many([]), {})
        self.assertEqual(s.nodes_of_many([]), {})
        self.assertEqual(s.runs_of_many([]), {})
        self.assertEqual(counter.count, 0)

    def make_store_with_context_artifact_types(self, types):
        return make_sqlite_store(extra_config={"context-artifact-types": " ".join(types)})


class TestSqliteBulkReadsIssueNoQueryForNoIds(unittest.TestCase):
    def test_bulk_reads_of_no_ids_return_an_empty_dict_without_a_query(self):
        s = make_sqlite_store()
        counter = QueryCounter(s._conn)
        self.assertEqual(s.labels_of_many([]), {})
        self.assertEqual(s.children_of_many([]), {})
        self.assertEqual(s.history_of_many([]), {})
        self.assertEqual(counter.count, 0)


class TestSqliteBulkReadsPastTheVariableLimit(unittest.TestCase):
    def setUp(self):
        self.s = make_sqlite_store()
        self.items = []
        self.steps = []
        for i in range(12):
            item = self.s.create_item("item %d" % i, "d", shortcode="GRID", workflow="o/w@v1")
            self.items.append(item)
            self.s.add_artifact(item, "note", "v%d" % i)
            self.s.open_pass(item)
            self.s.open_run(item, self.s.current_pass(item).id, "code")
            for j in range(3):
                step = create_owned_step(
                    self.s, "s", role="agent", item=item, stage="st%d" % j)
                self.steps.append(step)
                self.s.label_add(step, "lab")
        self.s.dep_add(self.steps[1], self.steps[0])
        self.s.dep_add(self.steps[3], self.items[5])

    def lower_limit(self):
        self.s._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)

    def assert_same_past_limit(self, call):
        below = call()
        self.assertTrue(below)
        self.lower_limit()
        self.assertEqual(call(), below)

    def test_item_workflows_of_many(self):
        self.assert_same_past_limit(lambda: self.s.item_workflows_of_many(self.items * 3))

    def test_nodes_of_many(self):
        ids = self.steps + self.items + ["NOPE-%d" % i for i in range(5)]
        below = self.s.nodes_of_many(ids)
        self.assertEqual(len(below), len(self.steps) + len(self.items))
        self.lower_limit()
        self.assertEqual(self.s.nodes_of_many(ids), below)

    def test_children_of_many(self):
        self.assert_same_past_limit(lambda: self.s.children_of_many(self.items + self.items))

    def test_runs_of_many(self):
        self.assert_same_past_limit(lambda: self.s.runs_of_many(self.items * 2))

    def test_labels_of_many(self):
        self.assert_same_past_limit(lambda: self.s.labels_of_many(self.steps))

    def test_history_of_many(self):
        self.assert_same_past_limit(lambda: self.s.history_of_many(self.steps))

    def test_all_items_including_done(self):
        self.assert_same_past_limit(lambda: self.s.all_items_including_done())

    def test_one_statement_at_the_default_limit(self):
        s = make_sqlite_store()
        ids = []
        for i in range(30):
            item = s.create_item("i%d" % i, "d", shortcode="GRID")
            s.label_add(item, "x")
            ids.append(item)
        counter = QueryCounter(s._conn)
        s.labels_of_many(ids)
        self.assertEqual(counter.count, 1)

    def test_statement_count_past_the_limit_is_ceil_of_ids_over_chunk(self):
        s = make_sqlite_store()
        ids = [s.create_item("i%d" % i, "d", shortcode="GRID") for i in range(30)]
        s._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)
        counter = QueryCounter(s._conn)
        s.labels_of_many(ids)
        self.assertEqual(counter.count, 3)


class TestSqliteStoreDisconnect(unittest.TestCase):
    def test_disconnect_closes_the_underlying_connection(self):
        s = make_sqlite_store()
        s.release()
        with self.assertRaises(StoreError):
            create_owned_step(s, "t")


class TestSqliteStoreRequiresParent(unittest.TestCase):
    def test_create_step_without_item_raises(self):
        s = make_sqlite_store()
        with self.assertRaises(ValueError):
            s.create_step()


class TestRemovedMigrationsLeaveNoDanglingReferences(unittest.TestCase):
    def test_removed_migration_methods_are_gone(self):
        for name in (
            "_migrate_history_ts",
            "_migrate_history_state_column",
            "_migrate_nodes_workflow",
            "_migrate_collapse_state",
            "_migrate_action_rename",
            "_migrated_state",
            "_status_indexes",
            "_backup_before_collapse",
            "_backup_before_action_rename",
            "_migrate_close_reason_to_outcome",
            "_migrate_artifact_fields",
            "_migrate_resume_fields",
            "_migrate_detach_items_from_themes",
            "_migrate_collapse_step_roles",
            "_migrate_brief_artifacts_into_description",
            "_migrate_phase_artifacts_into_runs",
            "_migrate_split_nodes",
            "_fold_comment_ledger_into_runs",
            "_step_artifact_folds",
            "_orphan_owner",
            "_repo_artifact_of",
            "_STEP_FOLDED_ARTIFACTS",
            "_RUN_FOLDED_ARTIFACTS",
            "_FOLDED_ARTIFACTS",
        ):
            self.assertFalse(hasattr(SqliteStore, name), name)

    def test_removed_rename_maps_are_gone(self):
        self.assertFalse(hasattr(sqlite_store, "_ACTION_STEP_RENAMES"))
        self.assertFalse(hasattr(sqlite_store, "_ACTION_ROLE_RENAMES"))
        self.assertFalse(hasattr(sqlite_store, "_INTERNAL_ARTIFACT_TYPES"))


if __name__ == "__main__":
    unittest.main()
