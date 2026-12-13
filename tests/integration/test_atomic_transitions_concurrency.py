import multiprocessing
import os
import queue
import sqlite3
import tempfile
import unittest

from lightcycle.adapters.sqlite_store import SchemaVersionRefused, SqliteStore
from lightcycle.config import Config
from lightcycle.domain.work import NodeSpec, State
from tests.support.barrier_children import BARRIER_TIMEOUT, reap, stop_resource_tracker
from tests.support.step_factory import create_owned_step

_CTX = multiprocessing.get_context("spawn")


def tearDownModule():
    stop_resource_tracker()


def _drain(q, expected):
    results = []
    while True:
        try:
            results.append(q.get_nowait())
        except queue.Empty:
            break
    assert len(results) == expected, "expected %d results, got %d: %r" % (expected, len(results), results)
    return results


def _make_root():
    return tempfile.mkdtemp()


def _store_for(root, spawn_id=None):
    environ = {"LC_HOME": root, "LC_CONFIG": os.path.join(root, "config")}
    if spawn_id is not None:
        environ["LC_SPAWNID"] = spawn_id
    return SqliteStore(Config(environ=environ))


def _successor_spec(step_id, item=None):
    return NodeSpec(stage="review", role="agent", item=item, deps=(step_id,))


def _seed_claimed(root, spawn_id):
    store = _store_for(root, spawn_id)
    create_owned_step(store, "build: x", stage="build", role="agent")
    step_id = store.claim_ready("agent", spawn_id).id
    store.release()
    return step_id


def _claim_worker(root, spawn_id, barrier, q, barrier_timeout=BARRIER_TIMEOUT):
    try:
        store = _store_for(root, spawn_id)
        barrier.wait(barrier_timeout)
        node = store.claim_ready("agent", spawn_id)
        q.put((spawn_id, node.id if node else None))
        store.release()
    except Exception as exc:
        q.put((spawn_id, "ERROR: %s" % exc))


def _complete_worker(root, spawn_id, expected_assignee, step_id, barrier, q):
    try:
        store = _store_for(root, spawn_id)
        barrier.wait(BARRIER_TIMEOUT)
        won, new_id = store.complete_step_atomic(
            step_id, "done", expected_assignee, _successor_spec(step_id, store.get_step(step_id).item))
        q.put((spawn_id, won, new_id))
        store.release()
    except Exception as exc:
        q.put((spawn_id, "ERROR", str(exc)))


class TestAtomicClaim(unittest.TestCase):
    def test_concurrent_claim_yields_exactly_one_winner(self):
        root = _make_root()
        seed = _store_for(root)
        step_id = create_owned_step(seed, "build: x", stage="build", role="agent")
        seed.release()

        n = 8
        barrier = _CTX.Barrier(n)
        q = _CTX.Queue()
        procs = [
            _CTX.Process(target=_claim_worker, args=(root, "w%d" % i, barrier, q))
            for i in range(n)
        ]
        try:
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=60)
        finally:
            reap(procs)

        results = _drain(q, n)
        self.assertTrue(all(not str(tid).startswith("ERROR") for _, tid in results), results)
        winners = [spawn for spawn, tid in results if tid == step_id]
        self.assertEqual(len(winners), 1, "expected one winner, got %r" % winners)

        after = _store_for(root)
        node = after.get_node(step_id)
        self.assertEqual(node.state, State.RUNNING)
        self.assertEqual(node.claimed_by, winners[0])


class TestBarrierTimeout(unittest.TestCase):
    def test_a_child_exits_on_its_own_when_the_barrier_never_completes(self):
        root = _make_root()
        barrier_timeout = 1
        barrier = _CTX.Barrier(2)
        q = _CTX.Queue()
        proc = _CTX.Process(target=_claim_worker, args=(root, "w0", barrier, q, barrier_timeout))
        try:
            proc.start()
            proc.join(timeout=barrier_timeout + 30)
            self.assertFalse(proc.is_alive(), "the child is still waiting at a barrier its parent never completes")
        finally:
            reap([proc])
        self.assertTrue(str(q.get(timeout=10)[1]).startswith("ERROR"))


