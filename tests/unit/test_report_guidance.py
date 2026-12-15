import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import lightcycle.cli as cli_mod
from lightcycle.application.errors import UseCaseError
from lightcycle.application.inspect.report_guidance import ReportGuidanceUseCase, parse_since
from lightcycle.config import Config
from lightcycle.container import Container
from tests.support.fake_fs import FakeFs
from tests.support.fake_git import FakeGit
from tests.support.fake_github import FakeGitHub
from tests.support.fake_store import FakeStore
from tests.support.installed_steps import AGENT, HUMAN, SCRIPT, graph, installed
from tests.unit.test_doctor import FakeWorkflowBundle, FakeWorkflowSource
from tests.unit.test_select_guidance import _entry as _sized_entry

ROOT = "/kb"
ISSUE_A = "https://github.com/x/y/issues/1"
ISSUE_B = "https://github.com/x/y/issues/2"


def _cfg():
    path = os.path.join(tempfile.mkdtemp(), "config")
    Path(path).write_text(
        "guidance-unused-after-deliveries: 60\nguidance-dormant-days: 60\n"
        "guidance-budget-bytes: 8192\n")
    return Config(environ={"LC_CONFIG": path})


def _entry(status="stable", covers=None, stale_after=None, facets=None, steps=None, projects=None):
    lines = ["---", "type: Guidance", "status: %s" % status, "verified: ken"]
    if covers:
        lines.append("covers: %s" % covers)
    if stale_after:
        lines.append("stale_after: %s" % stale_after)
    lines.append("applies-to:")
    if facets is not None:
        lines.append("  facets: [%s]" % ", ".join(facets))
    if steps is not None:
        lines.append("  steps: [%s]" % ", ".join(steps))
    if projects is not None:
        lines.append("  projects: [%s]" % ", ".join(projects))
    lines += ["---", "", "body", ""]
    return "\n".join(lines).encode()


def _setup(files, github=None, added=None, approvals=None, steps=None, cfg=None):
    if added is None:
        added = {name: "2020-01-01T00:00:00+00:00" for name in files}
    store = FakeStore()
    store.add_project("guidance", local_path=ROOT)
    fs = FakeFs(dirs={ROOT: []})
    git = FakeGit(ref="origin/main", ref_files={"origin/main": dict(files)}, added=added,
                  approvals=approvals)
    github = github or FakeGitHub()
    source, bundle = steps if steps is not None else (FakeWorkflowSource(), FakeWorkflowBundle())
    return store, fs, github, ReportGuidanceUseCase(
        store, fs, git, github, cfg or _cfg(), source, bundle)


def _step(store, item, delivered, cited=None, created_at=None, stage="write-code"):
    sid = store.create_step(stage=stage, role="agent", item=item)
    if delivered is not None:
        store.add_artifact(sid, "guidance-delivered", delivered, internal=True)
    if cited is not None:
        store.add_artifact(sid, "guidance-cited", cited, internal=True)
    if created_at:
        store._records[sid]["created_at"] = created_at
    return sid


def _rows(report):
    return {r.id: r for r in report.rows}


