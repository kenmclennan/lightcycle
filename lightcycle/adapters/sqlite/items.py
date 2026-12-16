from lightcycle.domain.feedback import RETRO_ORIGIN_LABEL, RETROED_LABEL
from lightcycle.domain.health.integrity_node import IntegrityArtifact, IntegrityNode
from lightcycle.domain.money import Cost
from lightcycle.domain.runs import Pass
from lightcycle.domain.work import Artifact, NodeView, default_kind_for, derive_state
from lightcycle.domain.work.item import ItemFields
from lightcycle.domain.work.outputs import StepStamp
from lightcycle.domain.work.step_usage import StepUsage
from lightcycle.ports.store import ItemText, NodeNotFoundError, StoreError
from lightcycle.adapters.sqlite.shared import _ITEM_COLUMNS, _STEP_COLUMNS


class ItemsAggregate:
    def item_artifacts(self, item_id):
        rows = self._conn.execute(
            "SELECT atype, value, label, internal, kind FROM artifacts "
            "WHERE item_id = ? ORDER BY rowid",
            (item_id,),
        ).fetchall()
        return [
            Artifact(type=r[0], value=r[1], label=r[2], internal=bool(r[3]), kind=r[4])
            for r in rows
        ]

    def artifacts_of_type(self, atype):
        rows = self._conn.execute(
            "SELECT item_id, value, label, internal, kind FROM artifacts "
            "WHERE atype = ? ORDER BY rowid",
            (atype,),
        ).fetchall()
        return [
            (r[0], Artifact(type=atype, value=r[1], label=r[2], internal=bool(r[3]), kind=r[4]))
            for r in rows
        ]

    def default_kind_for(self, atype):
        return default_kind_for(atype, context_types=self._config.context_artifact_types())

    def _set_repo(self, item_id, value):
        step = self._conn.execute("SELECT item FROM steps WHERE id = ?", (item_id,)).fetchone()
        if step is not None:
            raise StoreError(
                "'%s' is a step - repo belongs to its item '%s'" % (item_id, step[0])
            )
        self._conn.execute("UPDATE items SET repo = ? WHERE id = ?", (value, item_id))
        self._commit()

    def _require_node(self, item_id):
        row = self._conn.execute(
            "SELECT 1 FROM items WHERE id = ? UNION ALL SELECT 1 FROM steps WHERE id = ? LIMIT 1",
            (item_id, item_id),
        ).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown node '%s'" % item_id)

    def add_artifact(self, item_id, atype, value, label=None, internal=False, kind=None):
        self._require_node(item_id)
        if atype == "repo":
            return self._set_repo(item_id, value)
        resolved_kind = kind if kind is not None else self.default_kind_for(atype)
        self._conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, label, internal, kind) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, atype, value, label, internal, resolved_kind),
        )
        self._commit()

    def replace_artifact(self, item_id, atype, value, label=None, internal=False, kind=None):
        self._require_node(item_id)
        if atype == "repo":
            return self._set_repo(item_id, value)
        resolved_kind = kind if kind is not None else self.default_kind_for(atype)
        if label is None:
            self._conn.execute(
                "DELETE FROM artifacts WHERE item_id = ? AND atype = ? AND label IS NULL",
                (item_id, atype),
            )
        else:
            self._conn.execute(
                "DELETE FROM artifacts WHERE item_id = ? AND atype = ? AND label = ?",
                (item_id, atype, label),
            )
        self._conn.execute(
            "INSERT INTO artifacts (item_id, atype, value, label, internal, kind) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, atype, value, label, internal, resolved_kind),
        )
        self._commit()

    def remove_artifact(self, item_id, atype):
        self._require_node(item_id)
        self._conn.execute(
            "DELETE FROM artifacts WHERE item_id = ? AND atype = ?", (item_id, atype)
        )
        self._commit()

    def remove_labelled_artifact(self, item_id, atype, label):
        self._require_node(item_id)
        self._conn.execute(
            "DELETE FROM artifacts WHERE item_id = ? AND atype = ? AND label IS ?",
            (item_id, atype, label),
        )
        self._commit()

    def all_nodes(self):
        return self.all_steps() + self.all_items()

    def integrity_nodes(self):
        blockers = {}
        for node_id, in self._conn.execute(
            "SELECT d.node_id FROM deps d "
            "LEFT JOIN steps s ON s.id = d.blocked_by "
            "LEFT JOIN items i ON i.id = d.blocked_by "
            "WHERE COALESCE(s.state, i.state, 'ready') != 'done'"
        ).fetchall():
            blockers[node_id] = blockers.get(node_id, 0) + 1
        steps = self._conn.execute(
            "SELECT id, item, state, assignee, role, watched_step FROM steps"
        ).fetchall()
        child_states = {}
        nodes = []
        for sid, item, state, assignee, role, watched in steps:
            derived = derive_state("step", state == "done", assignee, blockers.get(sid, 0), role, [])
            child_states.setdefault(item, []).append(derived)
            nodes.append(IntegrityNode(sid, "step", item, derived, watched))
        artifacts = {}
        for item_id, atype, value in self._conn.execute(
            "SELECT item_id, atype, value FROM artifacts WHERE atype IN ('resolves', 'filed-from') "
            "ORDER BY rowid"
        ).fetchall():
            artifacts.setdefault(item_id, []).append(IntegrityArtifact(atype, value))
        for iid, state in self._conn.execute("SELECT id, state FROM items").fetchall():
            derived = derive_state(
                "item", state == "done", None, bool(blockers.get(iid)), None,
                child_states.get(iid, []))
            nodes.append(IntegrityNode(
                iid, "item", None, derived, None, tuple(artifacts.get(iid, ()))))
        return nodes

    def all_items(self):
        return self._select_items("state != 'done'")

    def all_items_including_done(self):
        return self._select_items("")

    def items_with_label(self, label):
        return self._select_items(
            "id IN (SELECT node_id FROM labels WHERE label = ?)", (label,))

    def item_texts(self):
        rows = self._conn.execute(
            "SELECT id, title, description, NULL FROM items"
        ).fetchall()
        return [ItemText(*row) for row in rows]

    def type_of(self, tid):
        try:
            self.get_step(tid)
            return "step"
        except NodeNotFoundError:
            pass
        try:
            self.get_item(tid)
            return "item"
        except NodeNotFoundError:
            return None

    def get_item(self, tid):
        rows = self._select_items("id = ?", (tid,))
        if not rows:
            raise NodeNotFoundError("unknown item '%s'" % tid)
        return rows[0]

    def item_fields(self, item_id):
        row = self._conn.execute(
            "SELECT id, title, description, repo, workflow FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            raise NodeNotFoundError("unknown item '%s'" % item_id)
        return ItemFields(*row)

    def step_stamps(self, item_id):
        rows = self._conn.execute(
            "SELECT id, stage, pass_id, COALESCE(NULLIF(closed_at, ''), created_at) "
            "FROM steps WHERE item = ?",
            (item_id,),
        ).fetchall()
        return [StepStamp(*r) for r in rows]

    def item_workflow(self, item_id):
        row = self._conn.execute("SELECT workflow FROM items WHERE id = ?", (item_id,)).fetchone()
        return row[0] if row else None

    def item_workflows_of_many(self, item_ids):
        ids = list(dict.fromkeys(item_ids))
        out = {i: None for i in ids}
        if not ids:
            return out
        rows = self._fetch_in("SELECT id, workflow FROM items WHERE id IN (%s)", ids)
        for item_id, workflow in rows:
            out[item_id] = workflow
        return out

    def nodes_of_many(self, tids):
        ids = list(dict.fromkeys(tids))
        if not ids:
            return {}
        out = {}
        for chunk in self._id_chunks(ids):
            placeholders = ", ".join("?" * len(chunk))
            for node in self._select_steps("id IN (%s)" % placeholders, chunk):
                out[node.id] = node
            rest = [i for i in chunk if i not in out]
            if rest:
                placeholders = ", ".join("?" * len(rest))
                for node in self._select_items("id IN (%s)" % placeholders, rest):
                    out[node.id] = node
        return out

    def get_node(self, tid):
        rows = self._select_steps("id = ?", (tid,))
        if rows:
            return rows[0]
        try:
            return self.get_item(tid)
        except NodeNotFoundError:
            raise NodeNotFoundError("unknown node '%s'" % tid) from None

    def find_node(self, tid):
        try:
            return self.get_node(tid)
        except NodeNotFoundError:
            return None

    def node_view(self, tid):
        t = self.get_node(tid)
        item = getattr(t, "item", None) or t.id
        arts = self.item_artifacts(item)
        return NodeView(step=t, item_artifacts=list(arts))

    def present_types(self, step):
        item = getattr(step, "item", None) or step.id
        present = {a.type for a in self.item_artifacts(item)}
        if self.get_item(item).repo:
            present.add("repo")
        for run in self.open_runs_of(item):
            if run.branch:
                present.add("branch")
            if run.pr:
                present.add("pr")
        return present

    def closed_items(self):
        return self._select_items("state = 'done'")

    def closed_items_signature(self):
        count, newest = self._conn.execute(
            "SELECT COUNT(*), MAX(closed_at) FROM items WHERE state = 'done'"
        ).fetchone()
        return (count, newest)

    def snapshot_nodes(self):
        result = []
        for row in self._conn.execute(
            "SELECT %s FROM items ORDER BY rowid" % ", ".join(_ITEM_COLUMNS)
        ).fetchall():
            d = dict(zip(_ITEM_COLUMNS, row))
            result.append(dict(d, type="item", artifacts=[
                a.as_dict() for a in self.item_artifacts(d["id"])
            ], blocked_by=self._blockers_of(d["id"]), labels=self.labels_of(d["id"])))
        for row in self._conn.execute(
            "SELECT %s FROM steps ORDER BY rowid" % ", ".join(_STEP_COLUMNS)
        ).fetchall():
            d = dict(zip(_STEP_COLUMNS, row))
            result.append(dict(d, type="step", blocked_by=self._blockers_of(d["id"]),
                               labels=self.labels_of(d["id"])))
        return result

    def reopen(self, tid):
        table = self._table_of(tid)
        cleared = ", disposition = NULL, note = NULL" if table == "items" else ""
        self._conn.execute(
            "UPDATE %s SET state = 'in_progress', outcome = NULL, closed_at = NULL%s "
            "WHERE id = ? AND state = 'done'" % (table, cleared),
            (tid,),
        )
        self._commit()

    def edit_node(self, tid, *, title=None, description=None, project=None,
                  workflow=None):
        table = self._table_of(tid)
        allowed = () if table == "steps" else (
            "title", "description", "project", "workflow"
        )
        updates = {}
        for key, value in (("title", title), ("description", description),
                           ("project", project), ("workflow", workflow)):
            if value is not None and key in allowed:
                updates[key] = value
        if updates:
            set_clause = ", ".join("%s = ?" % k for k in updates)
            self._conn.execute(
                "UPDATE %s SET %s WHERE id = ?" % (table, set_clause),
                (*updates.values(), tid),
            )
        self._commit()
        return tid

    def create_item(self, title, description, *, project=None, workflow=None, id=None,
                    shortcode=None):
        tid = self._mint_or_adopt(id, None, shortcode=shortcode)
        self._conn.execute(
            "INSERT INTO items (id, title, description, state, project, workflow, created_at) "
            "VALUES (?, ?, ?, 'backlogged', ?, ?, ?)",
            (tid, title, description, project, workflow, self._now()),
        )
        self._commit()
        return tid

    def children(self, item_id):
        return self._select_steps("item = ?", (item_id,))

    def children_of_many(self, item_ids):
        ids = list(dict.fromkeys(item_ids))
        out = {i: [] for i in ids}
        if not ids:
            return out
        for chunk in self._id_chunks(ids):
            placeholders = ", ".join("?" * len(chunk))
            for step in self._select_steps("item IN (%s)" % placeholders, chunk):
                out[step.item].append(step)
        return out

    def step_usages_of_many(self, item_ids):
        ids = list(dict.fromkeys(item_ids))
        out = {i: [] for i in ids}
        for row in self._fetch_in(
            "SELECT id, item, stage, role, active_seconds, usage_input_tokens, "
            "usage_output_tokens, usage_cache_read_tokens, usage_cache_creation_tokens, "
            "usage_cost_usd, usage_cost_basis, usage_thinking_tokens, usage_api_calls, "
            "turn_count FROM steps WHERE item IN (%s)",
            ids,
        ):
            out[row[1]].append(StepUsage(
                id=row[0], item=row[1], stage=row[2], role=row[3], active_seconds=row[4],
                usage_input_tokens=row[5], usage_output_tokens=row[6],
                usage_cache_read_tokens=row[7], usage_cache_creation_tokens=row[8],
                usage_cost_usd=Cost.from_usd(row[9]), usage_cost_basis=row[10],
                usage_thinking_tokens=row[11], usage_api_calls=row[12], turn_count=row[13],
            ))
        return out

    def nodes_closed_since(self, since_date):
        return self._select_steps(
            "state = 'done' AND substr(closed_at, 1, 10) >= ?", (since_date,)
        )

    def closed_unretroed_items(self):
        return self._select_items(
            "state = 'done' "
            "AND id NOT IN (SELECT node_id FROM labels WHERE label = ?) "
            "AND id NOT IN (SELECT node_id FROM labels WHERE label = ?)",
            (RETRO_ORIGIN_LABEL, RETROED_LABEL),
        )

    def closed_unretroed_passes(self):
        rows = self._conn.execute(
            "SELECT id, item, n, state, opened_at, closed_at FROM passes "
            "WHERE state = 'closed' "
            "AND item IN (SELECT id FROM items WHERE state != 'done') "
            "AND id NOT IN (SELECT node_id FROM labels WHERE label = ?) "
            "AND id NOT IN (SELECT node_id FROM labels WHERE label = ?)",
            (RETRO_ORIGIN_LABEL, RETROED_LABEL),
        ).fetchall()
        return [Pass(*r) for r in rows]

    def last_n_closed_items(self, n):
        return self._select_items(
            "state = 'done'", params=(n,), suffix="ORDER BY closed_at DESC LIMIT ?"
        )

    def delete(self, tid):
        self._conn.execute("UPDATE steps SET watched_step = NULL WHERE watched_step = ?", (tid,))
        self._conn.execute("UPDATE steps SET previous_step = NULL WHERE previous_step = ?", (tid,))
        self._conn.execute(
            "UPDATE held_comments SET state = 'withdrawn', decided_at = ? "
            "WHERE (step_id = ? OR item_id = ?) AND state IN ('held', 'approved')",
            (self._now(), tid, tid),
        )
        self._conn.execute(
            "DELETE FROM held_comments WHERE run_id IN (SELECT id FROM phase_runs WHERE item = ?)",
            (tid,),
        )
        self._conn.execute("UPDATE held_comments SET step_id = NULL WHERE step_id = ?", (tid,))
        self._conn.execute("UPDATE held_comments SET item_id = NULL WHERE item_id = ?", (tid,))
        self._conn.execute(
            "DELETE FROM artifacts WHERE value = ? "
            "AND atype IN ('resolves', 'resolved-by', 'filed-from')",
            (tid,),
        )
        self._conn.execute("DELETE FROM steps WHERE id = ?", (tid,))
        self._conn.execute("DELETE FROM step_gh_calls WHERE step = ?", (tid,))
        self._conn.execute("DELETE FROM step_tool_usage WHERE step = ?", (tid,))
        self._conn.execute("DELETE FROM step_sessions WHERE step = ?", (tid,))
        self._conn.execute("DELETE FROM step_inputs WHERE step = ?", (tid,))
        self._conn.execute("DELETE FROM items WHERE id = ?", (tid,))
        self._conn.execute("DELETE FROM deps WHERE node_id = ? OR blocked_by = ?", (tid, tid))
        self._conn.execute("DELETE FROM artifacts WHERE item_id = ?", (tid,))
        self._conn.execute("DELETE FROM labels WHERE node_id = ?", (tid,))
        self._conn.execute("DELETE FROM history WHERE node_id = ?", (tid,))
        self._conn.execute("DELETE FROM review_escapes WHERE item = ?", (tid,))
        self._conn.execute("DELETE FROM phase_runs WHERE item = ?", (tid,))
        self._conn.execute("DELETE FROM passes WHERE item = ?", (tid,))
        self._commit()