class TestAtomicComplete(unittest.TestCase):
    def test_concurrent_complete_files_exactly_one_successor(self):
        root = _make_root()
        step_id = _seed_claimed(root, "A")

        barrier = _CTX.Barrier(2)
        q = _CTX.Queue()
        procs = [
            _CTX.Process(target=_complete_worker, args=(root, "A", "A", step_id, barrier, q))
            for _ in range(2)
        ]
        try:
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=60)
        finally:
            reap(procs)

        results = _drain(q, 2)
        self.assertNotIn("ERROR", [r[1] for r in results], results)
        wins = [r for r in results if r[1] is True]
        self.assertEqual(len(wins), 1, "expected one winner, got %r" % results)

        after = _store_for(root)
        parent = after.get_node(step_id).item
        successors = [s for s in after.steps_at_step("review") if s.item == parent]
        self.assertEqual(len(successors), 1)
        self.assertEqual(after.get_node(step_id).state, "done")

    def test_mismatched_expected_assignee_is_fenced(self):
        root = _make_root()
        step_id = _seed_claimed(root, "A")
        store = _store_for(root, "B")
        won, new_id = store.complete_step_atomic(step_id, "done", "B", _successor_spec(step_id, store.get_step(step_id).item))
        self.assertFalse(won)
        self.assertIsNone(new_id)
        self.assertEqual(store.get_node(step_id).state, State.RUNNING)
        self.assertEqual(store.steps_at_step("review"), [])

    def test_empty_expected_assignee_completes_an_assigned_step(self):
        root = _make_root()
        step_id = _seed_claimed(root, "A")
        store = _store_for(root)
        won, new_id = store.complete_step_atomic(step_id, "done", "", _successor_spec(step_id, store.get_step(step_id).item))
        self.assertTrue(won)
        self.assertIsNotNone(new_id)
        self.assertEqual(store.get_node(step_id).state, "done")

    def test_reclaim_fences_the_stale_worker_and_the_reclaimer_completes(self):
        root = _make_root()
        step_id = _seed_claimed(root, "A")
        store_a = _store_for(root, "A")
        store_a.reclaim(step_id)

        store_b = _store_for(root, "B")
        reclaimed = store_b.claim_ready("agent", "B")
        self.assertEqual(reclaimed.id, step_id)
        self.assertEqual(store_b.get_node(step_id).claimed_by, "B")

        stale_won, stale_new = store_a.complete_step_atomic(
            step_id, "done", "A", _successor_spec(step_id, store_b.get_step(step_id).item))
        self.assertFalse(stale_won)
        self.assertIsNone(stale_new)
        self.assertEqual(store_b.get_node(step_id).state, State.RUNNING)

        fresh_won, fresh_new = store_b.complete_step_atomic(
            step_id, "done", "B", _successor_spec(step_id, store_b.get_step(step_id).item))
        self.assertTrue(fresh_won)
        self.assertIsNotNone(fresh_new)
        self.assertEqual(len(store_b.steps_at_step("review")), 1)


def _create_item_worker(root, spawn_id, barrier, q):
    try:
        store = _store_for(root, spawn_id)
        barrier.wait(BARRIER_TIMEOUT)
        item_id = store.create_item("title %s" % spawn_id, "description", shortcode="GRID")
        q.put((spawn_id, item_id))
        store.release()
    except Exception as exc:
        q.put((spawn_id, "ERROR: %s" % exc))


def _open_pass_worker(root, spawn_id, item_id, barrier, q):
    try:
        store = _store_for(root, spawn_id)
        barrier.wait(BARRIER_TIMEOUT)
        pid = store.open_pass(item_id)
        q.put((spawn_id, pid))
        store.release()
    except Exception as exc:
        q.put((spawn_id, "ERROR: %s" % exc))


class TestConcurrentMinting(unittest.TestCase):
    def test_concurrent_create_item_yields_distinct_ids_no_errors(self):
        root = _make_root()
        n = 8
        barrier = _CTX.Barrier(n)
        q = _CTX.Queue()
        procs = [
            _CTX.Process(target=_create_item_worker, args=(root, "w%d" % i, barrier, q))
            for i in range(n)
        ]
        try:
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=60)
        finally:
            reap(procs)

        results = _drain(q, n)
        self.assertTrue(all(not str(r[1]).startswith("ERROR") for r in results), results)
        ids = [r[1] for r in results]
        self.assertEqual(len(ids), len(set(ids)), results)