class TestCounts(unittest.TestCase):
    def test_no_readable_ref_adds_a_note_and_no_rows(self):
        store = FakeStore()
        store.add_project("guidance", local_path=ROOT)
        git = FakeGit(origin="git@x:kb.git", ref=None)
        report = ReportGuidanceUseCase(
            store, FakeFs(dirs={ROOT: []}), git, FakeGitHub(), _cfg(),
            FakeWorkflowSource(), FakeWorkflowBundle()).execute(0.0)
        self.assertEqual(report.rows, ())
        self.assertEqual(len(report.notes), 1)
        self.assertIn("not been fetched", report.notes[0])

    def test_counts_and_last_delivered_match_the_records(self):
        store, fs, gh, use = _setup({"a.md": _entry(), "b.md": _entry()})
        i1, i2 = store.create_item("t", "d"), store.create_item("u", "d")
        _step(store, i1, "a\nb", cited="a", created_at="2026-10-01T09:00:00+00:00")
        _step(store, i1, "a\nghost", created_at="2026-10-05T09:00:00+00:00")
        _step(store, i2, "", created_at="2026-10-09T09:00:00+00:00")
        rows = _rows(use.execute(time.time()))
        self.assertEqual((rows["a"].deliveries, rows["a"].citations), (2, 1))
        self.assertEqual((rows["b"].deliveries, rows["b"].citations), (1, 0))
        self.assertEqual(rows["a"].last_delivered, "2026-10-05T09:00:00+00:00")
        self.assertNotIn("ghost", rows)

    def test_report_writes_nothing(self):
        store, fs, gh, use = _setup({"a.md": _entry(covers=ISSUE_A)}, FakeGitHub(
            issue_states={ISSUE_A: "CLOSED"}))
        item = store.create_item("t", "d")
        _step(store, item, "a")
        before = [list(store.item_artifacts(s.id)) for s in store.all_steps_including_done()]
        notes_before = [s.notes for s in store.all_steps_including_done()]
        use.execute(time.time())
        after = [list(store.item_artifacts(s.id)) for s in store.all_steps_including_done()]
        self.assertEqual(before, after)
        self.assertEqual(notes_before, [s.notes for s in store.all_steps_including_done()])
        self.assertEqual(fs.writes, [])

    def test_unregistered_or_missing_repo_raises(self):
        with self.assertRaises(UseCaseError):
            ReportGuidanceUseCase(FakeStore(), FakeFs(), FakeGit(), FakeGitHub(), _cfg(),
            FakeWorkflowSource(), FakeWorkflowBundle()).execute(0.0)
        store = FakeStore()
        store.add_project("guidance", local_path="/gone")
        with self.assertRaises(UseCaseError):
            ReportGuidanceUseCase(store, FakeFs(), FakeGit(), FakeGitHub(), _cfg(),
            FakeWorkflowSource(), FakeWorkflowBundle()).execute(0.0)


class _UnreadableApprovals(FakeGit):
    def path_dates(self, root, ref, paths):
        got = super().path_dates(root, ref, paths)
        return {p: (a, None if p == "c.md" else lc) for p, (a, lc) in got.items()}


class TestApproval(unittest.TestCase):
    def test_a_stable_entry_carries_sha_date_pr_and_a_verified_line(self):
        store, fs, gh, use = _setup({"a.md": _entry()}, approvals={
            "a.md": ("abcdef1234567", "2026-10-02T10:00:00+01:00", "feat: add a (#42)")})
        row = _rows(use.execute(time.time()))["a"]
        self.assertEqual(
            (row.approval.state, row.approval.sha, row.approval.date, row.approval.pr),
            ("known", "abcdef1234567", "2026-10-02T10:00:00+01:00", "42"))
        self.assertEqual(row.verified, "ken")

    def test_a_subject_without_a_trailing_pr_number_has_no_pr(self):
        store, fs, gh, use = _setup({"a.md": _entry()}, approvals={
            "a.md": ("abc1234", "2026-10-02T10:00:00+01:00", "fix (#4) later")})
        self.assertEqual(_rows(use.execute(time.time()))["a"].approval.pr, "")

    def test_known_none_and_unknown_are_told_apart(self):
        files = {"a.md": _entry(), "b.md": _entry(), "c.md": _entry()}
        store, fs, gh, use = _setup(files, approvals={
            "a.md": ("abc1234", "2026-10-02T10:00:00+01:00", "feat: a (#7)"), "b.md": ()})
        git = _UnreadableApprovals(
            ref="origin/main", ref_files={"origin/main": dict(files)},
            added={n: "2020-01-01T00:00:00+00:00" for n in files},
            approvals={"a.md": ("abc1234", "2026-10-02T10:00:00+01:00", "feat: a (#7)"), "b.md": ()})
        report = ReportGuidanceUseCase(store, fs, git, gh, _cfg(),
            FakeWorkflowSource(), FakeWorkflowBundle()).execute(time.time())
        rows = _rows(report)
        self.assertEqual(
            [rows[i].approval.state for i in "abc"], ["known", "none", "unknown"])
        self.assertTrue(any("approval unknown" in n for n in rows["c"].notes))
        self.assertFalse(any("approval unknown" in n for n in rows["a"].notes))

    def test_a_non_stable_entry_has_state_none(self):
        store, fs, gh, use = _setup({"a.md": _entry(status="draft")})
        self.assertEqual(_rows(use.execute(time.time()))["a"].approval.state, "none")


