import datetime

from lightcycle.application.flow.route_step import RouteStepService
from lightcycle.domain.money import Cost
from lightcycle.domain.pool import AttributionEvent, ModelRates, ToolUsage, UsageEvent, UsageResume
from lightcycle.domain.work import NodeSpec
from lightcycle.domain.work.cost import step_cost
from lightcycle.ports.store import NodeNotFoundError, StoreError
from tests.support.step_factory import create_owned_step
from tests.support.store_seed import held_comment, held_comment_for_step, seed_attribution, seed_day_summary_claim, seed_hold_state, seed_usage


class StoreContractBase:
    def _step(self, s, title="t", **kw):
        return create_owned_step(s, title, **kw)

    def make_store(self, now=None):
        raise NotImplementedError

    def make_store_with_context_artifact_types(self, types):
        raise NotImplementedError

    def test_item_workflow_returns_the_pin_none_for_unpinned_unknown_and_step_ids(self):
        s = self.make_store()
        pinned = s.create_item("p", "d", shortcode="LC", workflow="wf")
        unpinned = s.create_item("u", "d", shortcode="LC")
        step = s.create_step(stage="gate", role="human", item=pinned)
        self.assertEqual(s.item_workflow(pinned), "wf")
        self.assertIsNone(s.item_workflow(unpinned))
        self.assertIsNone(s.item_workflow("nope"))
        self.assertIsNone(s.item_workflow(step))

    def _escape(self, trigger, item, at, **kw):
        from lightcycle.domain.feedback import ReviewEscape

        fields = dict(
            trigger_step=trigger, item=item, run_id="r", verdict_step="v", via="change-request",
            at=at, note="n", source="unknown", authors=None)
        fields.update(kw)
        return ReviewEscape(**fields)

    def test_record_escape_is_idempotent_on_the_trigger_step(self):
        s = self.make_store()
        s.record_escape(self._escape("t1", "i1", "2026-10-02T10:00:00+01:00", note="first"))
        s.record_escape(self._escape("t1", "i1", "2026-10-02T11:00:00+01:00", note="second"))
        rows = s.escapes_since("2026-10-01")
        self.assertEqual([(e.trigger_step, e.note) for e in rows], [("t1", "first")])

    def test_an_escape_keeps_its_comments(self):
        s = self.make_store()
        comments = '[{"key": "mention:7", "author": "ken", "source": "trusted"}]'
        s.record_escape(self._escape("t1", "i1", "2026-10-02T10:00:00+01:00", comments=comments))
        s.record_escape(self._escape("t2", "i1", "2026-10-02T11:00:00+01:00"))
        self.assertEqual([e.comments for e in s.escapes_since("")], [comments, None])

    def test_escapes_since_filters_on_the_date_prefix_of_at(self):
        s = self.make_store()
        s.record_escape(self._escape("t1", "i1", "2026-09-30T23:59:59+01:00"))
        s.record_escape(self._escape("t2", "i1", "2026-10-01T00:00:01+01:00"))
        s.record_escape(self._escape("t3", "i1", "2026-10-05T08:00:00+01:00"))
        self.assertEqual(
            [e.trigger_step for e in s.escapes_since("2026-10-01")], ["t2", "t3"])

    def test_deleting_an_item_removes_its_escape_rows(self):
        s = self.make_store()
        keep = s.create_item("k", "d", shortcode="LC")
        gone = s.create_item("g", "d", shortcode="LC")
        s.record_escape(self._escape("t1", keep, "2026-10-02T10:00:00+01:00"))
        s.record_escape(self._escape("t2", gone, "2026-10-02T10:00:00+01:00"))
        s.delete(gone)
        self.assertEqual([e.trigger_step for e in s.escapes_since("")], ["t1"])

    def test_artifacts_of_type_returns_internal_ones_across_nodes_in_insertion_order(self):
        s = self.make_store()
        a = s.create_item("a", "d", shortcode="LC")
        b = s.create_item("b", "d", shortcode="LC")
        s.add_artifact(a, "caused-by", "x", internal=True)
        s.add_artifact(b, "caused-by", "y")
        s.add_artifact(a, "other", "z")
        s.add_artifact(a, "caused-by", "w", internal=True)
        found = s.artifacts_of_type("caused-by")
        self.assertEqual([(i, art.value) for i, art in found], [(a, "x"), (b, "y"), (a, "w")])
        self.assertTrue(found[0][1].internal)

    def test_schedule_run_request_is_recorded_idempotently_and_cleared(self):
        s = self.make_store()
        self.assertFalse(s.schedule_run_requested("weekly"))
        s.request_schedule_run("weekly")
        s.request_schedule_run("weekly")
        self.assertTrue(s.schedule_run_requested("weekly"))
        self.assertFalse(s.schedule_run_requested("other"))
        s.clear_schedule_run_request("weekly")
        self.assertFalse(s.schedule_run_requested("weekly"))

    def test_complete_step_atomic_wins_and_files_successor(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "w1")
        won, new = s.complete_step_atomic(
            tid, "done", "w1", NodeSpec(stage="review", role="agent",
                     item=s.get_step(tid).item))
        self.assertTrue(won)
        self.assertIsNotNone(new)
        self.assertEqual(s.get_node(tid).state, "done")
        self.assertEqual(s.get_node(tid).outcome, "done")

    def _successors_of(self, s, tid):
        item = s.get_step(tid).item
        return [c for c in s.children(item) if getattr(c, "previous_step", None) == tid]

    def _spec_for(self, s, tid):
        return NodeSpec(stage="resolve", role="agent", item=s.get_step(tid).item, previous=tid)

    def test_a_reclosed_step_with_an_open_successor_adds_no_second_successor(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        won, first = s.complete_step_atomic(tid, "done", "", self._spec_for(s, tid))
        self.assertTrue(won)
        s.update_state(tid, "open")
        won, second = s.complete_step_atomic(tid, "done", "", self._spec_for(s, tid))
        self.assertTrue(won)
        self.assertIsNone(second)
        self.assertEqual(s.get_node(tid).state, "done")
        self.assertEqual([c.id for c in self._successors_of(s, tid)], [first])

    def test_a_closed_step_with_no_successor_still_gets_one(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        won, new = s.complete_step_atomic(tid, "done", "", self._spec_for(s, tid))
        self.assertTrue(won)
        self.assertIsNotNone(new)
        self.assertEqual(len(self._successors_of(s, tid)), 1)

    def test_a_reclosed_step_whose_successor_is_done_gets_a_fresh_successor(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        _, first = s.complete_step_atomic(tid, "done", "", self._spec_for(s, tid))
        s.update_state(first, "done")
        s.update_state(tid, "open")
        won, second = s.complete_step_atomic(tid, "done", "", self._spec_for(s, tid))
        self.assertTrue(won)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        successors = self._successors_of(s, tid)
        self.assertEqual(len(successors), 2)
        self.assertEqual(
            sorted(c.state == "done" for c in successors), [False, True])

    def test_complete_step_atomic_already_done_loses(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "w1")
        s.complete_step_atomic(tid, "done", "w1", None)
        won, new = s.complete_step_atomic(tid, "done", "w1", NodeSpec(stage="review"))
        self.assertFalse(won)
        self.assertIsNone(new)

    def test_complete_step_atomic_fences_mismatched_assignee(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "w1")
        won, new = s.complete_step_atomic(
            tid, "done", "w2", NodeSpec(stage="review"))
        self.assertFalse(won)
        self.assertIsNone(new)
        self.assertEqual(s.get_node(tid).state, "running")

    def test_complete_step_atomic_empty_assignee_not_fenced(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "w1")
        won, _ = s.complete_step_atomic(tid, "done", "", None)
        self.assertTrue(won)
        self.assertEqual(s.get_node(tid).state, "done")

    def test_complete_step_atomic_worker_can_complete_an_unclaimed_step(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        won, new = s.complete_step_atomic(
            tid, "done", "handle-feedback-worker",
            NodeSpec(stage="review", role="agent",
                     item=s.get_step(tid).item))
        self.assertTrue(won)
        self.assertIsNotNone(new)
        self.assertEqual(s.get_node(tid).state, "done")

    def test_stale_claimant_cannot_complete_after_reclaim(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        claimed = s.claim_ready("agent")
        spawnid = claimed.claimed_by
        s.reclaim(tid)
        won, _ = s.complete_step_atomic(tid, "done", spawnid, None)
        self.assertFalse(won)
        self.assertNotEqual(s.get_node(tid).state, "done")

    def test_human_can_close_a_reclaimed_step(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.reclaim(tid)
        won, _ = s.complete_step_atomic(tid, "done", "", None)
        self.assertTrue(won)

    def test_label_add_visible_as_role(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.label_add(tid, "for:reviewer")
        self.assertEqual(s.get_node(tid).role, "reviewer")

    def test_label_remove_clears_role(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.label_remove(tid, "for:agent")
        self.assertIsNone(s.get_node(tid).role)

    def test_labels_of_reflects_add_and_remove(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.label_add(tid, "ci-pending")
        s.label_add(tid, "ci-released:1")
        self.assertEqual(set(s.labels_of(tid)), {"ci-pending", "ci-released:1"})
        s.label_remove(tid, "ci-pending")
        self.assertEqual(set(s.labels_of(tid)), {"ci-released:1"})

    def test_labels_of_many_matches_labels_of(self):
        s = self.make_store()
        labelled = self._step(s, "a")
        plain = self._step(s, "b")
        s.label_add(labelled, "ci-pending")
        s.label_add(labelled, "ci-released:1")
        got = s.labels_of_many([labelled, plain, "NOPE-1"])
        self.assertTrue(got[labelled])
        self.assertEqual(set(got[labelled]), set(s.labels_of(labelled)))
        self.assertEqual(got[plain], [])
        self.assertEqual(got["NOPE-1"], [])

    def test_children_of_many_matches_children(self):
        s = self.make_store()
        with_steps = s.create_item("a", "d", shortcode="LC")
        without = s.create_item("b", "d", shortcode="LC")
        s.create_step(item=with_steps)
        s.create_step(item=with_steps)
        got = s.children_of_many([with_steps, without, "NOPE-1"])
        self.assertTrue(got[with_steps])
        self.assertEqual(
            sorted(c.id for c in got[with_steps]), sorted(c.id for c in s.children(with_steps))
        )
        self.assertEqual(got[without], [])
        self.assertEqual(got["NOPE-1"], [])

    def test_step_usages_of_many_matches_children(self):
        import dataclasses
        s = self.make_store()
        item_a = s.create_item("a", "d", shortcode="LC")
        item_empty = s.create_item("b", "d", shortcode="LC")
        agent = s.create_step(stage="build", role="agent", item=item_a)
        s.create_step(stage="human-review", role="human", item=item_a)
        unpriced = s.create_step(stage="review", role="agent", item=item_a)
        s.claim_ready("agent")
        s.accrue_active_seconds([agent], 90)
        seed_usage(s, agent, 100, 10, 5, 2, 1.25, "list", 7)
        seed_usage(s, unpriced, 10, 1, 0, 0, 0.0, "unpriced", None)
        got = s.step_usages_of_many([item_a, item_empty, "NOPE-1", item_a])
        self.assertEqual(set(got), {item_a, item_empty, "NOPE-1"})
        by_id = {u.id: u for u in got[item_a]}
        children = {c.id: c for c in s.children(item_a)}
        self.assertEqual(set(by_id), set(children))
        self.assertEqual(len(got[item_a]), 3)
        for sid, usage in by_id.items():
            for f in dataclasses.fields(usage):
                self.assertEqual(getattr(usage, f.name), getattr(children[sid], f.name), f.name)
        self.assertEqual(got[item_empty], [])
        self.assertEqual(got["NOPE-1"], [])

    def test_step_whens_matches_all_steps_including_done(self):
        s = self.make_store()
        item_a = s.create_item("a", "d", shortcode="LC")
        item_b = s.create_item("b", "d", shortcode="LC")
        s.create_step(stage="build", role="agent", item=item_a)
        s.create_step(stage="review", role="agent", item=item_b)
        s.create_step(stage="human-review", role="human", item=item_a)
        s.claim_ready("agent")
        steps = s.all_steps_including_done()
        whens = s.step_whens()
        self.assertTrue(whens)
        self.assertEqual([w.id for w in whens], [t.id for t in steps])
        for when, step in zip(whens, steps):
            self.assertEqual(
                (when.id, when.item, when.stage, when.created_at),
                (step.id, step.item, step.stage, step.created_at))

    def test_step_usages_of_many_of_an_empty_list_is_empty(self):
        self.assertEqual(self.make_store().step_usages_of_many([]), {})

    def test_item_workflows_of_many_matches_item_workflow(self):
        s = self.make_store()
        pinned = s.create_item("a", "d", shortcode="LC", workflow="o/w@v1")
        plain = s.create_item("b", "d", shortcode="LC")
        step = s.create_step(item=pinned)
        got = s.item_workflows_of_many([pinned, plain, step, "NOPE-1"])
        self.assertEqual(got[pinned], "o/w@v1")
        self.assertEqual(got[pinned], s.item_workflow(pinned))
        self.assertIsNone(got[plain])
        self.assertIsNone(got[step])
        self.assertIsNone(got["NOPE-1"])
        self.assertEqual(set(got), {pinned, plain, step, "NOPE-1"})

    def test_nodes_of_many_matches_get_node_and_omits_unknown_ids(self):
        s = self.make_store()
        item = s.create_item("a", "d", shortcode="LC")
        step = s.create_step(item=item)
        got = s.nodes_of_many([step, item, "NOPE-1", step])
        self.assertEqual(got[step], s.get_node(step))
        self.assertEqual(got[item], s.get_node(item))
        self.assertNotIn("NOPE-1", got)
        self.assertEqual(len(got), 2)

    def test_runs_of_many_matches_runs_of(self):
        s = self.make_store()
        with_runs = s.create_item("a", "d", shortcode="LC")
        without = s.create_item("b", "d", shortcode="LC")
        s.open_pass(with_runs)
        s.open_run(with_runs, s.current_pass(with_runs).id, "code")
        s.open_run(with_runs, s.current_pass(with_runs).id, "spec")
        got = s.runs_of_many([with_runs, without, "NOPE-1"])
        self.assertEqual(len(got[with_runs]), 2)
        self.assertEqual(got[with_runs], s.runs_of(with_runs))
        self.assertEqual(got[without], [])
        self.assertEqual(got["NOPE-1"], [])

    def test_history_of_many_matches_history(self):
        s = self.make_store()
        claimed = self._step(s, "a", role="agent")
        untouched = self._step(s, "b", role="human")
        s.claim_ready("agent")
        s.complete_node(claimed, "done")
        got = s.history_of_many([claimed, untouched, "NOPE-1"])
        self.assertTrue(got[claimed])
        self.assertEqual(got[claimed], s.history(claimed))
        self.assertEqual(got[untouched], [])
        self.assertEqual(got["NOPE-1"], [])

    def test_bulk_reads_map_unknown_and_empty_ids_to_empty_lists(self):
        s = self.make_store()
        self.assertEqual(s.labels_of_many(["X-1", "X-1"]), {"X-1": []})
        self.assertEqual(s.children_of_many(["X-1"]), {"X-1": []})
        self.assertEqual(s.history_of_many(["X-1"]), {"X-1": []})

    def test_items_with_label_returns_done_and_open_items_and_only_the_labelled(self):
        s = self.make_store()
        open_item = s.create_item("open", "d", shortcode="LC")
        done_item = s.create_item("done", "d", shortcode="LC")
        other = s.create_item("other", "d", shortcode="LC")
        s.label_add(open_item, "schedule:weekly")
        s.label_add(done_item, "schedule:weekly")
        s.label_add(other, "schedule:daily")
        s.complete_node(done_item, "merged")

        found = s.items_with_label("schedule:weekly")

        self.assertEqual({i.id for i in found}, {open_item, done_item})
        self.assertEqual({i.state for i in found}, {s.get_item(open_item).state, "done"})
        self.assertEqual(s.items_with_label("schedule:none"), [])

    def test_assign_shows_running(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "worker-1")
        self.assertEqual(s.get_node(tid).state, "running")

    def test_close_status_is_done(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.complete_node(tid, "done")
        self.assertEqual(s.get_node(tid).state, "done")

    def test_outcome_preserved(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.complete_node(tid, "rejected")
        self.assertEqual(s.get_node(tid).outcome, "rejected")

    def test_close_overrides_in_progress(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.assign(tid, "worker-1")
        s.complete_node(tid, "done")
        self.assertEqual(s.get_node(tid).state, "done")

    def test_note_roundtrip(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note(tid, "from review: lgtm")
        self.assertIn("from review: lgtm", s.get_node(tid).notes)

    def test_notes_append(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note(tid, "alpha")
        s.note(tid, "beta")
        notes = s.get_node(tid).notes
        self.assertIn("alpha", notes)
        self.assertIn("beta", notes)

    def test_set_notes_replaces_existing_notes(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note(tid, "alpha")
        s.set_notes(tid, "replacement")
        notes = s.get_node(tid).notes
        self.assertEqual(notes, "replacement")

    def test_set_notes_empty_clears_notes(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note(tid, "alpha")
        s.set_notes(tid, "")
        self.assertFalse(s.get_node(tid).notes)

    def test_note_condition_repeated_collapses_to_one_growing_line(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "gh read failed")
        once = s.get_node(tid).notes
        s.note_condition(tid, "gh read failed")
        twice = s.get_node(tid).notes
        self.assertEqual(len(twice.splitlines()), 1)
        self.assertNotEqual(once, twice)
        self.assertIn("x2", twice)

    def test_note_condition_different_text_appends_a_new_line(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "condition A")
        s.note_condition(tid, "condition B")
        lines = s.get_node(tid).notes.splitlines()
        self.assertEqual(len(lines), 2)

    def test_clear_condition_removes_only_prefixed_lines_and_keeps_order(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "other one")
        s.note_condition(tid, "pr-feedback: waiting")
        s.note_condition(tid, "other two")

        s.clear_condition(tid, "pr-feedback:")

        lines = s.get_node(tid).notes.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("other one"))
        self.assertTrue(lines[1].startswith("other two"))

    def test_clear_condition_on_the_last_prefixed_line_leaves_no_notes(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "pr-feedback: waiting")

        s.clear_condition(tid, "pr-feedback:")

        self.assertFalse(s.get_node(tid).notes)

    def test_clear_condition_on_a_step_with_no_notes_is_a_noop(self):
        s = self.make_store()
        tid = self._step(s, "t")

        s.clear_condition(tid, "pr-feedback:")

        self.assertFalse(s.get_node(tid).notes)

    def test_note_condition_non_adjacent_recurrence_starts_a_fresh_line(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "A")
        s.note_condition(tid, "B")
        s.note_condition(tid, "A")
        lines = s.get_node(tid).notes.splitlines()
        self.assertEqual(len(lines), 3)

    def test_note_condition_normalizes_embedded_newlines_and_still_dedupes(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note_condition(tid, "line one\nline two")
        s.note_condition(tid, "line one\nline two")
        lines = s.get_node(tid).notes.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("x2", lines[0])

    def test_note_condition_does_not_upgrade_a_plain_note(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.note(tid, "X")
        s.note_condition(tid, "X")
        lines = s.get_node(tid).notes.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "X")

    def test_note_condition_unknown_node_raises_node_not_found(self):
        s = self.make_store()
        with self.assertRaises(NodeNotFoundError):
            s.note_condition("does-not-exist", "gh read failed")

    def test_add_artifact_on_an_unknown_id_refuses_naming_it_and_writes_nothing(self):
        s = self.make_store()
        for unknown in ("LC-999", "LC-999.1"):
            with self.subTest(unknown=unknown):
                with self.assertRaises(NodeNotFoundError) as caught:
                    s.add_artifact(unknown, "brief", "x")

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)
        self.assertEqual(s.artifacts_of_type("brief"), [])

    def test_replace_artifact_on_an_unknown_id_refuses_naming_it_and_writes_nothing(self):
        s = self.make_store()
        for unknown in ("LC-999", "LC-999.1"):
            with self.subTest(unknown=unknown):
                with self.assertRaises(NodeNotFoundError) as caught:
                    s.replace_artifact(unknown, "brief", "x")

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)
        self.assertEqual(s.artifacts_of_type("brief"), [])

    def test_repo_on_an_unknown_id_refuses_naming_it(self):
        s = self.make_store()
        for write in (s.add_artifact, s.replace_artifact):
            with self.subTest(write=write.__name__):
                with self.assertRaises(NodeNotFoundError) as caught:
                    write("LC-999", "repo", "widget")

                self.assertEqual(str(caught.exception), "unknown node 'LC-999'")

    def test_an_unknown_id_is_refused_while_a_known_item_and_step_still_take_artifacts(self):
        s = self.make_store()
        item = s.create_item("i", "d", shortcode="LC")
        step = s.create_step(stage="build", role="agent", item=item)

        s.add_artifact(item, "brief", "on-item")
        s.add_artifact(step, "brief", "on-step")
        with self.assertRaises(NodeNotFoundError):
            s.add_artifact("LC-999", "brief", "lost")

        self.assertEqual(
            [(i, a.value) for i, a in s.artifacts_of_type("brief")],
            [(item, "on-item"), (step, "on-step")],
        )

    def test_item_artifacts_reads_an_unknown_id_as_empty_beside_a_known_item_and_step(self):
        s = self.make_store()
        item = s.create_item("i", "d", shortcode="LC")
        step = s.create_step(stage="build", role="agent", item=item)
        s.add_artifact(item, "brief", "on-item")
        s.add_artifact(step, "brief", "on-step")

        self.assertEqual([a.value for a in s.item_artifacts(item)], ["on-item"])
        self.assertEqual([a.value for a in s.item_artifacts(step)], ["on-step"])
        for unknown in ("LC-999", "LC-999.1"):
            with self.subTest(unknown=unknown):
                self.assertEqual(s.item_artifacts(unknown), [])

    def test_remove_artifact_on_an_unknown_id_refuses_naming_it_and_removes_nothing(self):
        s = self.make_store()
        item = s.create_item("i", "d", shortcode="LC")
        s.add_artifact(item, "brief", "kept")

        for unknown in ("LC-999", "LC-999.1"):
            with self.subTest(unknown=unknown):
                with self.assertRaises(NodeNotFoundError) as caught:
                    s.remove_artifact(unknown, "brief")

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)
        self.assertEqual(
            [(i, a.value) for i, a in s.artifacts_of_type("brief")], [(item, "kept")]
        )

    def test_repo_on_a_step_refuses_naming_its_item_and_leaves_the_item_repo(self):
        s = self.make_store()
        item = s.create_item("i", "d", shortcode="LC")
        step = s.create_step(stage="build", role="agent", item=item)
        s.add_artifact(item, "repo", "widget")

        for write in (s.add_artifact, s.replace_artifact):
            with self.subTest(write=write.__name__):
                with self.assertRaises(StoreError) as caught:
                    write(step, "repo", "other")

                self.assertEqual(
                    str(caught.exception),
                    "'%s' is a step - repo belongs to its item '%s'" % (step, item),
                )
        self.assertEqual(s.get_item(item).repo, "widget")

    def test_repo_on_an_item_still_writes_beside_a_refused_step(self):
        s = self.make_store()
        item = s.create_item("i", "d", shortcode="LC")
        step = s.create_step(stage="build", role="agent", item=item)

        with self.assertRaises(StoreError):
            s.add_artifact(step, "repo", "other")
        s.replace_artifact(item, "repo", "widget")

        self.assertEqual(s.get_item(item).repo, "widget")

    def test_get_node_on_an_unknown_id_names_it_a_node(self):
        s = self.make_store()
        for unknown in ("TST-9", "TST-9.1"):
            with self.subTest(unknown=unknown):
                with self.assertRaises(NodeNotFoundError) as caught:
                    s.get_node(unknown)

                self.assertEqual(str(caught.exception), "unknown node '%s'" % unknown)

    def test_get_item_on_an_unknown_id_still_names_it_an_item(self):
        s = self.make_store()
        with self.assertRaises(NodeNotFoundError) as caught:
            s.get_item("TST-9")

        self.assertEqual(str(caught.exception), "unknown item 'TST-9'")

    def test_task_without_deps_is_ready(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertIn(tid, ready_ids)

    def test_task_with_unresolved_dep_not_ready(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertNotIn(blocked, ready_ids)

    def test_all_deps_closed_makes_task_ready(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        s.complete_node(blocker, "done")
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertIn(blocked, ready_ids)

    def test_dep_remove_drops_blocker(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        s.dep_remove(blocked, blocker)
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertIn(blocked, ready_ids)

    def test_dep_remove_of_absent_pair_removes_nothing(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        removed = s.dep_remove(blocked, blocker)
        self.assertFalse(removed)

    def test_dep_remove_returns_whether_a_dep_was_removed(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker)
        self.assertTrue(s.dep_remove(blocked, blocker))
        self.assertFalse(s.dep_remove(blocked, blocker))

    def test_blocked_by_names_a_single_unresolved_dependency(self):
        s = self.make_store()
        dep1 = self._step(s, "dep1", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, dep1)
        node = s.get_node(blocked)
        self.assertEqual(set(node.blocked_by), {dep1})
        self.assertEqual(node.deps, 1)

    def test_blocked_by_names_every_unresolved_dependency_at_once(self):
        s = self.make_store()
        dep1 = self._step(s, "dep1", role="agent")
        dep2 = self._step(s, "dep2", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, dep1)
        s.dep_add(blocked, dep2)
        node = s.get_node(blocked)
        self.assertEqual(set(node.blocked_by), {dep1, dep2})
        self.assertEqual(node.deps, 2)

    def test_blocked_by_drops_only_the_dependency_that_closed(self):
        s = self.make_store()
        dep1 = self._step(s, "dep1", role="agent")
        dep2 = self._step(s, "dep2", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, dep1)
        s.dep_add(blocked, dep2)
        s.complete_node(dep1, "done")
        node = s.get_node(blocked)
        self.assertEqual(set(node.blocked_by), {dep2})
        self.assertEqual(node.deps, 1)

    def test_blocked_by_drops_a_deleted_dependency(self):
        s = self.make_store()
        dep1 = self._step(s, "dep1", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, dep1)
        s.delete(dep1)
        node = s.get_node(blocked)
        self.assertEqual(node.blocked_by, [])
        self.assertEqual(node.deps, 0)

    def test_an_item_with_a_gated_entry_step_names_the_blocker(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        item = s.create_item("gated", "a description", shortcode="GRID")
        gated = s.create_step(stage="build", role="agent", item=item)
        s.dep_add(gated, blocker)
        node = s.get_node(item)
        self.assertEqual(node.blocked_by, [blocker])
        self.assertEqual(node.deps, 1)

    def test_an_item_with_a_running_step_lists_no_step_blockers(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        item = s.create_item("busy", "a description", shortcode="GRID")
        running = s.create_step(stage="build", role="agent", item=item)
        gated = s.create_step(stage="review", role="agent", item=item)
        s.dep_add(gated, blocker)
        self.assertEqual(s.claim_ready("agent", "w1", item=item).id, running)
        node = s.get_node(item)
        self.assertEqual(node.blocked_by, [])
        self.assertEqual(node.deps, 0)

    def test_a_sliced_item_gated_on_itself_reports_no_blockers(self):
        s = self.make_store()
        item = s.create_item("sliced", "a description", shortcode="GRID")
        s.create_step(stage="build", role="agent", item=item)
        slice2 = s.create_step(stage="build", role="agent", item=item)
        s.dep_add(slice2, item)
        node = s.get_node(item)
        self.assertEqual(node.blocked_by, [])
        self.assertEqual(node.deps, 0)

    def test_delete_removes_the_items_passes_and_runs_and_leaves_another_items_alone(self):
        s = self.make_store()
        gone = s.create_item("gone", "a description", shortcode="GRID")
        kept = s.create_item("kept", "a description", shortcode="GRID")
        s.open_run(gone, s.open_pass(gone), "amend")
        kept_pass = s.open_pass(kept)
        kept_run = s.open_run(kept, kept_pass, "amend")

        s.delete(gone)

        self.assertEqual(s.passes_of(gone), [])
        self.assertEqual(s.runs_of(gone), [])
        self.assertEqual([p.id for p in s.passes_of(kept)], [kept_pass])
        self.assertEqual([r.id for r in s.runs_of(kept)], [kept_run])

    def test_find_node_returns_none_for_a_missing_id_and_the_node_for_an_item_and_a_step(self):
        s = self.make_store()
        item = s.create_item("it", "d", shortcode="GRID")
        step = s.create_step(stage="gate", role="human", item=item)
        self.assertIsNone(s.find_node("nope"))
        self.assertEqual(s.find_node(item).id, item)
        self.assertEqual(s.find_node(step).id, step)
        s.delete(step)
        self.assertIsNone(s.find_node(step))

    def test_delete_nulls_watched_and_previous_step_on_other_steps(self):
        s = self.make_store()
        item = s.create_item("it", "d", shortcode="GRID")
        gate = s.create_step(stage="gate", role="human", item=item)
        follower = s.create_step(stage="next", role="agent", item=item, previous=gate)
        watcher = s.create_step(stage="pr-feedback", role="agent", item=item)
        s.set_watched_step(watcher, gate)
        s.delete(gate)
        self.assertIsNone(s.get_node(follower).previous_step)
        self.assertIsNone(s.get_node(watcher).watched_step)

    def test_delete_withdraws_holds_naming_the_node_and_keeps_the_row_for_dedupe(self):
        s = self.make_store()
        item = s.create_item("it", "d", shortcode="GRID")
        step = s.create_step(stage="triage", role="agent", item=item)
        s.file_hold("run", "k1", "a", "body", None, None, 1.0)
        s.attach_hold("run", "k1", item, step)
        s.delete(step)
        self.assertEqual(s.open_holds("run"), [])
        row = held_comment(s, "run", "k1")
        self.assertEqual(row.state, "withdrawn")
        self.assertIsNone(row.step_id)
        self.assertIsNotNone(row.decided_at)
        self.assertFalse(s.file_hold("run", "k1", "a", "body", None, None, 1.0))

    def test_delete_withdraws_an_approved_hold_naming_the_node(self):
        s = self.make_store()
        item = s.create_item("it", "d", shortcode="GRID")
        step = s.create_step(stage="triage", role="agent", item=item)
        s.file_hold("run", "k1", "a", "body", None, None, 1.0)
        s.attach_hold("run", "k1", item, step)
        seed_hold_state(s, step, "approved")
        s.delete(step)
        self.assertEqual(s.approved_holds("run"), [])
        self.assertEqual(held_comment(s, "run", "k1").state, "withdrawn")

    def test_delete_drops_holds_of_the_deleted_items_runs(self):
        s = self.make_store()
        gone = s.create_item("gone", "d", shortcode="GRID")
        run = s.open_run(gone, s.open_pass(gone), "code")
        s.file_hold(run, "k1", "a", "body", None, None, 1.0)
        s.delete(gone)
        self.assertIsNone(held_comment(s, run, "k1"))

    def test_delete_removes_the_steps_frozen_inputs(self):
        s = self.make_store()
        item = s.create_item("owner", "d", shortcode="GRID")
        step = s.create_step(stage="build", role="agent", item=item)
        s.save_step_inputs(step, "now", "{}")
        s.delete(step)
        self.assertIsNone(s.step_inputs(step))

    def test_discard_attempt_removes_one_items_records_and_leaves_anothers(self):
        from lightcycle.domain.feedback import ReviewEscape

        s = self.make_store()
        items = [s.create_item(name, "d", shortcode="GRID") for name in ("gone", "kept")]
        seeded = {}
        for item in items:
            pid = s.open_pass(item)
            run = s.open_run(item, pid, "code")
            s.label_add(pid, "retroed")
            s.file_hold(run, "k1", "a", "body", None, None, 1.0)
            s.update_state(item, "queued")
            s.record_escape(ReviewEscape(
                "%s-trigger" % item, item, run, "%s-verdict" % item, "ci", "2026-01-01T00:00:00",
                None, "ci", "", ""))
            seeded[item] = (pid, run)
        gone, kept = items

        s.discard_attempt(gone)

        pid, run = seeded[gone]
        self.assertEqual(s.passes_of(gone), [])
        self.assertEqual(s.runs_of(gone), [])
        self.assertEqual(s.history(gone), [])
        self.assertEqual(s.labels_of(pid), [])
        self.assertIsNone(held_comment(s, run, "k1"))
        pid, run = seeded[kept]
        self.assertEqual([p.id for p in s.passes_of(kept)], [pid])
        self.assertEqual([r.id for r in s.runs_of(kept)], [run])
        self.assertTrue(s.history(kept))
        self.assertEqual(s.labels_of(pid), ["retroed"])
        self.assertIsNotNone(held_comment(s, run, "k1"))
        self.assertEqual([e.item for e in s.escapes_since("2025-01-01")], [kept])

    def test_delete_removes_resolves_resolved_by_and_filed_from_artifacts_naming_the_node_and_no_other(self):
        s = self.make_store()
        gone = s.create_item("gone", "d", shortcode="GRID")
        other = s.create_item("other", "d", shortcode="GRID")
        kept = s.create_item("kept", "d", shortcode="GRID")
        for atype in ("resolves", "resolved-by", "filed-from"):
            s.add_artifact(other, atype, gone, internal=True)
        s.add_artifact(other, "resolves", kept, internal=True)
        s.add_artifact(other, "note", gone)
        s.delete(gone)
        pairs = [(a.type, a.value) for a in s.item_artifacts(other)]
        self.assertEqual(pairs, [("resolves", kept), ("note", gone)])

    def test_blocked_by_empty_when_no_dependencies(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        node = s.get_node(tid)
        self.assertEqual(node.blocked_by, [])
        self.assertEqual(node.deps, 0)

    def test_dep_remove_leaves_unrelated_deps_untouched(self):
        s = self.make_store()
        blocker1 = self._step(s, "blocker1", role="agent")
        blocker2 = self._step(s, "blocker2", role="agent")
        blocked = self._step(s, "blocked", role="agent")
        s.dep_add(blocked, blocker1)
        s.dep_add(blocked, blocker2)
        s.dep_remove(blocked, blocker1)
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertNotIn(blocked, ready_ids)
        s.complete_node(blocker2, "done")
        ready_ids = [t.id for t in s.ready_steps()]
        self.assertIn(blocked, ready_ids)

    def test_claim_ready_matches_role_label(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        result = s.claim_ready("agent")
        self.assertEqual(result.id, tid)

    def test_claim_ready_wrong_role_returns_none(self):
        s = self.make_store()
        self._step(s, "t", role="human")
        self.assertIsNone(s.claim_ready("agent"))

    def test_claim_ready_stage_filter_prefers_the_matching_stage_over_an_earlier_ready_step_of_the_same_role_and_item(self):
        s = self.make_store()
        first = self._step(s, "t", role="agent", stage="review-conflict")
        item = s.get_step(first).item
        self._step(s, "t2", role="agent", stage="await-merge", item=item)
        claimed = s.claim_ready("agent", stage="await-merge")
        self.assertEqual(claimed.stage, "await-merge")

    def test_claim_ready_item_filter_excludes_a_ready_step_of_the_same_role_in_a_different_item(self):
        s = self.make_store()
        self._step(s, "a", role="agent")
        b = self._step(s, "b", role="agent")
        b_item = s.get_step(b).item
        claimed = s.claim_ready("agent", item=b_item)
        self.assertEqual(claimed.item, b_item)

    def test_claim_ready_without_item_or_stage_returns_the_first_ready_step_of_the_role_as_before(self):
        s = self.make_store()
        first = self._step(s, "t", role="agent", stage="review-conflict")
        item = s.get_step(first).item
        self._step(s, "t2", role="agent", stage="await-merge", item=item)
        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.id, first)

    def test_claim_ready_never_produces_a_claimed_step_with_no_owner(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.id, tid)
        self.assertTrue(claimed.claimed_by)
        self.assertTrue(all(t.claimed_by for t in s.claimed_steps()))

    def test_claim_ready_exclude_skips_the_excluded_ids_and_claims_another_of_the_role(self):
        s = self.make_store()
        first = self._step(s, "a", role="agent")
        second = self._step(s, "b", role="agent")
        claimed = s.claim_ready("agent", exclude=(first,))
        self.assertEqual(claimed.id, second)

    def test_claim_ready_returns_none_when_only_excluded_steps_remain(self):
        s = self.make_store()
        only = self._step(s, "a", role="agent")
        self.assertIsNone(s.claim_ready("agent", exclude=(only,)))
        self.assertEqual(s.claim_ready("agent").id, only)

    def test_a_step_never_metered_has_no_api_call_count(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        self.assertIsNone(s.get_node(tid).usage_api_calls)
        self.assertIn("usage_api_calls", s.get_node(tid).as_dict())

    def test_record_gh_calls_twice_for_one_spawn_leaves_the_last_value(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.record_gh_calls("spawn-a", tid, 2)
        s.record_gh_calls("spawn-a", tid, 5)
        self.assertEqual(s.get_node(tid).usage_api_calls, 5)

    def test_record_gh_calls_for_two_spawns_of_one_step_sums_them(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        other = self._step(s, "u", role="agent")
        s.record_gh_calls("spawn-a", tid, 4)
        s.record_gh_calls("spawn-b", tid, 3)
        s.record_gh_calls("spawn-c", other, 9)
        self.assertEqual(s.get_node(tid).usage_api_calls, 7)
        self.assertEqual(s.get_node(other).usage_api_calls, 9)

    def test_create_item_with_a_shortcode_mints_prefixed_ids_from_a_per_prefix_counter(self):
        s = self.make_store()
        horde_first = s.create_item("h1", "a description", shortcode="HORDE")
        saga_first = s.create_item("s1", "a description", shortcode="SAGA")
        horde_second = s.create_item("h2", "a description", shortcode="HORDE")
        self.assertEqual((horde_first, saga_first, horde_second), ("HORDE-1", "SAGA-1", "HORDE-2"))

    def test_create_item_with_an_explicit_id_ignores_the_shortcode(self):
        s = self.make_store()
        iid = s.create_item("item: foo", "a description", shortcode="HORDE", id="fixed-1")
        self.assertEqual(iid, "fixed-1")
        self.assertEqual(s.create_item("h1", "a description", shortcode="HORDE"), "HORDE-1")

    def test_create_item_with_neither_id_nor_shortcode_refuses_rather_than_falling_back(self):
        s = self.make_store()
        with self.assertRaises(ValueError):
            s.create_item("item: foo", "a description")
        with self.assertRaises(ValueError):
            s.create_item("item: foo", "a description", shortcode="")

    def test_reassign_to_human_is_waiting(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        RouteStepService(s).route(tid, "human")
        self.assertEqual(s.get_node(tid).state, "waiting")

    def test_reassign_to_an_agent_role_is_queued(self):
        s = self.make_store()
        tid = self._step(s, "t", role="human")
        RouteStepService(s).route(tid, "some-agent-role")
        self.assertEqual(s.get_node(tid).state, "queued")

    def test_reclaim_is_queued(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.reclaim(tid)
        self.assertEqual(s.get_node(tid).state, "queued")

    def test_reclaim_leaves_a_done_step_untouched(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_step_atomic(tid, "done", s.get_node(tid).claimed_by, None)
        before = s.get_node(tid)
        history = list(s.history(tid))
        s.reclaim(tid)
        after = s.get_node(tid)
        self.assertEqual(after.state, "done")
        self.assertEqual(after.outcome, before.outcome)
        self.assertEqual(after.closed_at, before.closed_at)
        self.assertEqual(list(s.history(tid)), history)

    def test_reclaim_clears_assignee(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        self.assertTrue(s.get_node(tid).claimed_by)
        s.reclaim(tid)
        self.assertFalse(s.get_node(tid).claimed_by)

    def test_reclaimed_step_is_claimable_again(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.id, tid)
        s.reclaim(tid)
        reclaimed = s.claim_ready("agent")
        self.assertEqual(reclaimed.id, tid)

    def test_reassigned_to_human_then_back_to_agent_is_claimable_again(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.id, tid)
        RouteStepService(s).route(tid, "human")
        RouteStepService(s).route(tid, "agent")
        reclaimed = s.claim_ready("agent")
        self.assertEqual(reclaimed.id, tid)

    def test_story_artifacts_roundtrip(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "specs/foo.md")
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].type, "spec")
        self.assertEqual(arts[0].value, "specs/foo.md")

    def test_add_artifact_still_appends_same_type(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "feedback", "first note")
        s.add_artifact(sid, "feedback", "second note")
        arts = [a for a in s.item_artifacts(sid) if a.type == "feedback"]
        self.assertEqual(len(arts), 2)

    def test_replace_artifact_replaces_existing_same_type(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "specs/old.md")
        s.replace_artifact(sid, "spec", "specs/new.md")
        arts = s.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/new.md")

    def test_remove_artifact_deletes_every_artifact_of_the_type_and_no_other(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "teardown-refused", "one", internal=True)
        s.add_artifact(sid, "teardown-refused", "two", label="x", internal=True)
        s.add_artifact(sid, "spec", "specs/keep.md")
        s.remove_artifact(sid, "teardown-refused")
        self.assertEqual([a.type for a in s.item_artifacts(sid)], ["spec"])
        s.remove_artifact(sid, "teardown-refused")
        self.assertEqual([a.type for a in s.item_artifacts(sid)], ["spec"])

    def test_remove_artifact_is_undone_by_a_rolled_back_transaction(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "specs/keep.md")
        with self.assertRaises(RuntimeError):
            with s.transaction():
                s.remove_artifact(sid, "spec")
                raise RuntimeError("abort")
        self.assertEqual([a.type for a in s.item_artifacts(sid)], ["spec"])

    def test_remove_labelled_artifact_removes_only_that_label(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "design", "plain")
        s.add_artifact(sid, "design", "one", label="x")
        s.add_artifact(sid, "design", "two", label="y")
        s.add_artifact(sid, "findings", "f", label="x")

        def left():
            return [(a.type, a.value) for a in s.item_artifacts(sid)]

        s.remove_labelled_artifact(sid, "design", "x")
        self.assertEqual(left(), [("design", "plain"), ("design", "two"), ("findings", "f")])
        s.remove_labelled_artifact(sid, "design", None)
        self.assertEqual(left(), [("design", "two"), ("findings", "f")])
        with self.assertRaisesRegex(NodeNotFoundError, "unknown node 'GRID-999'"):
            s.remove_labelled_artifact("GRID-999", "design", None)

    def test_replace_artifact_is_generic_for_any_type(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "app-old")
        s.replace_artifact(sid, "spec", "app-new")
        arts = [a for a in s.item_artifacts(sid) if a.type == "spec"]
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "app-new")

    def test_add_artifact_declared_kind_overrides_type_default(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "pr", "https://gh/1", kind="text")
        arts = s.item_artifacts(sid)
        self.assertEqual(arts[0].kind, "text")

    def test_add_artifact_undeclared_kind_resolves_from_type_table(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "pr", "https://gh/1")
        s.add_artifact(sid, "spec", "specs/foo.md")
        s.add_artifact(sid, "branch", "feat/x")
        s.add_artifact(sid, "resolves", "OTHER-1")
        kinds = {a.type: a.kind for a in s.item_artifacts(sid)}
        self.assertEqual(kinds, {
            "pr": "url", "spec": "filepath",
            "branch": "text", "resolves": "text",
        })

    def test_default_kind_for_resolves_declared_context_artifact_types_to_filepath(self):
        s = self.make_store_with_context_artifact_types({"spec"})
        self.assertEqual(s.default_kind_for("spec"), "filepath")
        self.assertEqual(s.default_kind_for("branch"), "text")

    def test_add_artifact_internal_defaults_false_and_persists_true(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "pr", "https://gh/1")
        s.add_artifact(sid, "reflection", "{}", internal=True)
        arts = {a.type: a for a in s.item_artifacts(sid)}
        self.assertFalse(arts["pr"].internal)
        self.assertTrue(arts["reflection"].internal)

    def test_replace_artifact_applies_declared_and_default_kind_and_internal(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "pr", "https://gh/1")
        s.replace_artifact(sid, "pr", "https://gh/2", kind="text", internal=True)
        arts = [a for a in s.item_artifacts(sid) if a.type == "pr"]
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].kind, "text")
        self.assertTrue(arts[0].internal)

    def test_create_item_is_a_top_level_todo(self):
        s = self.make_store()
        tid = s.create_item("item: foo", "a description", shortcode="GRID")
        node = s.get_node(tid)
        self.assertEqual(node.type, "item")
        self.assertIsNone(node.parent)
        self.assertEqual(node.state, "backlogged")

    def test_an_explicit_shortcode_mints_a_counter_per_prefix(self):
        s = self.make_store()
        self.assertEqual(s.create_item("a", "d", shortcode="X"), "X-1")
        self.assertEqual(s.create_item("b", "d", shortcode="X"), "X-2")
        self.assertEqual(s.create_item("c", "d", shortcode="Y"), "Y-1")

    def test_create_item_with_description(self):
        s = self.make_store()
        tid = s.create_item("my item", "detailed info", shortcode="GRID")
        self.assertEqual(s.get_item(tid).description, "detailed info")

    def test_edit_item_title_and_description(self):
        s = self.make_store()
        tid = s.create_item("old title", "old desc", shortcode="GRID")
        s.edit_node(tid, title="new title", description="new desc")
        t = s.get_item(tid)
        self.assertEqual(t.title, "new title")
        self.assertEqual(t.description, "new desc")

    def test_edit_item_leaves_unspecified_fields_intact(self):
        s = self.make_store()
        tid = s.create_item("title stays", "desc stays", shortcode="GRID")
        s.edit_node(tid, project="p1")
        t = s.get_item(tid)
        self.assertEqual(t.title, "title stays")
        self.assertEqual(t.description, "desc stays")
        self.assertEqual(t.project, "p1")

    def test_a_step_carries_no_description(self):
        s = self.make_store()
        tid = self._step(s, "a step")
        self.assertFalse(hasattr(s.get_step(tid), "description"))

    def test_a_steps_item_is_fixed_at_creation(self):
        s = self.make_store()
        item = s.create_item("owning item", "a description", shortcode="GRID")
        tid = self._step(s, "a step", item=item)
        s.edit_node(tid)
        self.assertEqual(s.get_step(tid).item, item)

    def test_delete_removes_task(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.delete(tid)
        self.assertNotIn(tid, [t.id for t in s.all_nodes()])

    def test_edit_task_parent_omitted_leaves_parent_unchanged(self):
        s = self.make_store()
        item = s.create_item("owning item", "a description", shortcode="GRID")
        tid = self._step(s, "a step", item=item)
        s.edit_node(tid)
        t = s.get_node(tid)
        self.assertEqual(t.item, item)

    def test_set_model_roundtrip(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.set_model(tid, "sonnet")
        self.assertEqual(s.get_node(tid).model, "sonnet")

    def test_set_effort_roundtrip(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self.assertIsNone(s.get_node(tid).effort)
        s.set_effort(tid, "low")
        self.assertEqual(s.get_node(tid).effort, "low")

    def test_set_effort_preserves_model(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.set_model(tid, "sonnet")
        s.set_effort(tid, "high")
        t = s.get_node(tid)
        self.assertEqual((t.model, t.effort), ("sonnet", "high"))

    def test_set_model_preserves_other_metadata(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.set_model(tid, "sonnet")
        t = s.get_node(tid)
        self.assertEqual(t.model, "sonnet")

    def test_update_metadata_preserves_other_metadata(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.set_model(tid, "sonnet")
        t = s.get_node(tid)
        self.assertEqual(t.model, "sonnet")

    def test_update_metadata_persists_resume_fields(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.update_metadata(tid, {"reason": "oops", "tried": "a,b"})
        t = s.get_node(tid)
        self.assertEqual(t.park.reason, "oops")
        self.assertEqual(t.park.tried, "a,b")

    def test_new_step_has_no_active_seconds(self):
        s = self.make_store()
        tid = self._step(s, "t")
        t = s.get_node(tid)
        self.assertIsNone(t.active_seconds)
        self.assertIsNone(t.as_dict()["active_seconds"])

    def test_accrue_active_seconds_accumulates_not_overwrites(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.accrue_active_seconds([tid], 5.0)
        self.assertEqual(s.get_node(tid).active_seconds, 5.0)
        s.accrue_active_seconds([tid], 2.5)
        self.assertEqual(s.get_node(tid).active_seconds, 7.5)

    def test_accrue_active_seconds_credits_every_id_the_same_delta(self):
        s = self.make_store()
        tid_a = self._step(s, "a")
        tid_b = self._step(s, "b")
        s.accrue_active_seconds([tid_a, tid_b], 4.0)
        self.assertEqual(s.get_node(tid_a).active_seconds, 4.0)
        self.assertEqual(s.get_node(tid_b).active_seconds, 4.0)

    def test_accrue_active_seconds_empty_ids_is_a_noop(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.accrue_active_seconds([], 5.0)
        self.assertIsNone(s.get_node(tid).active_seconds)

    def test_accrue_active_seconds_unknown_id_does_not_raise(self):
        s = self.make_store()
        s.accrue_active_seconds(["unknown-id"], 5.0)

    def test_new_step_has_zeroed_usage(self):
        s = self.make_store()
        tid = self._step(s, "t")
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 0)
        self.assertEqual(t.usage_output_tokens, 0)
        self.assertEqual(t.usage_cache_read_tokens, 0)
        self.assertEqual(t.usage_cache_creation_tokens, 0)
        self.assertEqual(t.usage_cost_usd, Cost())
        self.assertIsNone(t.usage_cost_basis)
        self.assertIsNone(t.usage_rates_used)
        self.assertIsNone(t.usage_thinking_tokens)

    def _live_usage(self, s, tid, input_tokens, output_tokens, cache_read_tokens,
                    cache_creation_tokens, cost_usd, cost_basis, thinking_tokens,
                    rates_used=None, turn_count=0, tool_usage=None):
        s.record_live_usage(
            "contract-spawn", UsageResume(log_file="/l/seed.log"), tid, input_tokens, output_tokens,
            cache_read_tokens, cache_creation_tokens, cost_usd, cost_basis, thinking_tokens,
            turn_count, tool_usage or {}, rates_used=rates_used,
        )

    def test_record_step_cost_sets_the_basis_when_none_and_accumulates(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_step_cost(tid, 0.25, "reported")
        s.record_step_cost(tid, 0.5, "reported")
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_usd, Cost.from_usd(0.75))
        self.assertEqual(t.usage_cost_basis, "reported")
        self.assertEqual(t.usage_input_tokens, 0)
        self.assertEqual(t.turn_count, 0)

    def test_record_step_cost_keeps_an_existing_basis_and_still_adds(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 10, 20, 30, 40, 1.0, "list", None)
        s.record_step_cost(tid, 0.5, "reported")
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_basis, "list")
        self.assertEqual(t.usage_cost_usd, Cost.from_usd(1.5))
        self.assertEqual(t.usage_input_tokens, 10)

    def test_record_live_usage_roundtrips_all_seven_fields(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 10, 20, 30, 40, 1.5, "list", 5)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 10)
        self.assertEqual(t.usage_output_tokens, 20)
        self.assertEqual(t.usage_cache_read_tokens, 30)
        self.assertEqual(t.usage_cache_creation_tokens, 40)
        self.assertEqual(t.usage_cost_usd, Cost.from_usd(1.5))
        self.assertEqual(t.usage_cost_basis, "list")
        self.assertEqual(t.usage_thinking_tokens, 5)

    def test_record_live_usage_second_call_adds_to_the_numeric_fields(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 10, 20, 30, 40, 1.5, None, None)
        self._live_usage(s, tid, 1, 2, 3, 4, 0.5, None, None)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 11)
        self.assertEqual(t.usage_output_tokens, 22)
        self.assertEqual(t.usage_cache_read_tokens, 33)
        self.assertEqual(t.usage_cache_creation_tokens, 44)
        self.assertEqual(t.usage_cost_usd, Cost.from_usd(2.0))

    def test_record_live_usage_none_cost_basis_and_thinking_tokens_leave_prior_values_untouched(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, "list", 5)
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, None, None)
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_basis, "list")
        self.assertEqual(t.usage_thinking_tokens, 5)

    def test_record_live_usage_first_none_then_real_values_moves_off_null(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, None, None)
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, "list", 5)
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_basis, "list")
        self.assertEqual(t.usage_thinking_tokens, 5)

    def test_record_live_usage_unpriced_basis_and_no_rates_roundtrips(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 10, 0, 0, 0, 0.0, "unpriced", None, rates_used=None)
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_basis, "unpriced")
        self.assertIsNone(t.usage_rates_used)

    def test_record_live_usage_derived_basis_persists_and_roundtrips_rates_used(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        rates = ModelRates(input=2.0, output=10.0, cache_read=0.2, cache_write=2.5)
        self._live_usage(s, tid, 10, 20, 30, 40, 1.5, "derived", None, rates_used=rates)
        t = s.get_node(tid)
        self.assertEqual(t.usage_cost_basis, "derived")
        self.assertEqual(
            step_cost(t, {}).rates_used,
            {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5},
        )

    def test_record_live_usage_none_rates_used_leaves_prior_value_untouched(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        rates = ModelRates(input=2.0, output=10.0, cache_read=0.2, cache_write=2.5)
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, "derived", None, rates_used=rates)
        self._live_usage(s, tid, 1, 1, 1, 1, 1.0, None, None, rates_used=None)
        t = s.get_node(tid)
        self.assertEqual(
            step_cost(t, {}).rates_used,
            {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5},
        )

    def test_record_live_usage_attribution_roundtrips_turn_count_and_tool_usage(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=3, tool_usage={"Read": ToolUsage(calls=2, bytes=100)})
        t = s.get_node(tid)
        self.assertEqual(t.turn_count, 3)
        self.assertEqual(s.tool_usage_for(tid), {"Read": ToolUsage(calls=2, bytes=100)})

    def test_record_live_usage_attribution_second_call_adds_to_turn_count_and_existing_tool_rows(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=3, tool_usage={"Read": ToolUsage(calls=2, bytes=100)})
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=1, tool_usage={"Read": ToolUsage(calls=1, bytes=50)})
        t = s.get_node(tid)
        self.assertEqual(t.turn_count, 4)
        self.assertEqual(s.tool_usage_for(tid), {"Read": ToolUsage(calls=3, bytes=150)})

    def test_record_live_usage_attribution_new_tool_adds_a_row_without_disturbing_existing_ones(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=1, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=1, tool_usage={"Grep": ToolUsage(calls=1, bytes=5)})
        usage = s.tool_usage_for(tid)
        self.assertEqual(usage["Read"], ToolUsage(calls=1, bytes=10))
        self.assertEqual(usage["Grep"], ToolUsage(calls=1, bytes=5))

    def test_record_backfilled_usage_with_step_id_writes_usage_attribution_and_ledger(self):
        s = self.make_store()
        tid = self._step(s, "t")
        usage = UsageEvent(input_tokens=5, output_tokens=6, cost_usd=Cost.from_usd(1.0), cost_basis="list")
        attribution = AttributionEvent(turn_count=2, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})
        stored = s.record_backfilled_usage("/l/x.log", tid, usage, attribution)
        self.assertTrue(stored)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 5)
        self.assertEqual(t.turn_count, 2)
        self.assertEqual(s.tool_usage_for(tid), {"Read": ToolUsage(calls=1, bytes=10)})
        self.assertIn("/l/x.log", s.usage_backfilled_logs())

    def test_record_backfilled_usage_with_none_step_id_writes_only_the_ledger_row(self):
        s = self.make_store()
        usage = UsageEvent()
        attribution = AttributionEvent()
        stored = s.record_backfilled_usage("/l/unmatched.log", None, usage, attribution)
        self.assertFalse(stored)
        self.assertIn("/l/unmatched.log", s.usage_backfilled_logs())

    def test_record_backfilled_usage_with_orphaned_step_id_reports_unstored_and_writes_only_the_ledger_row(self):
        s = self.make_store()
        usage = UsageEvent(input_tokens=5, output_tokens=6, cost_usd=Cost.from_usd(1.0), cost_basis="list")
        attribution = AttributionEvent(turn_count=2, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})
        stored = s.record_backfilled_usage("/l/orphaned.log", "does-not-exist", usage, attribution)
        self.assertFalse(stored)
        self.assertIn("/l/orphaned.log", s.usage_backfilled_logs())
        self.assertEqual(s.tool_usage_for("does-not-exist"), {})

    def test_record_backfilled_usage_replayed_log_file_is_a_noop(self):
        s = self.make_store()
        tid = self._step(s, "t")
        usage = UsageEvent(input_tokens=5, output_tokens=6, cost_usd=Cost.from_usd(1.0), cost_basis="list")
        attribution = AttributionEvent(turn_count=2, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})
        s.record_backfilled_usage("/l/x.log", tid, usage, attribution)
        stored = s.record_backfilled_usage("/l/x.log", tid, usage, attribution)
        self.assertFalse(stored)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 5)
        self.assertEqual(t.turn_count, 2)

    def test_usage_accrual_state_absent_for_unknown_spawnid(self):
        s = self.make_store()
        self.assertIsNone(s.usage_accrual_state("nope"))

    def test_record_live_usage_checkpoints_and_applies_deltas_atomically(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_live_usage(
            spawnid="sp1",
            resume=UsageResume(
                log_file="/l/x.log", offset=100, message_ids=["m1"],
                pending_tool_use={}, posted_turn_count=1,
                posted_tool_usage={"Read": {"calls": 1, "bytes": 10}},
                posted_input_tokens=5, posted_output_tokens=6, posted_cache_read_tokens=0,
                posted_cache_creation_tokens=0, posted_cost=Cost.from_usd(1.0),
            ),
            tid=tid, input_tokens=5, output_tokens=6, cache_read_tokens=0,
            cache_creation_tokens=0, cost_usd=1.0, cost_basis="list", thinking_tokens=None,
            turn_count=1, tool_usage={"Read": ToolUsage(calls=1, bytes=10)},
        )
        state = s.usage_accrual_state("sp1")
        self.assertEqual(state.offset, 100)
        self.assertEqual(state.message_ids, ["m1"])
        self.assertEqual(state.posted_input_tokens, 5)
        self.assertEqual(state.posted_cost, Cost.from_usd(1.0))
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 5)
        self.assertEqual(t.turn_count, 1)

    def test_record_live_usage_overwrites_prior_checkpoint_for_same_spawnid(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_live_usage(
            spawnid="sp1",
            resume=UsageResume(
                log_file="/l/x.log", offset=100, message_ids=["m1"],
                pending_tool_use={}, posted_turn_count=1, posted_tool_usage={},
                posted_input_tokens=5, posted_output_tokens=0, posted_cache_read_tokens=0,
                posted_cache_creation_tokens=0, posted_cost=Cost.from_usd(0.0),
            ),
            tid=tid, input_tokens=5, output_tokens=0, cache_read_tokens=0,
            cache_creation_tokens=0, cost_usd=0.0, cost_basis=None, thinking_tokens=None,
            turn_count=0, tool_usage={},
        )
        s.record_live_usage(
            spawnid="sp1",
            resume=UsageResume(
                log_file="/l/x.log", offset=200, message_ids=["m1", "m2"],
                pending_tool_use={}, posted_turn_count=1, posted_tool_usage={},
                posted_input_tokens=10, posted_output_tokens=0, posted_cache_read_tokens=0,
                posted_cache_creation_tokens=0, posted_cost=Cost.from_usd(0.0),
            ),
            tid=tid, input_tokens=5, output_tokens=0, cache_read_tokens=0,
            cache_creation_tokens=0, cost_usd=0.0, cost_basis=None, thinking_tokens=None,
            turn_count=0, tool_usage={},
        )
        state = s.usage_accrual_state("sp1")
        self.assertEqual(state.offset, 200)
        self.assertEqual(state.message_ids, ["m1", "m2"])
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 10)

    def test_clear_usage_accrual_state_removes_the_row(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_live_usage(
            spawnid="sp1",
            resume=UsageResume(
                log_file="/l/x.log", offset=100, message_ids=[],
                pending_tool_use={}, posted_turn_count=0, posted_tool_usage={},
                posted_input_tokens=0, posted_output_tokens=0, posted_cache_read_tokens=0,
                posted_cache_creation_tokens=0, posted_cost=Cost.from_usd(0.0),
            ),
            tid=tid, input_tokens=0, output_tokens=0, cache_read_tokens=0,
            cache_creation_tokens=0, cost_usd=0.0, cost_basis=None, thinking_tokens=None,
            turn_count=0, tool_usage={},
        )
        s.clear_usage_accrual_state("sp1")
        self.assertIsNone(s.usage_accrual_state("sp1"))

    def test_usage_backfilled_logs_reflects_every_log_passed_matched_or_not(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_backfilled_usage("/l/matched.log", tid, UsageEvent(), AttributionEvent())
        s.record_backfilled_usage("/l/unmatched.log", None, UsageEvent(), AttributionEvent())
        self.assertEqual(
            s.usage_backfilled_logs(), {"/l/matched.log", "/l/unmatched.log"}
        )

    def test_record_backfilled_usage_writes_had_result_line_matching_the_usage_event(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_backfilled_usage(
            "/l/with-result.log", tid, UsageEvent(has_result_line=True), AttributionEvent()
        )
        s.record_backfilled_usage(
            "/l/without-result.log", tid, UsageEvent(has_result_line=False), AttributionEvent()
        )
        self.assertEqual(s.unclassified_backfill_logs(), [])

    def test_unclassified_backfill_logs_returns_only_rows_with_no_classification(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s.record_backfilled_usage(
            "/l/classified.log", tid, UsageEvent(has_result_line=True), AttributionEvent()
        )
        s._seed_unclassified_backfill_row("/l/unclassified.log", tid)
        self.assertEqual(s.unclassified_backfill_logs(), [("/l/unclassified.log", tid)])

    def test_reclassify_with_a_result_line_only_flips_classification_leaving_usage_untouched(self):
        s = self.make_store()
        tid = self._step(s, "t")
        seed_usage(s, tid, 1, 1, 1, 1, 1.0, "list", None)
        s._seed_unclassified_backfill_row("/l/x.log", tid)
        before = s.get_node(tid).usage_cost_usd

        recovered = s.reclassify_backfilled_log(
            "/l/x.log", tid, UsageEvent(has_result_line=True), AttributionEvent()
        )

        self.assertFalse(recovered)
        after = s.get_node(tid).usage_cost_usd
        self.assertEqual(before, after)
        self.assertEqual(s.unclassified_backfill_logs(), [])

    def test_reclassify_with_no_result_line_adds_usage_and_flips_classification(self):
        s = self.make_store()
        tid = self._step(s, "t")
        s._seed_unclassified_backfill_row("/l/x.log", tid)
        usage = UsageEvent(input_tokens=5, output_tokens=6, cost_usd=Cost.from_usd(1.0), cost_basis="derived")
        attribution = AttributionEvent(turn_count=2, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})

        recovered = s.reclassify_backfilled_log("/l/x.log", tid, usage, attribution)

        self.assertTrue(recovered)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 5)
        self.assertEqual(s.unclassified_backfill_logs(), [])

    def test_logs_for_step_returns_exactly_the_ledgered_logs_for_that_step_and_nothing_else(self):
        s = self.make_store()
        tid = self._step(s, "t")
        other = self._step(s, "other")
        s.record_backfilled_usage("/l/a.log", tid, UsageEvent(), AttributionEvent())
        s.record_backfilled_usage("/l/b.log", tid, UsageEvent(), AttributionEvent())
        s.record_backfilled_usage("/l/c.log", other, UsageEvent(), AttributionEvent())
        self.assertEqual(set(s.logs_for_step(tid)), {"/l/a.log", "/l/b.log"})
        self.assertEqual(set(s.logs_for_step(other)), {"/l/c.log"})

    def test_logs_for_step_returns_empty_for_a_step_with_no_ledger_rows(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self.assertEqual(s.logs_for_step(tid), [])

    def test_overwrite_usage_and_attribution_replaces_rather_than_adds(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 100, 100, 100, 100, 10.0, "list", 5)
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=9, tool_usage={"Read": ToolUsage(calls=9, bytes=90)})
        usage_totals = UsageEvent(
            input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_creation_tokens=4,
            cost_usd=Cost.from_usd(0.5), cost_basis="derived", thinking_tokens=6,
        )
        s.overwrite_usage_and_attribution(tid, usage_totals, 1, {"Bash": ToolUsage(calls=1, bytes=10)})
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 1)
        self.assertEqual(t.usage_output_tokens, 2)
        self.assertEqual(t.usage_cache_read_tokens, 3)
        self.assertEqual(t.usage_cache_creation_tokens, 4)
        self.assertEqual(t.usage_cost_usd, Cost.from_usd(0.5))
        self.assertEqual(t.usage_cost_basis, "derived")
        self.assertEqual(t.usage_thinking_tokens, 6)
        self.assertEqual(t.turn_count, 1)
        self.assertEqual(s.tool_usage_for(tid), {"Bash": ToolUsage(calls=1, bytes=10)})

    def test_overwrite_usage_and_attribution_drops_a_tool_absent_from_the_new_totals(self):
        s = self.make_store()
        tid = self._step(s, "t")
        self._live_usage(s, tid, 0, 0, 0, 0, 0.0, None, None, turn_count=1, tool_usage={"Read": ToolUsage(calls=1, bytes=10)})
        s.overwrite_usage_and_attribution(tid, UsageEvent(), 1, {"Bash": ToolUsage(calls=1, bytes=5)})
        usage = s.tool_usage_for(tid)
        self.assertNotIn("Read", usage)
        self.assertEqual(usage, {"Bash": ToolUsage(calls=1, bytes=5)})

    def test_reclassify_leaves_attribution_already_recorded_at_original_ingest_untouched(self):
        s = self.make_store()
        tid = self._step(s, "t")
        seed_attribution(s, tid, 246, {"Read": ToolUsage(calls=3, bytes=100)})
        s._seed_unclassified_backfill_row("/l/x.log", tid)
        usage = UsageEvent(input_tokens=5, output_tokens=6, cost_usd=Cost.from_usd(1.0), cost_basis="derived")
        attribution = AttributionEvent(
            turn_count=246, tool_usage={"Read": ToolUsage(calls=3, bytes=100)}
        )

        recovered = s.reclassify_backfilled_log("/l/x.log", tid, usage, attribution)

        self.assertTrue(recovered)
        t = s.get_node(tid)
        self.assertEqual(t.usage_input_tokens, 5)
        self.assertEqual(t.turn_count, 246)
        self.assertEqual(s.tool_usage_for(tid), {"Read": ToolUsage(calls=3, bytes=100)})

    def test_closed_stories_roundtrip(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "spec", "specs/foo.md")
        s.complete_node(sid, "done")
        items = s.closed_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, sid)
        self.assertEqual(items[0].outcome, "done")
        self.assertEqual(len(items[0].artifacts), 1)

    def test_closed_items_signature_counts_closed_items_and_reports_the_newest_close(self):
        s = self.make_store()
        self.assertEqual(s.closed_items_signature(), (0, None))
        first = s.create_item("item: first", "a description", shortcode="GRID")
        second = s.create_item("item: second", "a description", shortcode="GRID")
        s.create_item("item: open", "a description", shortcode="GRID")
        s.complete_node(first, "done")
        s.complete_node(second, "done")
        count, newest = s.closed_items_signature()
        self.assertEqual(count, 2)
        self.assertEqual(newest, max(i.closed_at for i in s.closed_items()))
        s.reopen(second)
        self.assertEqual(s.closed_items_signature()[0], 1)

    def test_all_tasks_excludes_closed(self):
        s = self.make_store()
        open_tid = self._step(s, "open step")
        closed_tid = self._step(s, "closed step")
        s.complete_node(closed_tid, "done")
        ids = [t.id for t in s.all_nodes()]
        self.assertIn(open_tid, ids)
        self.assertNotIn(closed_tid, ids)

    def test_including_done_reads_include_closed_nodes(self):
        s = self.make_store()
        open_tid = self._step(s, "open step")
        closed_tid = self._step(s, "closed step")
        s.complete_node(closed_tid, "done")
        ids = [t.id for t in s.all_nodes()]
        self.assertIn(open_tid, ids)
        self.assertNotIn(closed_tid, ids)
        all_ids = [t.id for t in (s.all_steps_including_done() + s.all_items_including_done())]
        self.assertIn(open_tid, all_ids)
        self.assertIn(closed_tid, all_ids)

    def test_integrity_nodes_match_all_nodes_for_fsck(self):
        from lightcycle.domain.health import fsck
        s = self.make_store()
        never_closed = s.create_item("never closed", "d", shortcode="LC")
        done_step = s.create_step(stage="a", role="agent", item=never_closed)
        s.complete_node(done_step, "done")
        closed_parent = s.create_item("closed parent", "d", shortcode="LC")
        s.create_step(stage="a", role="agent", item=closed_parent)
        s.complete_node(closed_parent, "shipped", disposition="completed", note="n")
        dangling = s.create_item("dangling", "d", shortcode="LC")
        s.add_artifact(dangling, "resolves", "LC-99999")
        s.add_artifact(dangling, "filed-from", never_closed)
        s.add_artifact(dangling, "note", "LC-99999")
        s.complete_node(dangling, "shipped", disposition="completed", note="n")
        watcher = s.create_step(stage="w", role="agent", item=never_closed)
        s.set_watched_step(watcher, "LC-99999-1")
        blocked = s.create_item("blocked", "d", shortcode="LC")
        s.create_step(stage="a", role="agent", item=blocked, deps=[watcher])

        def key(p):
            return (p.node_id or "", p.message)

        expected = sorted(fsck((s.all_steps_including_done() + s.all_items_including_done())), key=key)
        actual = sorted(fsck(s.integrity_nodes()), key=key)

        self.assertTrue(expected)
        self.assertEqual(actual, expected)
        self.assertEqual(
            sorted(n.id for n in s.integrity_nodes()),
            sorted(n.id for n in (s.all_steps_including_done() + s.all_items_including_done())))

    def test_reopening_an_item_clears_its_close_fields_and_keeps_history(self):
        s = self.make_store()
        item = s.create_item("an item", "a description", shortcode="LC")
        s.complete_node(item, "shipped", disposition="completed", note="shipped it")
        s.reopen(item)
        node = s.get_node(item)
        self.assertNotEqual(node.state, "done")
        self.assertIsNone(node.disposition)
        self.assertIsNone(node.note)
        self.assertIsNone(node.outcome)
        self.assertIsNone(node.closed_at)
        self.assertIn("done", [state for state, _ in s.history(item)])
        s.complete_node(item, "wontfix", disposition="abandoned", note="dropped")
        node = s.get_node(item)
        self.assertEqual(node.disposition, "abandoned")
        self.assertEqual(node.note, "dropped")

    def test_history_records_claim_and_close_in_order(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_node(tid, "done")
        states = [state for state, _ in s.history(tid)]
        self.assertEqual(states, ["running", "done"])

    def test_history_stamps_ts_from_injected_clock(self):
        ticks = iter("2026-01-01T%02d:00:00" % h for h in range(10, 20))
        s = self.make_store(now=lambda: next(ticks))
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_node(tid, "done")
        stamps = [ts for _, ts in s.history(tid)]
        self.assertEqual(len(stamps), 2)
        self.assertTrue(all(ts.startswith("2026-01-01T1") for ts in stamps))
        self.assertLess(stamps[0], stamps[1])

    def test_reopening_a_closed_step_clears_outcome_and_closed_at_and_keeps_history(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.claim_ready("agent")
        s.complete_node(tid, "done")
        for target in ("waiting", "ready"):
            s.update_state(tid, target)
            node = s.get_node(tid)
            self.assertIsNone(node.outcome)
            self.assertIsNone(node.closed_at)
            self.assertNotEqual(node.state, "done")
            self.assertIn("done", [state for state, _ in s.history(tid)])
        s.complete_node(tid, "done")
        node = s.get_node(tid)
        self.assertEqual(node.outcome, "done")
        self.assertIsNotNone(node.closed_at)

    def test_update_state_leaves_a_never_closed_step_without_outcome(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.update_state(tid, "waiting")
        node = s.get_node(tid)
        self.assertIsNone(node.outcome)
        self.assertIsNone(node.closed_at)

    def test_history_empty_for_unclaimed_task(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        self.assertEqual(s.history(tid), [])

    def test_open_run_after_a_merged_close_opens_the_next_round(self):
        s = self.make_store()
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        first = s.open_run(item, pid, "amend")
        s.set_pr(first, "https://gh/pr/1")
        s.close_run(first, "merged")

        second = s.open_run(item, pid, "amend")

        self.assertEqual(second, "%s.amend.r2" % pid)
        self.assertNotEqual(second, first)
        self.assertTrue(s.get_run(second).is_open)
        self.assertEqual(s.current_run(item, "amend").id, second)
        self.assertEqual(s.get_run(first).state, "merged")
        self.assertEqual(s.get_run(first).pr, "https://gh/pr/1")

    def test_open_run_after_an_abandoned_close_opens_the_next_round(self):
        s = self.make_store()
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        first = s.open_run(item, pid, "amend")
        s.close_run(first, "abandoned")

        second = s.open_run(item, pid, "amend")

        self.assertEqual(second, "%s.amend.r2" % pid)
        self.assertEqual(s.get_run(first).state, "abandoned")

    def test_a_third_round_gets_the_r3_suffix(self):
        s = self.make_store()
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        s.close_run(s.open_run(item, pid, "amend"), "merged")
        s.close_run(s.open_run(item, pid, "amend"), "merged")

        self.assertEqual(s.open_run(item, pid, "amend"), "%s.amend.r3" % pid)

    def test_open_run_while_a_run_is_open_returns_the_same_id(self):
        s = self.make_store()
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        first = s.open_run(item, pid, "amend")

        self.assertEqual(s.open_run(item, pid, "amend"), first)
        self.assertEqual(len(s.runs_of(item, pid)), 1)

    def test_a_new_round_leaves_another_phase_of_the_pass_alone(self):
        s = self.make_store()
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        s.close_run(s.open_run(item, pid, "amend"), "merged")
        code = s.open_run(item, pid, "code")
        s.open_run(item, pid, "amend")

        self.assertEqual(code, "%s.code" % pid)
        self.assertEqual(s.current_run(item, "code").id, code)

    def test_runs_sharing_an_opened_at_resolve_by_insertion_order(self):
        s = self.make_store(now=lambda: "SENTINEL-1999-01-01T00:00:00")
        item = s.create_item("t", "a description", shortcode="GRID")
        pid = s.open_pass(item)
        first = s.open_run(item, pid, "amend")
        s.close_run(first, "merged")
        second = s.open_run(item, pid, "amend")

        self.assertEqual([r.id for r in s.runs_of(item, pid)], [first, second])
        self.assertEqual(s.current_run(item, "amend").id, second)

    def test_every_live_write_path_stamps_from_the_injected_clock_not_the_wall_clock(self):
        sentinel = "SENTINEL-1999-01-01T00:00:00"
        s = self.make_store(now=lambda: sentinel)

        item = s.create_item("t", "a description", shortcode="GRID")
        self.assertEqual(s.get_node(item).created_at, sentinel)

        tid = s.create_step(stage="build", role="agent", item=item)
        self.assertEqual(s.get_node(tid).created_at, sentinel)

        pid = s.open_pass(item)
        self.assertEqual(s.get_pass(pid).opened_at, sentinel)

        rid = s.open_run(item, pid, "build")
        self.assertEqual(s.get_run(rid).opened_at, sentinel)

        claimed = s.claim_ready("agent")
        self.assertEqual(claimed.id, tid)
        self.assertEqual(s.history(tid)[-1], ("running", sentinel))

        s.note_condition(tid, "a condition")
        self.assertIn(sentinel, s.get_node(tid).notes)

        won, _ = s.complete_step_atomic(tid, "done", "", None)
        self.assertTrue(won)
        self.assertEqual(s.get_node(tid).closed_at, sentinel)
        self.assertEqual(s.history(tid)[-1], ("done", sentinel))

        s.close_pass(pid)
        self.assertEqual(s.get_pass(pid).closed_at, sentinel)

        s.close_run(rid)
        self.assertEqual(s.get_run(rid).closed_at, sentinel)

    def test_steps_at_step_created_at_set_and_orders_by_creation(self):
        s = self.make_store()
        item = s.create_item("owner", "an owning item", shortcode="GRID")
        first = s.create_step(stage="build", role="agent", item=item)
        second = s.create_step(stage="build", role="agent", item=item)
        steps = {t.id: t for t in s.steps_at_step("build")}
        self.assertTrue(steps[first].created_at)
        self.assertTrue(steps[second].created_at)
        ordered = sorted(steps.values(), key=lambda t: t.created_at)
        self.assertEqual([t.id for t in ordered], [first, second])

    def test_all_steps_excludes_closed_steps(self):
        s = self.make_store()
        open_tid = self._step(s, "open step")
        closed_tid = self._step(s, "closed step")
        s.complete_node(closed_tid, "done")
        ids = [t.id for t in s.all_steps()]
        self.assertIn(open_tid, ids)
        self.assertNotIn(closed_tid, ids)

    def test_all_steps_excludes_items(self):
        s = self.make_store()
        item = s.create_item("todo item", "a description", shortcode="GRID")
        step = self._step(s, "a step")
        ids = [t.id for t in s.all_steps()]
        self.assertEqual(ids, [step])
        self.assertNotIn(item, ids)

    def test_step_state_blocked_when_it_has_unresolved_deps(self):
        s = self.make_store()
        blocker = self._step(s, "blocker")
        blocked = self._step(s, "blocked", deps=[blocker])
        self.assertEqual(s.get_node(blocked).state, "blocked")

    def test_step_state_running_when_assigned_despite_deps(self):
        s = self.make_store()
        blocker = self._step(s, "blocker")
        blocked = self._step(s, "blocked", deps=[blocker])
        s.assign(blocked, "w1")
        self.assertEqual(s.get_node(blocked).state, "running")

    def test_step_state_done_when_closed(self):
        s = self.make_store()
        blocker = self._step(s, "blocker")
        blocked = self._step(s, "blocked", deps=[blocker])
        s.assign(blocked, "w1")
        s.complete_node(blocked, "done")
        self.assertEqual(s.get_node(blocked).state, "done")

    def test_step_state_queued_when_unblocked(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent", deps=[blocker])
        s.complete_node(blocker, "done")
        self.assertEqual(s.get_node(blocked).state, "queued")

    def test_step_state_queued_when_blocker_deleted(self):
        s = self.make_store()
        blocker = self._step(s, "blocker", role="agent")
        blocked = self._step(s, "blocked", role="agent", deps=[blocker])
        s.delete(blocker)
        self.assertEqual(s.get_node(blocked).state, "queued")

    def test_item_state_rolls_up_mixed_children(self):
        s = self.make_store()
        item = s.create_item("item", "a description", shortcode="GRID")
        done_step = self._step(s, "done step", role="agent", item=item)
        self._step(s, "open step", role="agent", item=item)
        s.complete_node(done_step, "done")
        self.assertEqual(s.get_node(item).state, "queued")

    def test_item_state_backlogged_when_all_children_done_but_item_never_closed(self):
        s = self.make_store()
        item = s.create_item("item", "a description", shortcode="GRID")
        a = self._step(s, "a", item=item)
        b = self._step(s, "b", item=item)
        s.complete_node(a, "done")
        s.complete_node(b, "done")
        self.assertEqual(s.get_node(item).state, "backlogged")

    def test_item_state_queued_when_all_children_queued(self):
        s = self.make_store()
        item = s.create_item("item", "a description", shortcode="GRID")
        self._step(s, "a", role="agent", item=item)
        self._step(s, "b", role="agent", item=item)
        self.assertEqual(s.get_node(item).state, "queued")

    def test_empty_item_state_backlogged(self):
        s = self.make_store()
        item = s.create_item("item", "a description", shortcode="GRID")
        self.assertEqual(s.get_node(item).state, "backlogged")

    def test_step_state_queued_when_in_progress_column_but_unassigned(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.update_state(tid, "in_progress")
        self.assertEqual(s.get_node(tid).state, "queued")

    def test_closed_empty_container_state_done(self):
        s = self.make_store()
        item = s.create_item("item", "a description", shortcode="GRID")
        s.complete_node(item, "done")
        self.assertEqual(s.get_node(item).state, "done")

    def test_add_project_creates_a_new_entry(self):
        s = self.make_store()
        s.add_project("acme/horde", shortcode="HORDE", local_path="/p/horde")
        p = s.get_project("acme/horde")
        self.assertEqual(p.identity, "acme/horde")
        self.assertEqual(p.shortcode, "HORDE")
        self.assertEqual(p.local_path, "/p/horde")
        self.assertIsNone(p.remote)

    def test_add_project_updating_one_field_leaves_others_alone(self):
        s = self.make_store()
        s.add_project("acme/horde", shortcode="HORDE", local_path="/p/horde")
        s.add_project("acme/horde", local_path="/p/horde-moved")
        p = s.get_project("acme/horde")
        self.assertEqual(p.shortcode, "HORDE")
        self.assertEqual(p.local_path, "/p/horde-moved")

    def test_get_project_returns_none_for_unknown_identity(self):
        s = self.make_store()
        self.assertIsNone(s.get_project("acme/ghost"))

    def test_list_projects_round_trips_every_entry(self):
        s = self.make_store()
        s.add_project("acme/horde", shortcode="HORDE", local_path="/p/horde")
        s.add_project("acme/saga", shortcode="SAGA", local_path="/p/saga")
        identities = {p.identity for p in s.list_projects()}
        self.assertEqual(identities, {"acme/horde", "acme/saga"})

    def test_project_facets_default_to_none(self):
        s = self.make_store()
        s.add_project("acme/horde")
        self.assertEqual(s.get_project("acme/horde").facets, ())

    def test_project_facets_round_trip_in_order(self):
        s = self.make_store()
        s.add_project("acme/horde", facets=("kotlin", "spring-boot"))
        self.assertEqual(s.get_project("acme/horde").facets, ("kotlin", "spring-boot"))
        self.assertEqual(s.list_projects()[0].facets, ("kotlin", "spring-boot"))

    def test_project_facets_omitted_keeps_them(self):
        s = self.make_store()
        s.add_project("acme/horde", facets=("kotlin",))
        s.add_project("acme/horde", shortcode="HORDE")
        self.assertEqual(s.get_project("acme/horde").facets, ("kotlin",))

    def test_project_facets_replace_and_empty_tuple_clears(self):
        s = self.make_store()
        s.add_project("acme/horde", facets=("kotlin",))
        s.add_project("acme/horde", facets=("spring",))
        self.assertEqual(s.get_project("acme/horde").facets, ("spring",))
        s.add_project("acme/horde", facets=())
        self.assertEqual(s.get_project("acme/horde").facets, ())

    def test_remove_project_deletes_the_entry(self):
        s = self.make_store()
        s.add_project("acme/horde", shortcode="HORDE")
        s.remove_project("acme/horde")
        self.assertIsNone(s.get_project("acme/horde"))

    def test_remove_project_raises_key_error_on_unknown_identity(self):
        s = self.make_store()
        with self.assertRaises(KeyError):
            s.remove_project("acme/ghost")

    def test_replace_artifact_only_replaces_the_matching_label(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "branch", "feat/spec", label="spec")
        s.add_artifact(sid, "branch", "feat/code", label="code")

        s.replace_artifact(sid, "branch", "feat/spec-2", label="spec")

        got = {(a.label, a.value) for a in s.item_artifacts(sid) if a.type == "branch"}
        self.assertEqual(got, {("spec", "feat/spec-2"), ("code", "feat/code")})

    def test_artifact_with_an_empty_label_keeps_it_when_added_and_replaced(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")

        s.add_artifact(sid, "pr", "https://gh/empty", label="")

        got = [(a.label, a.value) for a in s.item_artifacts(sid) if a.type == "pr"]
        self.assertEqual(got, [("", "https://gh/empty")])

        s.replace_artifact(sid, "pr", "https://gh/empty-2", label="")

        got = [(a.label, a.value) for a in s.item_artifacts(sid) if a.type == "pr"]
        self.assertEqual(got, [("", "https://gh/empty-2")])

    def test_replace_artifact_without_a_label_leaves_labelled_ones_alone(self):
        s = self.make_store()
        sid = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(sid, "pr", "https://gh/spec", label="spec")
        s.add_artifact(sid, "pr", "https://gh/plain")

        s.replace_artifact(sid, "pr", "https://gh/plain-2")

        got = {(a.label, a.value) for a in s.item_artifacts(sid) if a.type == "pr"}
        self.assertEqual(got, {("spec", "https://gh/spec"), (None, "https://gh/plain-2")})

    def test_node_view_of_an_item_shows_its_own_artifacts(self):
        s = self.make_store()
        item = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/foo.md")

        view = s.node_view(item)

        got = {(a.type, a.value) for a in view.item_artifacts}
        self.assertEqual(got, {("spec", "specs/foo.md")})

    def test_node_view_of_a_step_still_shows_its_parent_item_artifacts(self):
        s = self.make_store()
        item = s.create_item("item: foo", "a description", shortcode="GRID")
        s.add_artifact(item, "spec", "specs/foo.md")
        step = self._step(s, "build: foo", item=item)

        view = s.node_view(step)

        got = {(a.type, a.value) for a in view.item_artifacts}
        self.assertEqual(got, {("spec", "specs/foo.md")})

    def test_day_summary_missing_returns_none(self):
        s = self.make_store()
        self.assertIsNone(s.day_summary(datetime.date(2026, 1, 1)))

    def test_day_summary_roundtrip(self):
        s = self.make_store()
        day = datetime.date(2026, 1, 1)
        s.mark_day_summary_dirty(day)
        seed_day_summary_claim(s, day, step_id="step-1", spawn_count=3)
        s.finish_day_summary(day, summary="what shipped", summarized_count=3, clear_dirty=True)

        row = s.day_summary(day)

        self.assertEqual(row.day, day)
        self.assertEqual(row.summary, "what shipped")
        self.assertEqual(row.summarized_count, 3)
        self.assertIsNone(row.dirty_since)
        self.assertIsNone(row.step_id)
        self.assertIsNone(row.spawn_count)
        self.assertIsNotNone(row.generated_at)

    def test_mark_day_summary_dirty_is_idempotent(self):
        s = self.make_store()
        day = datetime.date(2026, 1, 1)
        s.mark_day_summary_dirty(day)
        first = s.day_summary(day).dirty_since
        s.mark_day_summary_dirty(day)
        second = s.day_summary(day).dirty_since
        self.assertEqual(first, second)

    def test_finish_day_summary_with_clear_dirty_false_leaves_dirty_since_untouched(self):
        s = self.make_store()
        day = datetime.date(2026, 1, 1)
        s.mark_day_summary_dirty(day)
        dirty_since = s.day_summary(day).dirty_since
        seed_day_summary_claim(s, day, step_id="step-1", spawn_count=1)

        s.finish_day_summary(day, summary="text", summarized_count=1, clear_dirty=False)

        row = s.day_summary(day)
        self.assertEqual(row.dirty_since, dirty_since)
        self.assertIsNone(row.step_id)
        self.assertEqual(row.summary, "text")

    def _filed_hold(self, s, run_id="R-1", key="inline:1", created_at=10.0):
        s.file_hold(run_id, key, "mallory", "do it", "a.py", 3, created_at)
        item = s.create_item("held", "d", shortcode="CMT")
        step = s.create_step(stage="review-held-comment", role="human", item=item)
        s.attach_hold(run_id, key, item, step)
        return step

    def test_file_hold_inserts_once_per_run_and_key(self):
        s = self.make_store()
        self.assertTrue(s.file_hold("R-1", "inline:1", "mallory", "b", None, None, 1.0))
        self.assertFalse(s.file_hold("R-1", "inline:1", "other", "changed", None, None, 2.0))
        self.assertTrue(s.file_hold("R-2", "inline:1", "mallory", "b", None, None, 1.0))
        held = held_comment(s, "R-1", "inline:1")
        self.assertEqual((held.author, held.body, held.state), ("mallory", "b", "held"))
        self.assertIsNone(held_comment(s, "R-1", "inline:2"))

    def test_hold_for_step_and_open_and_approved_lists(self):
        s = self.make_store()
        step = self._filed_hold(s)
        self.assertEqual(held_comment_for_step(s, step).key, "inline:1")
        self.assertIsNone(held_comment_for_step(s, "nope"))
        self.assertEqual([h.key for h in s.open_holds("R-1")], ["inline:1"])
        self.assertEqual(s.approved_holds("R-1"), [])
        seed_hold_state(s, step, "approved")
        self.assertEqual([h.key for h in s.approved_holds("R-1")], ["inline:1"])
        self.assertEqual(s.open_holds("R-1"), [])

    def test_approved_holds_come_back_oldest_first(self):
        s = self.make_store()
        late = self._filed_hold(s, key="mention:2", created_at=20.0)
        early = self._filed_hold(s, key="mention:1", created_at=10.0)
        seed_hold_state(s, late, "approved")
        seed_hold_state(s, early, "approved")
        self.assertEqual([h.key for h in s.approved_holds("R-1")], ["mention:1", "mention:2"])

    def test_hold_of_step_finds_the_hold_or_nothing(self):
        s = self.make_store()
        step = self._filed_hold(s)
        self.assertEqual(s.hold_of_step(step).key, "inline:1")
        self.assertIsNone(s.hold_of_step("nope"))

    def test_only_the_documented_transitions_are_legal(self):
        s = self.make_store()
        step = self._filed_hold(s)
        with self.assertRaises(StoreError):
            s.mark_hold_dispatched("R-1", "inline:1")
        with self.assertRaises(StoreError):
            s.decide_hold(step, "approved")
        seed_hold_state(s, step, "approved")
        with self.assertRaises(StoreError):
            s.decide_hold(step, "rejected")
        s.mark_hold_dispatched("R-1", "inline:1")
        self.assertEqual(held_comment(s, "R-1", "inline:1").state, "dispatched")
        with self.assertRaises(StoreError):
            s.decide_hold(step, "dealt")

    def test_a_held_comment_closes_into_each_terminal_state_once(self):
        for state in ("dealt", "superseded", "withdrawn", "rejected", "noted"):
            with self.subTest(state=state):
                s = self.make_store()
                step = self._filed_hold(s)
                s.decide_hold(step, state)
                self.assertEqual(held_comment(s, "R-1", "inline:1").state, state)
                self.assertIsNotNone(held_comment(s, "R-1", "inline:1").decided_at)
                self.assertEqual(s.open_holds("R-1"), [])
                with self.assertRaises(StoreError):
                    s.decide_hold(step, "dealt")

    def test_update_hold_body_changes_an_open_hold_and_refuses_a_closed_one(self):
        s = self.make_store()
        step = self._filed_hold(s)
        s.update_hold_body("R-1", "inline:1", "edited")
        self.assertEqual(held_comment(s, "R-1", "inline:1").body, "edited")
        with self.assertRaises(StoreError):
            s.update_hold_body("R-1", "inline:9", "x")
        s.decide_hold(step, "dealt")
        with self.assertRaises(StoreError):
            s.update_hold_body("R-1", "inline:1", "late")
        self.assertEqual(held_comment(s, "R-1", "inline:1").body, "edited")

    def test_a_rejected_hold_is_terminal_and_never_deleted(self):
        s = self.make_store()
        step = self._filed_hold(s)
        s.decide_hold(step, "rejected")
        with self.assertRaises(StoreError):
            s.decide_hold(step, "dealt")
        self.assertFalse(s.file_hold("R-1", "inline:1", "mallory", "do it", None, None, 10.0))
        self.assertEqual(held_comment(s, "R-1", "inline:1").state, "rejected")

    def test_deciding_an_unknown_step_is_refused(self):
        s = self.make_store()
        with self.assertRaises(StoreError):
            s.decide_hold("nope", "dealt")

    def test_hold_writes_roll_back_with_the_transaction(self):
        s = self.make_store()
        with self.assertRaises(RuntimeError):
            with s.transaction():
                s.file_hold("R-1", "inline:1", "mallory", "b", None, None, 1.0)
                raise RuntimeError("boom")
        self.assertIsNone(held_comment(s, "R-1", "inline:1"))

    def test_a_lost_complete_step_atomic_race_inside_a_transaction_keeps_the_earlier_writes(self):
        s = self.make_store()
        tid = self._step(s, "t", role="agent")
        s.complete_step_atomic(tid, "done", "", None)
        with s.transaction():
            s.file_hold("R-1", "inline:1", "mallory", "b", None, None, 1.0)
            won, new = s.complete_step_atomic(tid, "done", "", NodeSpec(stage="review"))
        self.assertFalse(won)
        self.assertIsNone(new)
        self.assertIsNotNone(held_comment(s, "R-1", "inline:1"))

    def test_a_keyboard_interrupt_inside_a_transaction_restores_depth_and_rolls_back(self):
        s = self.make_store()
        with self.assertRaises(KeyboardInterrupt):
            with s.transaction():
                s.file_hold("R-1", "inline:1", "mallory", "b", None, None, 1.0)
                raise KeyboardInterrupt
        self.assertEqual(s._tx_depth, 0)
        self.assertIsNone(held_comment(s, "R-1", "inline:1"))
        s.file_hold("R-2", "inline:2", "mallory", "b", None, None, 1.0)
        self.assertIsNotNone(held_comment(s, "R-2", "inline:2"))

    def test_a_keyboard_interrupt_in_a_nested_transaction_unwinds_only_after_the_outer_exits(self):
        s = self.make_store()
        with self.assertRaises(KeyboardInterrupt):
            with s.transaction():
                s.file_hold("R-1", "inline:1", "mallory", "b", None, None, 1.0)
                try:
                    with s.transaction():
                        raise KeyboardInterrupt
                finally:
                    self.assertEqual(s._tx_depth, 1)
        self.assertEqual(s._tx_depth, 0)
        self.assertIsNone(held_comment(s, "R-1", "inline:1"))

    def test_feedback_cutoff_upserts_and_reads_back(self):
        s = self.make_store()
        self.assertIsNone(s.feedback_cutoff("pr-1"))
        s.save_feedback_cutoff("pr-1", 1000.0, "h0")
        self.assertEqual(s.feedback_cutoff("pr-1"), (1000.0, "h0"))
        s.save_feedback_cutoff("pr-1", 2000.0, "h1")
        self.assertEqual(s.feedback_cutoff("pr-1"), (2000.0, "h1"))
        self.assertIsNone(s.feedback_cutoff("pr-2"))

    def test_pool_updated_heads_is_empty_for_an_unknown_pr_and_records_idempotently(self):
        s = self.make_store()
        self.assertEqual(list(s.pool_updated_heads("pr-1")), [])
        s.record_pool_update("pr-1", "h0")
        s.record_pool_update("pr-1", "h0")
        s.record_pool_update("pr-1", "h1")
        self.assertEqual(sorted(s.pool_updated_heads("pr-1")), ["h0", "h1"])
        self.assertEqual(list(s.pool_updated_heads("pr-2")), [])

    def test_pr_feedback_writes_roll_back_with_the_transaction(self):
        s = self.make_store()
        with self.assertRaises(RuntimeError):
            with s.transaction():
                s.save_feedback_cutoff("pr-1", 1.0, "h0")
                s.record_pool_update("pr-1", "h0")
                raise RuntimeError("boom")
        self.assertIsNone(s.feedback_cutoff("pr-1"))
        self.assertEqual(list(s.pool_updated_heads("pr-1")), [])

    def test_prune_removes_old_rows_from_both_tables_and_keeps_young_ones(self):
        clock = {"now": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)}
        s = self.make_store(now=lambda: clock["now"].isoformat())
        s.save_feedback_cutoff("old", 1.0, "h0")
        s.record_pool_update("old", "h0")
        clock["now"] += datetime.timedelta(days=20)
        s.save_feedback_cutoff("young", 2.0, "h1")
        s.record_pool_update("young", "h1")
        clock["now"] += datetime.timedelta(days=15)

        s.prune_pr_feedback_state(30)

        self.assertIsNone(s.feedback_cutoff("old"))
        self.assertEqual(list(s.pool_updated_heads("old")), [])
        self.assertEqual(s.feedback_cutoff("young"), (2.0, "h1"))
        self.assertEqual(list(s.pool_updated_heads("young")), ["h1"])

    def test_set_log_records_one_session_per_distinct_path_in_order(self):
        s = self.make_store()
        step = self._step(s, role="agent")

        s.set_log(step, "/l/a.log")
        s.set_log(step, "/l/b.log")

        self.assertEqual([(x.n, x.log_path) for x in s.step_sessions(step)], [(1, "/l/a.log"), (2, "/l/b.log")])
        self.assertEqual(s.get_node(step).log_path, "/l/b.log")

    def test_set_log_with_the_newest_path_again_adds_no_session(self):
        s = self.make_store()
        step = self._step(s, role="agent")

        s.set_log(step, "/l/a.log")
        s.set_log(step, "/l/a.log")

        self.assertEqual([x.n for x in s.step_sessions(step)], [1])

    def test_set_log_with_an_empty_path_clears_the_log_and_adds_no_session(self):
        s = self.make_store()
        step = self._step(s, role="agent")
        s.set_log(step, "/l/a.log")

        s.set_log(step, "")

        self.assertIsNone(s.get_node(step).log_path)
        self.assertEqual([x.n for x in s.step_sessions(step)], [1])

    def test_end_session_marks_the_newest_open_session_once(self):
        s = self.make_store()
        step = self._step(s, role="agent")
        self.assertIsNone(s.end_session(step, "died"))
        s.set_log(step, "/l/a.log")
        s.set_log(step, "/l/b.log")

        self.assertEqual(s.end_session(step, "stalled"), 2)
        self.assertIsNone(s.end_session(step, "died"))

        self.assertEqual([x.ended_reason for x in s.step_sessions(step)], [None, "stalled"])

    def test_a_step_with_no_log_has_no_sessions(self):
        s = self.make_store()
        step = self._step(s, role="agent")

        self.assertEqual(s.step_sessions(step), [])