class TestConcurrentPassOpening(unittest.TestCase):
    def test_concurrent_open_pass_yields_distinct_pass_numbers(self):
        root = _make_root()
        seed = _store_for(root)
        item_id = seed.create_item("title", "description", shortcode="GRID")
        seed.release()

        n = 8
        barrier = _CTX.Barrier(n)
        q = _CTX.Queue()
        procs = [
            _CTX.Process(target=_open_pass_worker, args=(root, "w%d" % i, item_id, barrier, q))
            for i in range(n)
        ]
        try:
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=60)
        finally:
            reap(procs)

        results = _drain(q, n)
        self.assertTrue(all(not str(r[1]).startswith("ERROR") for r in results), results)
        pass_ids = [r[1] for r in results]
        self.assertEqual(len(pass_ids), len(set(pass_ids)), results)
        expected = {"%s.p%d" % (item_id, i) for i in range(1, n + 1)}
        self.assertEqual(set(pass_ids), expected)


if __name__ == "__main__":
    unittest.main()


def _open_worker(root, spawn_id, barrier, q):
    try:
        barrier.wait(BARRIER_TIMEOUT)
        store = _store_for(root, spawn_id)
        q.put((spawn_id, "ok"))
        store.release()
    except Exception as exc:
        q.put((spawn_id, "ERROR: %s" % exc))


def _concurrent_opens(root, n=8):
    barrier = _CTX.Barrier(n)
    q = _CTX.Queue()
    procs = [_CTX.Process(target=_open_worker, args=(root, "w%d" % i, barrier, q)) for i in range(n)]
    try:
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=120)
    finally:
        reap(procs)
    return _drain(q, n)


def _columns(root, table):
    conn = sqlite3.connect(os.path.join(root, "store.db"))
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()]
    finally:
        conn.close()


class TestConcurrentMigrations(unittest.TestCase):
    def test_concurrent_open_of_a_fresh_store_adds_each_column_once(self):
        root = _make_root()

        results = _concurrent_opens(root)

        self.assertEqual([r[1] for r in results], ["ok"] * 8, results)
        self.assertEqual(_columns(root, "steps").count("log_path"), 1)
        self.assertEqual(_columns(root, "phase_runs").count("comments_handled_through"), 1)

    def test_concurrent_open_drops_the_legacy_step_columns(self):
        root = _make_root()
        _store_for(root).release()
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.execute("ALTER TABLE steps ADD COLUMN reflection TEXT")
        conn.execute("ALTER TABLE steps ADD COLUMN title TEXT")
        conn.commit()
        conn.close()

        results = _concurrent_opens(root)

        self.assertEqual([r[1] for r in results], ["ok"] * 8, results)
        cols = _columns(root, "steps")
        self.assertNotIn("reflection", cols)
        self.assertNotIn("title", cols)

    def test_concurrent_open_drops_the_stack_columns(self):
        root = _make_root()
        _store_for(root).release()
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.execute("ALTER TABLE phase_runs ADD COLUMN stack TEXT")
        conn.execute("ALTER TABLE phase_runs ADD COLUMN stack_seen TEXT")
        conn.commit()
        conn.close()

        results = _concurrent_opens(root)

        self.assertEqual([r[1] for r in results], ["ok"] * 8, results)
        cols = _columns(root, "phase_runs")
        self.assertNotIn("stack", cols)
        self.assertNotIn("stack_seen", cols)

    def test_concurrent_open_of_a_schema_1_store_stamps_it_once(self):
        root = _make_root()
        _store_for(root).release()
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.execute("PRAGMA user_version = 1")
        conn.close()

        results = _concurrent_opens(root)

        self.assertEqual([r[1] for r in results], ["ok"] * 8, results)
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
        finally:
            conn.close()

    def test_refused_open_releases_the_write_lock(self):
        root = _make_root()
        conn = sqlite3.connect(os.path.join(root, "store.db"))
        conn.execute("CREATE TABLE nodes (id TEXT)")
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
        conn.close()

        for _ in range(2):
            with self.assertRaises(SchemaVersionRefused):
                _store_for(root)