class TestNewEntries(unittest.TestCase):
    def test_recent_add_date_gives_a_note_and_an_old_one_flags(self):
        now = time.time()
        recent = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 3 * 86400))
        old = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 90 * 86400))
        store, fs, gh, use = _setup(
            {"new.md": _entry(), "old.md": _entry(), "unknown.md": _entry()},
            added={"new.md": recent, "old.md": old})
        rows = _rows(use.execute(now))
        self.assertEqual(rows["new"].flags, ())
        self.assertEqual(rows["new"].notes, ("new - 3 of 60 days old",))
        self.assertEqual([f.name for f in rows["old"].flags], ["never-delivered"])
        self.assertEqual([f.name for f in rows["unknown"].flags], ["never-delivered"])
        self.assertIn("add date unreadable", rows["unknown"].notes[0])


class TestCovers(unittest.TestCase):
    def test_mixed_closed_open_and_not_an_issue(self):
        gh = FakeGitHub(issue_states={ISSUE_A: "CLOSED", ISSUE_B: "OPEN"})
        store, fs, gh, use = _setup({
            "a.md": _entry(covers=ISSUE_A),
            "b.md": _entry(covers=ISSUE_B),
            "c.md": _entry(covers="https://github.com/x/y/pull/9"),
        }, gh)
        rows = _rows(use.execute(time.time()))
        self.assertIn("covers-closed", [f.name for f in rows["a"].flags])
        self.assertIn("closed upstream", [f for f in rows["a"].flags if f.name == "covers-closed"][0].evidence)
        self.assertNotIn("covers-closed", [f.name for f in rows["b"].flags])
        self.assertEqual(rows["b"].notes, ())
        self.assertNotIn("covers-closed", [f.name for f in rows["c"].flags])
        self.assertEqual(rows["c"].notes, ("covers is not a GitHub issue URL",))
        self.assertNotIn("https://github.com/x/y/pull/9", gh.issue_state_calls)

    def test_unreachable_github_is_unknown_after_one_call(self):
        gh = FakeGitHub(failing_calls={"issue_state"})
        store, fs, gh, use = _setup({
            "a.md": _entry(covers=ISSUE_A), "b.md": _entry(covers=ISSUE_B),
        }, gh)
        report = use.execute(time.time())
        self.assertEqual(gh.issue_state_calls, [ISSUE_A])
        for row in report.rows:
            self.assertNotIn("covers-closed", [f.name for f in row.flags])
            self.assertEqual(len(row.notes), 1)
        self.assertTrue(any("GitHub unreachable" in n for n in report.notes))

    def test_an_unexpected_state_is_unknown(self):
        gh = FakeGitHub(issue_states={ISSUE_A: "WEIRD"})
        store, fs, gh, use = _setup({"a.md": _entry(covers=ISSUE_A)}, gh)
        row = _rows(use.execute(time.time()))["a"]
        self.assertEqual(row.flags[0].name if row.flags else None, "never-delivered")
        self.assertIn("WEIRD", row.notes[0])


PIN = "lightcycle/spec-driven@466e42b44360f2ece519daf346d793768531a08e"


def _item(store, repo=None, workflow=PIN):
    item = store.create_item("t", "d", workflow=workflow)
    if repo:
        store.add_artifact(item, "repo", repo)
    return item


