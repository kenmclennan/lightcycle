from lightcycle.domain.work.outputs import ArtifactRecord
from lightcycle.domain.work import Artifact, State, StepSession, drop_condition_lines, merge_condition_note
from lightcycle.domain.work.step_when import StepWhen
from lightcycle.ports.store import NodeNotFoundError
from lightcycle.adapters.sqlite.shared import _PARK_COLUMNS, _RAW_STORAGE_STATE


class StepsAggregate:
    def step_whens(self):
        return [
            StepWhen(*row) for row in self._conn.execute(
                "SELECT id, item, stage, created_at FROM steps").fetchall()
        ]

    def all_steps_including_done(self):
        return self._select_steps("")

    def all_steps(self):
        return self._select_steps("state != 'done'")

    def get_step(self, tid):
        rows = self._select_steps("id = ?", (tid,))
        if not rows:
            raise NodeNotFoundError("unknown step '%s'" % tid)
        return rows[0]

    def _blockers_of(self, tid):
        return [
            r[0] for r in self._conn.execute(
                "SELECT blocked_by FROM deps WHERE node_id = ?", (tid,)
            ).fetchall()
        ]

    def labels_of(self, tid):
        return [
            r[0] for r in self._conn.execute(
                "SELECT label FROM labels WHERE node_id = ?", (tid,)
            ).fetchall()
        ]

    def labels_of_many(self, tids):
        ids = list(dict.fromkeys(tids))
        out = {t: [] for t in ids}
        if not ids:
            return out
        for node_id, label in self._fetch_in(
            "SELECT node_id, label FROM labels WHERE node_id IN (%s)", ids
        ):
            out[node_id].append(label)
        return out

    def reclaim(self, tid):
        try:
            cur = self._conn.execute(
                "UPDATE %s SET state = ?, assignee = NULL WHERE id = ? AND state = ?"
                % self._table_of(tid),
                (
                    _RAW_STORAGE_STATE.get(State.QUEUED, State.QUEUED), tid,
                    _RAW_STORAGE_STATE.get(State.RUNNING, State.RUNNING),
                ),
            )
            if cur.rowcount:
                self._record_history(tid, State.QUEUED)
            self._commit()
        except Exception:
            self._conn.rollback()
            raise

    def note(self, tid, text):
        row = self._conn.execute("SELECT notes FROM steps WHERE id = ?", (tid,)).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown node '%s'" % tid)
        combined = (row[0] + "\n" + text) if row[0] else text
        self._conn.execute("UPDATE steps SET notes = ? WHERE id = ?", (combined, tid))
        self._commit()

    def note_condition(self, tid, text):
        row = self._conn.execute("SELECT notes FROM steps WHERE id = ?", (tid,)).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown node '%s'" % tid)
        combined = merge_condition_note(row[0] or "", text, self._now())
        self._conn.execute("UPDATE steps SET notes = ? WHERE id = ?", (combined, tid))
        self._commit()

    def clear_condition(self, tid, prefix):
        row = self._conn.execute("SELECT notes FROM steps WHERE id = ?", (tid,)).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown node '%s'" % tid)
        if not row[0]:
            return
        self._conn.execute(
            "UPDATE steps SET notes = ? WHERE id = ?",
            (drop_condition_lines(row[0], prefix) or None, tid),
        )
        self._commit()

    def set_notes(self, tid, text):
        row = self._conn.execute("SELECT 1 FROM steps WHERE id = ?", (tid,)).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown node '%s'" % tid)
        self._conn.execute("UPDATE steps SET notes = ? WHERE id = ?", (text or None, tid))
        self._commit()

    def complete_node(self, tid, reason, disposition=None, note=None):
        table = self._table_of(tid)
        if table == "items" and disposition is not None:
            self._conn.execute(
                "UPDATE items SET state = 'done', outcome = ?, disposition = ?, note = ?, "
                "closed_at = ? WHERE id = ? AND state != 'done'",
                (reason, disposition, note, self._now(), tid),
            )
        else:
            self._conn.execute(
                "UPDATE %s SET state = 'done', outcome = ?, closed_at = ? "
                "WHERE id = ? AND state != 'done'" % table,
                (reason, self._now(), tid),
            )
        self._record_history(tid, State.DONE)
        self._commit()

    def complete_step_atomic(self, step, outcome, expected_assignee, next_step_spec):
        expected = expected_assignee or ""
        cur = self._conn.execute(
            "UPDATE steps SET state = 'done', outcome = ?, closed_at = ? "
            "WHERE id = ? AND state != 'done' "
            "AND (? = '' OR (COALESCE(assignee, '') = '' AND claim_epoch = 0) OR assignee = ?)",
            (outcome, self._now(), step, expected, expected),
        )
        if cur.rowcount == 0:
            if self._tx_depth == 0:
                self._conn.rollback()
            return (False, None)
        try:
            self._record_history(step, State.DONE)
            new_id = None
            if next_step_spec is not None and not self._has_open_successor(step):
                new_id = self._insert_step_nocommit(**next_step_spec.as_kwargs())
            self._commit()
        except Exception:
            if self._tx_depth == 0:
                self._conn.rollback()
            raise
        return (True, new_id)

    def _has_open_successor(self, step):
        row = self._conn.execute(
            "SELECT 1 FROM steps WHERE previous_step = ? AND state != 'done' "
            "AND item = (SELECT item FROM steps WHERE id = ?) LIMIT 1",
            (step, step),
        ).fetchone()
        return row is not None

    def release(self):
        self._conn.close()

    def update_metadata(self, tid, meta):
        updates = {
            _PARK_COLUMNS[k]: v for k, v in meta.items() if k in _PARK_COLUMNS
        }
        if not updates:
            return
        set_clause = ", ".join("%s = ?" % k for k in updates)
        self._conn.execute(
            "UPDATE steps SET %s WHERE id = ?" % set_clause, (*updates.values(), tid)
        )
        self._commit()

    def set_model(self, tid, model):
        self._conn.execute("UPDATE steps SET model = ? WHERE id = ?", (model, tid))
        self._commit()

    def set_effort(self, tid, effort):
        self._conn.execute("UPDATE steps SET effort = ? WHERE id = ?", (effort, tid))
        self._commit()

    def label_add(self, tid, label):
        if not self._apply_label(tid, label, True):
            exists = self._conn.execute(
                "SELECT 1 FROM labels WHERE node_id = ? AND label = ?", (tid, label)
            ).fetchone()
            if not exists:
                self._conn.execute(
                    "INSERT INTO labels (node_id, label) VALUES (?, ?)", (tid, label)
                )
        self._commit()

    def label_remove(self, tid, label):
        if not self._apply_label(tid, label, False):
            self._conn.execute(
                "DELETE FROM labels WHERE node_id = ? AND label = ?", (tid, label)
            )
        self._commit()

    def update_state(self, tid, state):
        table = self._table_of(tid)
        raw = _RAW_STORAGE_STATE.get(state, state)
        if table == "steps" and state != State.DONE:
            self._conn.execute(
                "UPDATE steps SET state = ?, outcome = NULL, closed_at = NULL WHERE id = ?",
                (raw, tid),
            )
        else:
            self._conn.execute(
                "UPDATE %s SET state = ? WHERE id = ?" % table, (raw, tid)
            )
        self._record_history(tid, state)
        self._commit()

    def assign(self, tid, assignee):
        self._conn.execute(
            "UPDATE steps SET assignee = ? WHERE id = ?", (assignee or None, tid)
        )
        self._commit()

    def _dep_add_nocommit(self, node_id, blocked_by):
        exists = self._conn.execute(
            "SELECT 1 FROM deps WHERE node_id = ? AND blocked_by = ?", (node_id, blocked_by)
        ).fetchone()
        if not exists:
            self._conn.execute(
                "INSERT INTO deps (node_id, blocked_by) VALUES (?, ?)", (node_id, blocked_by)
            )

    def dep_add(self, node_id, blocked_by):
        self._dep_add_nocommit(node_id, blocked_by)
        self._commit()

    def dep_remove(self, node_id, blocked_by):
        cur = self._conn.execute(
            "DELETE FROM deps WHERE node_id = ? AND blocked_by = ?", (node_id, blocked_by)
        )
        self._commit()
        return cur.rowcount > 0

    def ready_steps(self):
        return self._select_steps(
            "state = 'ready' AND NOT EXISTS ("
            "  SELECT 1 FROM deps d LEFT JOIN steps b ON b.id = d.blocked_by "
            "  LEFT JOIN items bi ON bi.id = d.blocked_by "
            "  WHERE d.node_id = steps.id AND COALESCE(b.state, bi.state, 'ready') != 'done'"
            ")"
        )

    def claim_ready(self, role, assignee=None, item=None, stage=None, exclude=()):
        extra_sql = ""
        params = [role]
        excluded = list(exclude)
        if excluded:
            extra_sql += " AND id NOT IN (%s)" % ", ".join("?" * len(excluded))
            params.extend(excluded)
        if item is not None:
            extra_sql += " AND item = ?"
            params.append(item)
        if stage is not None:
            extra_sql += " AND stage = ?"
            params.append(stage)
        row = self._conn.execute(
            "SELECT id FROM steps WHERE state = 'ready' "
            "AND role = ?" + extra_sql + " AND NOT EXISTS ("
            "  SELECT 1 FROM deps d LEFT JOIN steps b ON b.id = d.blocked_by "
            "  LEFT JOIN items bi ON bi.id = d.blocked_by "
            "  WHERE d.node_id = steps.id AND COALESCE(b.state, bi.state, 'ready') != 'done'"
            ") LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            return None
        tid = row[0]
        assignee = assignee or role
        cur = self._conn.execute(
            "UPDATE steps SET assignee = ?, state = 'in_progress', claim_epoch = claim_epoch + 1 "
            "WHERE id = ? AND state = 'ready'",
            (assignee, tid),
        )
        if cur.rowcount == 0:
            self._commit()
            return None
        self._record_history(tid, State.RUNNING)
        self._commit()
        return self.get_node(tid)

    def _insert_step_nocommit(self, *, stage=None, role=None, item=None, deps=None,
                              id=None, previous=None):
        if item is None:
            raise ValueError("create_step requires an item")
        tid = self._mint_or_adopt(id, item)
        self._conn.execute(
            "INSERT INTO steps (id, item, stage, role, state, created_at, previous_step) "
            "VALUES (?, ?, ?, ?, 'ready', ?, ?)",
            (tid, item, stage, role, self._now(), previous),
        )
        if deps:
            for dep in deps:
                self._dep_add_nocommit(tid, dep)
        return tid

    def create_step(self, *, stage=None, role=None, item=None, deps=None,
                    id=None, previous=None):
        tid = self._insert_step_nocommit(
            stage=stage, role=role, item=item, deps=deps, id=id, previous=previous)
        self._commit()
        return tid

    def set_report(self, step, text):
        if self._conn.execute(
            "UPDATE steps SET report = ? WHERE id = ?", (text or None, step)
        ).rowcount == 0:
            raise NodeNotFoundError("unknown step '%s'" % step)
        self._commit()

    def set_log(self, step, path):
        row = self._conn.execute(
            "SELECT log_path FROM steps WHERE id = ?", (step,)
        ).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown step '%s'" % step)
        if path:
            self._open_session(step, row[0], path)
        self._conn.execute(
            "UPDATE steps SET log_path = ? WHERE id = ?", (path or None, step)
        )
        self._commit()

    def _open_session(self, step, previous_path, path):
        newest = self._conn.execute(
            "SELECT n, log_path FROM step_sessions WHERE step = ? ORDER BY n DESC LIMIT 1",
            (step,),
        ).fetchone()
        now = self._now()
        if newest is None:
            n = 0
            if previous_path and previous_path != path:
                n = 1
                self._conn.execute(
                    "INSERT INTO step_sessions (step, n, log_path, started_at) VALUES (?, 1, ?, ?)",
                    (step, previous_path, now),
                )
        elif newest[1] == path:
            return
        else:
            n = newest[0]
        self._conn.execute(
            "INSERT INTO step_sessions (step, n, log_path, started_at) VALUES (?, ?, ?, ?)",
            (step, n + 1, path, now),
        )

    def step_sessions(self, step):
        rows = self._conn.execute(
            "SELECT n, log_path, started_at, ended_reason FROM step_sessions "
            "WHERE step = ? ORDER BY n",
            (step,),
        ).fetchall()
        if rows:
            return [StepSession(*r) for r in rows]
        row = self._conn.execute(
            "SELECT log_path FROM steps WHERE id = ?", (step,)
        ).fetchone()
        if row is None or not row[0]:
            return []
        return [StepSession(1, row[0], None, None)]

    def end_session(self, step, reason):
        row = self._conn.execute(
            "SELECT n, ended_reason FROM step_sessions WHERE step = ? ORDER BY n DESC LIMIT 1",
            (step,),
        ).fetchone()
        if row is None or row[1] is not None:
            return None
        self._conn.execute(
            "UPDATE step_sessions SET ended_reason = ? WHERE step = ? AND n = ?",
            (reason, step, row[0]),
        )
        self._commit()
        return row[0]

    def save_step_inputs(self, step, frozen_at, body):
        self._conn.execute(
            "INSERT INTO step_inputs (step, frozen_at, body) VALUES (?, ?, ?) "
            "ON CONFLICT(step) DO UPDATE SET frozen_at = excluded.frozen_at, body = excluded.body",
            (step, frozen_at, body),
        )
        self._commit()

    def step_inputs(self, step):
        row = self._conn.execute(
            "SELECT frozen_at, body FROM step_inputs WHERE step = ?", (step,)
        ).fetchone()
        return None if row is None else (row[0], row[1])

    def artifact_log(self, item_id):
        rows = self._conn.execute(
            "SELECT a.item_id, a.rowid, a.atype, a.value, a.label, a.internal, a.kind "
            "FROM artifacts a WHERE a.item_id = ? "
            "OR a.item_id IN (SELECT id FROM steps WHERE item = ?) ORDER BY a.rowid",
            (item_id, item_id),
        ).fetchall()
        return [
            ArtifactRecord(
                node_id=r[0], seq=r[1],
                artifact=Artifact(
                    type=r[2], value=r[3], label=r[4], internal=bool(r[5]), kind=r[6]),
            )
            for r in rows
        ]

    def claimed_steps(self):
        return self._select_steps("state = 'in_progress'")

    def history(self, tid):
        rows = self._conn.execute(
            "SELECT state, ts FROM history WHERE node_id = ? ORDER BY seq ASC", (tid,)
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def history_of_many(self, tids):
        ids = list(dict.fromkeys(tids))
        out = {t: [] for t in ids}
        if not ids:
            return out
        for node_id, state, ts in self._fetch_in(
            "SELECT node_id, state, ts FROM history WHERE node_id IN (%s) ORDER BY seq ASC", ids
        ):
            out[node_id].append((state, ts))
        return out

    def steps_at_step(self, step):
        return self._select_steps("stage = ?", (step,))