class TestOpportunity(unittest.TestCase):
    def _store(self, files):
        store, fs, gh, use = _setup(files)
        store.add_project("kenmclennan/lightcycle", facets=["python", "cli"])
        return store, use

    def test_opportunity_counts_matching_spawns_and_work_lists_the_project(self):
        store, use = self._store({
            "py.md": _entry(facets=["python"]), "rs.md": _entry(facets=["rust"]),
            "rv.md": _entry(steps=["review-code"]), "lc.md": _entry(steps=["lightcycle/write-code"]),
            "other.md": _entry(steps=["elsewhere/write-code"]),
        })
        item = _item(store, "kenmclennan/lightcycle")
        for _ in range(3):
            _step(store, item, "")
        report = use.execute(time.time())
        rows = _rows(report)
        self.assertEqual(rows["py"].opportunity, 3)
        self.assertEqual(rows["rs"].opportunity, 0)
        self.assertEqual(rows["rv"].opportunity, 0)
        self.assertEqual(rows["lc"].opportunity, 3)
        self.assertEqual(rows["other"].opportunity, 0)
        self.assertEqual(report.spawns, 3)
        self.assertEqual(report.projects, ({
            "project": "kenmclennan/lightcycle", "registered": True,
            "facets": ["python", "cli"], "spawns": 3,
            "steps": [{"stage": "write-code", "origin": "lightcycle", "count": 3}],
        },))

    def test_project_targeted_entry_counts_only_matching_spawns(self):
        store, use = self._store({"t.md": _entry(projects=["kenmclennan/lightcycle"])})
        store.add_project("other/repo")
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        _step(store, _item(store, "other/repo"), "")
        self.assertEqual(_rows(use.execute(time.time()))["t"].opportunity, 2)

    def test_deliveries_resolve_registered_unregistered_and_ambiguous_projects_together(self):
        store, use = self._store({"py.md": _entry(facets=["python"])})
        store.add_project("a/dup")
        store.add_project("b/dup")
        for repo in ("kenmclennan/lightcycle", "lightcycle", "ghost/repo", "dup"):
            _step(store, _item(store, repo), "")
        report = use.execute(time.time())
        buckets = {p["project"]: p for p in report.projects}
        self.assertEqual(buckets["kenmclennan/lightcycle"]["spawns"], 2)
        self.assertTrue(buckets["kenmclennan/lightcycle"]["registered"])
        self.assertEqual(buckets["kenmclennan/lightcycle"]["facets"], ["python", "cli"])
        for ref in ("ghost/repo", "dup"):
            self.assertFalse(buckets[ref]["registered"])
            self.assertEqual(buckets[ref]["facets"], [])

    def test_unresolvable_projects_are_listed_unregistered_with_no_facets(self):
        store, use = self._store({"any.md": _entry(), "py.md": _entry(facets=["python"])})
        _step(store, _item(store), "")
        _step(store, _item(store, "ghost/repo"), "")
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        report = use.execute(time.time())
        rows = _rows(report)
        self.assertEqual(rows["any"].opportunity, 4)
        self.assertEqual(rows["py"].opportunity, 2)
        by = {p["project"]: p for p in report.projects}
        self.assertEqual(set(by), {None, "ghost/repo", "kenmclennan/lightcycle"})
        self.assertEqual((by[None]["registered"], by[None]["facets"]), (False, []))
        self.assertEqual((by["ghost/repo"]["registered"], by["ghost/repo"]["facets"]), (False, []))
        self.assertEqual(report.projects[0]["project"], "kenmclennan/lightcycle")

    def test_only_a_guidance_delivered_record_makes_a_spawn(self):
        store, use = self._store({"any.md": _entry()})
        item = _item(store, "kenmclennan/lightcycle")
        _step(store, item, None)
        _step(store, item, "")
        report = use.execute(time.time())
        self.assertEqual(report.spawns, 1)
        self.assertEqual(_rows(report)["any"].opportunity, 1)

    def test_since_bounds_every_count_and_a_boundary_date_is_included(self):
        store, use = self._store({"any.md": _entry()})
        item = _item(store, "kenmclennan/lightcycle")
        _step(store, item, "any", cited="any", created_at="2026-10-01T00:00:00+01:00")
        _step(store, item, "any", cited="any", created_at="2026-09-30T23:59:59+01:00")
        report = use.execute(time.time(), "2026-10-01")
        row = _rows(report)["any"]
        self.assertEqual((row.deliveries, row.citations, row.opportunity), (1, 1, 1))
        self.assertEqual((report.since, report.spawns), ("2026-10-01", 1))

    def test_since_leaves_last_delivered_and_flags_alone(self):
        store, use = self._store({"any.md": _entry()})
        item = _item(store, "kenmclennan/lightcycle")
        for _ in range(60):
            _step(store, item, "any", created_at="2026-08-01T00:00:00+00:00")
        row = _rows(use.execute(time.time(), "2026-10-01"))["any"]
        self.assertEqual(row.deliveries, 0)
        self.assertEqual(row.last_delivered, "2026-08-01T00:00:00+00:00")
        self.assertIn("unused", [f.name for f in row.flags])

    def test_no_window_reports_a_null_since(self):
        store, use = self._store({"any.md": _entry()})
        self.assertEqual(use.execute(time.time()).as_dict()["window"], {"since": None})

    def test_a_deprecated_entry_reports_its_opportunity(self):
        store, use = self._store({"old.md": _entry(status="deprecated")})
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        self.assertEqual(_rows(use.execute(time.time()))["old"].opportunity, 1)

    def test_opportunity_consults_the_delivery_matcher(self):
        store, use = self._store({"any.md": _entry()})
        _step(store, _item(store, "kenmclennan/lightcycle"), "")
        with mock.patch(
            "lightcycle.application.inspect.report_guidance.matches", return_value=False
        ) as matcher:
            row = _rows(use.execute(time.time()))["any"]
        self.assertTrue(matcher.called)
        self.assertEqual(row.opportunity, 0)


class TestParseSince(unittest.TestCase):
    def test_bad_dates_are_refused(self):
        for bad in ("2026-13-01", "10-01-2026", "2026-1-1"):
            with self.assertRaises(UseCaseError):
                parse_since(bad)

    def test_a_real_date_and_none_pass(self):
        self.assertEqual(parse_since("2026-10-01"), "2026-10-01")
        self.assertIsNone(parse_since(None))


class TestCmdGuidance(unittest.TestCase):
    def setUp(self):
        self._orig = cli_mod._container
        self.addCleanup(lambda: cli_mod.set_container(self._orig))

    def _run(self, store, fs, argv, git):
        cli_mod.set_container(Container(
            config=_cfg(), git=git, store=store, spawner=object(), workers=object(),
            fs=fs, github=FakeGitHub(), lock=object(), breaker=object(),
            workflow_source=FakeWorkflowSource(), workflow_bundle=FakeWorkflowBundle(),
        ))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_mod.cmd_guidance(argv) or 0
        return rc, out.getvalue(), err.getvalue()

    def test_json_prints_the_contract_shape(self):
        store, fs, gh, use = _setup({"a.md": _entry()})
        item = store.create_item("t", "d")
        _step(store, item, "a", created_at="2026-10-01T09:30:00+01:00")
        rc, out, err = self._run(store, fs, ["--json"], use._git)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data), {"window", "work", "entries", "notes", "overflows"})
        entry = data["entries"][0]
        self.assertEqual(entry["id"], "a")
        self.assertEqual(entry["status"], "stable")
        self.assertEqual((entry["deliveries"], entry["citations"]), (1, 0))
        self.assertEqual(entry["last_delivered"], "2026-10-01T09:30:00+01:00")
        self.assertEqual(set(entry), {
            "id", "status", "deliveries", "citations", "opportunity", "last_delivered", "flags",
            "notes", "approval"})
        self.assertEqual(entry["approval"]["state"], "none")

    def test_the_text_table_shows_the_approval(self):
        store, fs, gh, use = _setup({"a.md": _entry()}, approvals={
            "a.md": ("abcdef1234567", "2026-10-02T10:00:00+01:00", "feat: a (#42)")})
        rc, out, err = self._run(store, fs, [], use._git)
        self.assertEqual(rc, 0, err)
        self.assertIn("APPROVED", out)
        self.assertIn("2026-10-02 abcdef1 #42 verified: ken", out)

    def test_text_prints_a_table(self):
        store, fs, gh, use = _setup({"a.md": _entry()})
        rc, out, err = self._run(store, fs, [], use._git)
        self.assertEqual(rc, 0, err)
        self.assertIn("LAST DELIVERED", out)
        self.assertIn("never", out)
        self.assertIn("never-delivered", out)

    def test_refuses_cleanly_without_a_guidance_repo(self):
        rc, out, err = self._run(FakeStore(), FakeFs(), ["--json"], FakeGit())
        self.assertEqual(rc, 1)
        self.assertIn("no guidance repo is registered", err)


class TestCmdGuidanceWindow(unittest.TestCase):
    def setUp(self):
        self._orig = cli_mod._container
        self.addCleanup(lambda: cli_mod.set_container(self._orig))

    def _run(self, argv):
        store, fs, gh, use = _setup({"a.md": _entry(facets=["python"])})
        store.add_project("kenmclennan/lightcycle", facets=["python"])
        _step(store, _item(store, "kenmclennan/lightcycle"), "a",
              created_at="2026-10-02T09:00:00+01:00")
        cli_mod.set_container(Container(
            config=_cfg(), git=use._git, store=store, spawner=object(), workers=object(),
            fs=fs, github=FakeGitHub(), lock=object(), breaker=object(),
            workflow_source=FakeWorkflowSource(), workflow_bundle=FakeWorkflowBundle(),
        ))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_mod.cmd_guidance(argv) or 0
        return rc, out.getvalue(), err.getvalue()

    def test_json_carries_window_work_and_opportunity(self):
        rc, out, err = self._run(["--json", "--since", "2026-10-01"])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["window"], {"since": "2026-10-01"})
        self.assertEqual(data["work"]["spawns"], 1)
        self.assertEqual(data["work"]["projects"][0]["facets"], ["python"])
        self.assertEqual(data["entries"][0]["opportunity"], 1)

    def test_text_shows_window_column_and_work_block(self):
        rc, out, err = self._run(["--since", "2026-10-01"])
        self.assertEqual(rc, 0, err)
        self.assertIn("window: since 2026-10-01", out)
        self.assertIn("OPPORTUNITY", out)
        self.assertIn("work (facets as registered now)", out)
        self.assertIn("kenmclennan/lightcycle  facets: python  1 spawns: lightcycle/write-code 1", out)

    def test_an_invalid_since_exits_1(self):
        rc, out, err = self._run(["--since", "2026-13-01"])
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("YYYY-MM-DD", err)


_ORIGINS = {"acme": ("sha1", {
    "write-code": AGENT, "other-agent": AGENT, "script-step": SCRIPT, "human-step": HUMAN,
}, {"wf": graph(
    ("write-code", "done", "other-agent"), ("other-agent", "done", "script-step"),
    ("script-step", "done", "human-step"))})}


def _budget_cfg(budget):
    path = os.path.join(tempfile.mkdtemp(), "config")
    lines = "guidance-unused-after-deliveries: 60\nguidance-dormant-days: 60\n"
    if budget is not None:
        lines += "guidance-budget-bytes: %s\n" % budget
    Path(path).write_text(lines)
    return Config(environ={"LC_CONFIG": path})


def _overflow_report(files, projects=(("acme/x", ()),), budget="100", origins=_ORIGINS):
    store, fs, gh, use = _setup(
        files, steps=installed(origins) if origins is not None else None,
        cfg=_budget_cfg(budget))
    for identity, facets in projects:
        store.add_project(identity, facets=list(facets))
    return use.execute(time.time())


_SIZED = {
    "a.md": _sized_entry(steps=["write-code"], body="x" * 60),
    "b.md": _sized_entry(steps=["write-code"], body="x" * 60),
    "c.md": _sized_entry(body="x" * 10),
}


class TestOverflows(unittest.TestCase):
    def test_overflow_object_carries_the_five_fields(self):
        data = _overflow_report(_SIZED).as_dict()
        self.assertEqual(data["overflows"], [{
            "project": "acme/x", "step": "acme/write-code", "matched_bytes": 130,
            "budget": 100, "skipped": ["b"]}])

    def test_a_project_that_does_not_overflow_is_absent(self):
        files = {
            "a.md": _sized_entry(facets=["python"], steps=["write-code"], body="x" * 60),
            "b.md": _sized_entry(facets=["python"], steps=["write-code"], body="x" * 60),
            "python.md": b"",
        }
        data = _overflow_report(
            files, projects=(("py/x", ("python",)), ("kt/x", ("kotlin",)))).as_dict()
        self.assertEqual([o["project"] for o in data["overflows"]], ["py/x"])

    def test_nothing_overflowing_is_an_empty_list(self):
        self.assertEqual(_overflow_report(_SIZED, budget="8192").as_dict()["overflows"], [])

    def test_a_pair_exactly_on_the_bound_is_not_an_overflow(self):
        files = {"a.md": _sized_entry(body="x" * 60), "b.md": _sized_entry(body="x" * 60)}
        probe = _overflow_report(files, budget="1").as_dict()["overflows"]
        total = probe[0]["matched_bytes"]
        self.assertEqual(
            _overflow_report(files, budget=str(total)).as_dict()["overflows"], [])

    def test_the_guidance_project_is_not_simulated(self):
        report = _overflow_report(_SIZED, projects=())
        self.assertEqual(report.overflows, ())

    def test_a_draft_entry_is_not_counted(self):
        files = dict(_SIZED)
        files["d.md"] = _sized_entry(status="draft", body="x" * 500)
        data = _overflow_report(files).as_dict()
        self.assertEqual(data["overflows"][0]["matched_bytes"], 130)

    def test_script_and_human_stages_yield_no_object(self):
        files = {"a.md": _sized_entry(body="x" * 60), "b.md": _sized_entry(body="x" * 60)}
        steps = [o["step"] for o in _overflow_report(files).as_dict()["overflows"]]
        self.assertEqual(sorted(steps), ["acme/other-agent", "acme/write-code"])

    def test_an_unreadable_budget_skips_with_one_note(self):
        report = _overflow_report(_SIZED, budget=None)
        self.assertEqual(report.overflows, ())
        self.assertEqual(
            len([n for n in report.notes if n.startswith("budget check skipped:")]), 1)

    def test_no_installed_steps_gives_no_overflows_and_no_note(self):
        report = _overflow_report(_SIZED, origins=None)
        self.assertEqual(report.overflows, ())
        self.assertFalse(any("budget check skipped" in n for n in report.notes))

    def test_since_does_not_change_overflows(self):
        store, fs, gh, use = _setup(
            _SIZED, steps=installed(_ORIGINS), cfg=_budget_cfg("100"))
        store.add_project("acme/x")
        self.assertEqual(
            use.execute(time.time(), "2026-10-01").overflows, use.execute(time.time()).overflows)


class TestCmdGuidanceOverflows(unittest.TestCase):
    def setUp(self):
        self._orig = cli_mod._container
        self.addCleanup(lambda: cli_mod.set_container(self._orig))

    def test_text_prints_one_overflow_line_between_notes_and_work(self):
        store, fs, gh, use = _setup(
            _SIZED, steps=installed(_ORIGINS), cfg=_budget_cfg("100"))
        store.add_project("acme/x")
        source, bundle = installed(_ORIGINS)
        cli_mod.set_container(Container(
            config=_budget_cfg("100"), git=use._git, store=store, spawner=object(),
            workers=object(), fs=fs, github=FakeGitHub(), lock=object(), breaker=object(),
            workflow_source=source, workflow_bundle=bundle,
        ))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_mod.cmd_guidance([]) or 0
        self.assertEqual(rc, 0, err.getvalue())
        lines = [l for l in out.getvalue().splitlines() if l.startswith("overflow:")]
        self.assertEqual(len(lines), 1)
        for part in ("acme/x", "acme/write-code", "130", "100", "b"):
            self.assertIn(part, lines[0])
        self.assertLess(out.getvalue().index("overflow:"), out.getvalue().index("work: no spawns"))

    def test_text_prints_no_overflow_line_without_one(self):
        store, fs, gh, use = _setup({"a.md": _entry()})
        cli_mod.set_container(Container(
            config=_cfg(), git=use._git, store=store, spawner=object(), workers=object(),
            fs=fs, github=FakeGitHub(), lock=object(), breaker=object(),
            workflow_source=FakeWorkflowSource(), workflow_bundle=FakeWorkflowBundle(),
        ))
        out = io.StringIO()
        with redirect_stdout(out):
            cli_mod.cmd_guidance([])
        self.assertNotIn("overflow:", out.getvalue())


if __name__ == "__main__":
    unittest.main()


def _mixed_fixture():
    store, fs, gh, use = _setup(
        {
            "a.md": _entry(facets=["kotlin"]),
            "b.md": _entry(steps=["write-code"]),
            "c.md": _entry(steps=["lightcycle/review-code"]),
            "d.md": _entry(projects=["x/y"]),
            "e.md": _entry(),
        },
        approvals={"a.md": ("abc1234", "2026-10-02T10:00:00+01:00", "feat: a (#4)"), "e.md": ()})
    store.add_project("x/y", local_path="/x", facets=["kotlin"])
    pinned = _item(store, "x/y")
    plain = _item(store, "other/repo", workflow=None)
    bare = _item(store, None, workflow=None)
    _step(store, pinned, "a\nb", cited="a", created_at="2026-10-05T09:00:00+00:00")
    _step(store, pinned, "a\nc", created_at="2026-10-06T09:00:00+00:00", stage="review-code")
    _step(store, plain, "b\nd", cited="b", created_at="2026-09-01T09:00:00+00:00")
    _step(store, plain, "e", created_at="2026-10-07T09:00:00+00:00", stage="review-code")
    _step(store, bare, "a\nd", created_at="2026-10-08T09:00:00+00:00")
    _step(store, bare, None, created_at="2026-10-08T09:00:00+00:00")
    return use


class TestMatchingGroups(unittest.TestCase):
    def test_report_json_is_pinned_for_a_mixed_fixture(self):
        report = _mixed_fixture().execute(1792000000, since="2026-10-01")
        self.assertEqual(json.dumps(report.as_dict(), sort_keys=True, default=str), PINNED)

    def test_matching_runs_once_per_entry_and_distinct_step_context(self):
        calls = []
        from lightcycle.application.inspect import report_guidance as rg
        real = rg.matches

        def counting(*args):
            calls.append(args)
            return real(*args)

        def run(n, stages):
            store, fs, gh, use = _setup({"a.md": _entry(), "b.md": _entry(steps=["x"])})
            item = store.create_item("t", "d")
            for i in range(n):
                _step(store, item, "a", stage=stages[i % len(stages)],
                      created_at="2026-10-05T09:00:00+00:00")
            calls.clear()
            with mock.patch.object(rg, "matches", counting):
                report = use.execute(time.time())
            return len(calls), _rows(report)

        small, _ = run(10, ["build"])
        large, _ = run(200, ["build"])
        self.assertEqual((small, large), (2, 2))
        split, rows = run(10, ["build", "x"])
        self.assertEqual(split, 4)
        self.assertEqual(rows["a"].opportunity, 10)
        self.assertEqual(rows["b"].opportunity, 5)

    def test_usage_does_not_build_full_steps(self):
        store, fs, gh, use = _setup({"a.md": _entry()})
        item = store.create_item("t", "d")
        _step(store, item, "a", created_at="2026-10-05T09:00:00+00:00")

        def boom():
            raise AssertionError("built full steps")

        whens = store.step_whens()
        store.step_whens = lambda: whens
        store.all_steps_including_done = boom
        self.assertEqual(_rows(use.execute(time.time()))["a"].deliveries, 1)

PINNED = '{"entries": [{"approval": {"date": "2026-10-02T10:00:00+01:00", "pr": "4", "sha": "abc1234", "state": "known", "subject": "feat: a (#4)", "verified": "ken"}, "citations": 1, "deliveries": 3, "flags": [], "id": "a", "last_delivered": "2026-10-08T09:00:00+00:00", "notes": [], "opportunity": 2, "status": "stable"}, {"approval": {"date": "", "pr": "", "sha": "", "state": "none", "subject": "", "verified": "ken"}, "citations": 0, "deliveries": 1, "flags": [], "id": "b", "last_delivered": "2026-10-05T09:00:00+00:00", "notes": [], "opportunity": 2, "status": "stable"}, {"approval": {"date": "", "pr": "", "sha": "", "state": "none", "subject": "", "verified": "ken"}, "citations": 0, "deliveries": 1, "flags": [], "id": "c", "last_delivered": "2026-10-06T09:00:00+00:00", "notes": ["too few deliveries to judge (1 of 60 needed)"], "opportunity": 1, "status": "stable"}, {"approval": {"date": "", "pr": "", "sha": "", "state": "none", "subject": "", "verified": "ken"}, "citations": 0, "deliveries": 1, "flags": [], "id": "d", "last_delivered": "2026-10-08T09:00:00+00:00", "notes": ["too few deliveries to judge (2 of 60 needed)"], "opportunity": 2, "status": "stable"}, {"approval": {"date": "", "pr": "", "sha": "", "state": "none", "subject": "", "verified": "ken"}, "citations": 0, "deliveries": 1, "flags": [], "id": "e", "last_delivered": "2026-10-07T09:00:00+00:00", "notes": ["too few deliveries to judge (1 of 60 needed)"], "opportunity": 4, "status": "stable"}], "notes": [], "overflows": [], "window": {"since": "2026-10-01"}, "work": {"projects": [{"facets": ["kotlin"], "project": "x/y", "registered": true, "spawns": 2, "steps": [{"count": 1, "origin": "lightcycle", "stage": "review-code"}, {"count": 1, "origin": "lightcycle", "stage": "write-code"}]}, {"facets": [], "project": null, "registered": false, "spawns": 1, "steps": [{"count": 1, "origin": null, "stage": "write-code"}]}, {"facets": [], "project": "other/repo", "registered": false, "spawns": 1, "steps": [{"count": 1, "origin": null, "stage": "review-code"}]}], "spawns": 4}}'
