import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch
from tests.support.step_factory import create_owned_step
from tests.support.null_collaborators import NoFlow

ROOT = Path(__file__).resolve().parents[2]
LC = str(ROOT / "bin" / "lc")

sys.path.insert(0, str(ROOT))
import lightcycle.adapters.lock as _lock_mod
import lightcycle.cli as _cli_mod
import lightcycle.commands.context as _context_mod
import lightcycle.container as _container_mod
from tests.support.fake_fs import graph_text_from_metas
from tests.support.fake_machine import FakeMachine
from tests.support.fake_store import FakeStore
from lightcycle.adapters.gitio import GitAdapter
from lightcycle.application.pool.tick import TickUseCase
from lightcycle.adapters.scaffold import ScaffoldAdapter
from lightcycle.adapters.workers import process_start_time, register_worker
from lightcycle.application.services.flow import FlowService
from lightcycle.application.services.worktree import WorktreeService
from lightcycle.domain.flow.flow import GUIDANCE_WORKSPACE
from lightcycle.domain.work import Artifact, State

from tests.support.isolation import inject_container, make_syncable_git_repo

_ABSENT_CONFIG = os.path.join(tempfile.mkdtemp(), "absent-config")


_GIT_IDENTITY_ENV = {
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "user.name",
    "GIT_CONFIG_VALUE_0": "t",
    "GIT_CONFIG_KEY_1": "user.email",
    "GIT_CONFIG_VALUE_1": "t@t",
}


def run_lc(*args, root=None, config=None):
    env = {**os.environ, **_GIT_IDENTITY_ENV}
    if root:
        env["LC_HOME"] = root
    else:
        env["LC_HOME"] = tempfile.mkdtemp()
    if config:
        env["LC_CONFIG"] = config
    return subprocess.run([sys.executable, LC, *args], capture_output=True, text=True, env=env)


_ORIGIN = "lightcycle"
_SHA = "testsha"
_DEFAULT_WORKFLOW = "%s/spec-driven" % _ORIGIN


def _origin_dir(root):
    return Path(root) / "workflows" / _ORIGIN


def _bundle(root):
    return _origin_dir(root) / _SHA


def _steps_dir(root):
    return _bundle(root) / "steps"


def _workflows_dir(root):
    return _bundle(root) / "workflows"


def _write_origin(root):
    d = _origin_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    (d / "origin.toml").write_text('url = "local"\nref = "main"\ncurrent = "%s"\n' % _SHA)


def make_workflow_repo():
    repo = tempfile.mkdtemp()
    subprocess.run(["git", "-C", repo, "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", repo, "config", "user.name", "t"], check=True)
    (Path(repo) / "source.toml").write_text(
        'name = "lightcycle"\ncontract = 1\ndescription = "seed"\n')
    (Path(repo) / "workflows").mkdir()
    (Path(repo) / "workflows" / "standard.md").write_text(
        "entry: build\n\nnodes:\n  build  coder\n")
    (Path(repo) / "steps").mkdir()
    (Path(repo) / "steps" / "coder.md").write_text("---\nmodel: sonnet\nstep: build\n---\nstub\n")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "seed"], check=True)
    return repo


def write_real_library_bundle(root):
    src = Path(__file__).resolve().parents[1] / "support" / "library"
    bundle = _bundle(root)
    bundle.mkdir(parents=True, exist_ok=True)
    for sub in ("workflows", "steps"):
        shutil.copytree(src / sub, bundle / sub, dirs_exist_ok=True)
    _write_origin(root)


def write_config(projects=None, specs=None):
    p = os.path.join(tempfile.mkdtemp(), "config")
    lines = []
    if projects is not None:
        lines.append("projects: %s" % projects)
    if specs is not None:
        lines.append("specs: %s" % specs)
    lines += [
        "context-artifact-project: specs",
        "context-artifact-types: spec",
        "branch-prefix: feat",
        "default-origin: lightcycle",
        "max-agents: 5",
        "worktree-retries: 6",
        "worktree-retry-sleep: 0.25",
        "max-boot-seconds: 120",
        "stall-seconds: 1800",
        "ci-check-ceiling-seconds: 3600",
        "ci-start-window-seconds: 600",
        "ci-no-workflows-wait-seconds: 60",
        "ci-unconfirmed-note-polls: 3",
        "release-hold-note-seconds: 60",
        "spin-cap: 3",
        "poll-seconds: 5",
        "github-poll-seconds: 60",
        "github-reserve-calls: 750",
        "github-view-refresh-polls: 10",
        "tick-lag-window-seconds: 300",
        "tick-lag-share: 50",
        "tick-stall-seconds: 120",
        "worker-history: 20",
        "editor: vi",
        "audit-shortcode: AUD",
        "backups-dir: %s" % tempfile.mkdtemp(),
        "backup-interval-minutes: 15",
        "guidance-fetch-minutes: 5",
        "backup-retention: 96",
        "max-title-length: 72",
        "price-sonnet-input-per-mtok: 2.00",
        "price-sonnet-output-per-mtok: 10.00",
        "price-sonnet-cache-write-per-mtok: 2.50",
        "price-sonnet-cache-read-per-mtok: 0.20",
        "price-opus-input-per-mtok: 5.00",
        "price-opus-output-per-mtok: 25.00",
        "price-opus-cache-write-per-mtok: 6.25",
        "price-opus-cache-read-per-mtok: 0.50",
        "price-haiku-input-per-mtok: 1.00",
        "price-haiku-output-per-mtok: 5.00",
        "price-haiku-cache-write-per-mtok: 1.25",
        "price-haiku-cache-read-per-mtok: 0.10",
        "shutdown-grace-seconds: 10",
        "tick-failure-cap: 5",
        "pool-upgrade-check-seconds: 900",
        "memory-reserve-fraction: 0.65",
    ]
    Path(p).write_text("".join(l + "\n" for l in lines))
    return p


def new_store():
    return tempfile.mkdtemp()


def git_in(root, *a):
    return subprocess.run(["git", "-C", root, *a], capture_output=True, text=True, check=True)


def make_repo(parent, name):
    remote = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    d = os.path.join(parent, name)
    os.makedirs(d, exist_ok=True)
    subprocess.run(["git", "init", "-q", d], check=True)
    git_in(d, "config", "user.email", "t@t")
    git_in(d, "config", "user.name", "t")
    git_in(d, "checkout", "-q", "-b", "main")
    (Path(d) / "README").write_text("x")
    git_in(d, "add", ".")
    git_in(d, "commit", "-q", "-m", "init")
    git_in(d, "remote", "add", "origin", remote)
    git_in(d, "push", "-q", "origin", "main")
    git_in(d, "fetch", "-q", "origin")
    return d


def _reset_git_repo(repo):
    listing = git_in(repo, "worktree", "list", "--porcelain").stdout
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        if not lines:
            continue
        path = lines[0].split(" ", 1)[1]
        if os.path.realpath(path) != os.path.realpath(repo):
            subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", path], check=True)
    subprocess.run(["git", "-C", repo, "worktree", "prune"], check=True)
    git_in(repo, "checkout", "-q", "main")
    for b in git_in(repo, "branch", "--format=%(refname:short)").stdout.split():
        if b != "main":
            git_in(repo, "branch", "-D", b)


_AGENT_SPECS = {
    "coder": ("sonnet", "build", {"done": "review"}),
    "reviewer": ("opus", "review", {"done": "open-pr", "rejected": "build"}),
    "pr-watcher": ("sonnet", "open-pr", {"done": "ready-merge", "ci-failed": "build"}),
    "driver": ("opus", None, None),
}

_STEP_SIGNALS = {"review": {"review_rounds": "rejected"}, "open-pr": {"conflicts": "~conflict"}}


def write_workflow(root, metas, name="spec-driven", entry=None, provides=None, disposition=None):
    wdir = _workflows_dir(root)
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / ("%s.md" % name)).write_text(
        graph_text_from_metas(metas, entry=entry, provides=provides, disposition=disposition)
    )
    _write_origin(root)


def write_workflow_from_steps(root, name="spec-driven"):
    from lightcycle import frontmatter

    metas = {}
    for f in sorted(_steps_dir(root).glob("*.md")):
        meta, _ = frontmatter.split_frontmatter(f.read_text())
        metas[f.stem] = meta
    write_workflow(root, metas, name)


def write_steps(root, roles=("coder", "reviewer", "pr-watcher", "driver"), provides=None):
    adir = _steps_dir(root)
    adir.mkdir(parents=True, exist_ok=True)
    metas = {}
    for r in roles:
        model, step, routes = _AGENT_SPECS[r]
        fm = ["---", "model: %s" % model]
        meta = {"model": model, "step": step}
        if step:
            fm.append("step: %s" % step)
        if routes:
            fm.append("routes:")
            fm += ["  %s: %s" % (o, n) for o, n in routes.items()]
            meta["routes"] = routes
        if _STEP_SIGNALS.get(step):
            fm.append("signals:")
            fm += ["  %s: %s" % (k, v) for k, v in _STEP_SIGNALS[step].items()]
            meta["signals"] = _STEP_SIGNALS[step]
        fm += ["---", "# %s" % r, "stub"]
        (adir / ("%s.md" % r)).write_text("\n".join(fm) + "\n")
        metas[r] = meta
    write_workflow(root, metas, entry="build", provides=provides)


_CONTRACT_SPECS = {
    "coder": dict(
        model="sonnet",
        step="build",
        accepts={"spec": "required", "branch": "optional"},
        produces={"branch": "required"},
        routes={"done": "review"},
    ),
    "reviewer": dict(
        model="opus",
        step="review",
        accepts={"spec": "required", "branch": "required"},
        produces={},
        routes={"done": "open-pr", "rejected": "build"},
    ),
    "pr-watcher": dict(
        model="sonnet",
        step="open-pr",
        accepts={"branch": "required"},
        produces={"pr": "required"},
        routes={"done": "ready-merge", "ci-failed": "build"},
    ),
}


def write_contract_steps(root, specs=None):
    specs = specs or _CONTRACT_SPECS
    adir = _steps_dir(root)
    adir.mkdir(parents=True, exist_ok=True)
    for r, s in specs.items():
        fm = ["---", "model: %s" % s["model"], "step: %s" % s["step"]]
        for blk in ("accepts", "produces", "routes"):
            d = s.get(blk) or {}
            if d:
                fm.append("%s:" % blk)
                fm += ["  %s: %s" % (k, v) for k, v in d.items()]
        fm += ["---", "# %s" % r, "stub"]
        (adir / ("%s.md" % r)).write_text("\n".join(fm) + "\n")
    write_workflow(root, specs, entry="build", provides={"spec"})


def call(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(list(args)) or 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


def _file_compat(argv):
    args = list(argv)
    spec = args[0]
    opts = {}
    blocked = []
    i = 1
    while i < len(args):
        k, v = args[i][2:], args[i + 1]
        if k == "blocked-by":
            blocked.append(v)
        else:
            opts[k] = v
        i += 2
    title = os.path.splitext(os.path.basename(spec))[0]
    nargs = ["item", title, "--description", "a description"]
    for k, flag in (("project", "--project"), ("workflow", "--workflow")):
        if opts.get(k):
            nargs += [flag, opts[k]]
    if not opts.get("project"):
        _cli_mod._container.store.add_project("acme/app", shortcode="APP")
        nargs += ["--project", "app"]
    nargs += ["--repo", "specs"]
    rc, item, err = call(_cli_mod.cmd_new, *nargs)
    item = item.strip()
    if rc:
        sys.stderr.write(err)
        return rc
    call(_cli_mod.cmd_attach, item, "spec", spec)
    if opts.get("repo"):
        call(_cli_mod.cmd_attach, item, "repo", opts["repo"])
    sargs = [item, "--state", "active"]
    if opts.get("workflow"):
        sargs += ["--workflow", opts["workflow"]]
    if opts.get("step"):
        sargs += ["--step", opts["step"]]
    rc, step_id, err = call(_cli_mod.cmd_set, *sargs)
    if rc:
        sys.stderr.write(err)
        return rc
    for b in blocked:
        call(_cli_mod.cmd_dep, step_id.strip(), "--needs", b)
    print(item)
    return 0


def _fake_setUp(test, *, steps=False, contract_steps=False):
    test.root = tempfile.mkdtemp()
    make_syncable_git_repo(test.root)
    cfg = write_config(projects=test.root, specs=test.root)
    write_workflow(test.root, {})
    if steps:
        write_steps(test.root)
    if contract_steps:
        write_contract_steps(test.root)
    test.store = FakeStore()
    test.store.add_project("specs", local_path=test.root)
    test.store.add_project("acme/app", shortcode="APP", local_path=test.root)
    inject_container(test, store=test.store, home=test.root, config_path=cfg)


class TestSkeleton(unittest.TestCase):
    def test_help_lists_subcommands(self):
        r = run_lc("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for verb in ("status", "claim", "done", "start", "sweep"):
            self.assertIn(verb, r.stdout)

    def test_unknown_subcommand_exits_2(self):
        r = run_lc("wibble")
        self.assertEqual(r.returncode, 2)

    def test_goal_is_an_unknown_command(self):
        r = run_lc("goal", "list")
        self.assertNotEqual(r.returncode, 0)

    def test_help_is_grouped_and_described(self):
        r = run_lc("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("See what's happening", r.stdout)
        self.assertIn("Start working", r.stdout)
        for line in r.stdout.splitlines():
            if line.strip().startswith("status "):
                self.assertGreater(len(line.split()), 3)
                break
        else:
            self.fail("status command not listed with a description")


class TestSpecsDir(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_specs_dir_prints_specs_root_from_config(self):
        rc, out, err = call(_cli_mod.cmd_specs_dir)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), self.root)


class TestTitleCap(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_new_item_title_over_cap_is_rejected_end_to_end(self):
        rc, out, err = call(_cli_mod.cmd_new, "item", "x" * 100, "--description", "a description")
        self.assertEqual(rc, 1)
        self.assertIn("72", err)


class TestModel(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_task_mapping_and_status(self):
        bid = create_owned_step(self.store, "build: thing", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_show, bid)
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(t["role"], "agent")
        self.assertEqual(t["stage"], "build")
        self.assertIn("item", t)
        self.assertEqual(t["state"], "queued")

    def test_status_lanes_json(self):
        h = create_owned_step(self.store, "spec: x", stage="spec", role="human")
        c = create_owned_step(self.store, "build: y", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_status, "--json")
        self.assertEqual(rc, 0, err)
        s = json.loads(out)
        self.assertIn(h, [t["id"] for t in s["inbox"]])
        self.assertIn(c, [t["id"] for t in s["queue"]])


class TestClaim(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_claim_returns_and_marks_in_progress(self):
        c = create_owned_step(self.store, "build: y", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(t["id"], c)
        self.assertEqual(t["state"], "running")
        rc2, out2, _ = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(out2.strip(), "")

    def test_claim_ignores_human(self):
        create_owned_step(self.store, "spec: x", stage="spec", role="human")
        rc, out, _ = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(out.strip(), "")

    def test_claim_assigns_worker_spawnid(self):
        b = create_owned_step(self.store, "build: y", stage="build", role="agent")
        cfg = write_config(projects=self.root, specs=self.root)
        inject_container(
            self, store=self.store, home=self.root, config_path=cfg,
            extra_env={"LC_SPAWNID": "spawn-xyz"},
        )
        os.environ["LC_SPAWNID"] = "spawn-xyz"
        self.addCleanup(os.environ.pop, "LC_SPAWNID", None)
        call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(self.store.get_node(b).claimed_by, "spawn-xyz")

    def test_claim_refuses_a_further_claim_after_its_step_is_done(self):
        b = create_owned_step(self.store, "build: y", stage="build", role="agent")
        cfg = write_config(projects=self.root, specs=self.root)
        inject_container(
            self, store=self.store, home=self.root, config_path=cfg,
            extra_env={"LC_SPAWNID": "spawn-xyz"},
        )
        os.environ["LC_SPAWNID"] = "spawn-xyz"
        self.addCleanup(os.environ.pop, "LC_SPAWNID", None)
        register_worker(self.root, {"spawnid": "spawn-xyz", "role": "agent", "step": None})
        call(_cli_mod.cmd_claim, "agent")
        self.store.complete_node(b, "done")
        second = create_owned_step(self.store, "build: z", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertNotEqual(rc, 0)
        self.assertIn("spawn-xyz", err)
        self.assertEqual(self.store.get_node(second).state, "queued")

    def test_corrupt_registry_exits_one_with_a_clean_message(self):
        create_owned_step(self.store, "build: y", stage="build", role="agent")
        cfg = write_config(projects=self.root, specs=self.root)
        inject_container(
            self, store=self.store, home=self.root, config_path=cfg,
            extra_env={"LC_SPAWNID": "spawn-xyz"},
        )
        os.environ["LC_SPAWNID"] = "spawn-xyz"
        self.addCleanup(os.environ.pop, "LC_SPAWNID", None)
        (Path(self.root) / "logs").mkdir(exist_ok=True)
        (Path(self.root) / "logs" / "workers.json").write_text("{not valid json")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("warning: could not read worker registry", err)
        self.assertLessEqual(len(err.strip().splitlines()), 2)

    def test_unresolvable_workflow_selector_parks_instead_of_crashing(self):
        item = self.store.create_item("item", "a description", workflow="ghost/whatever")
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        node = self.store.get_node(step)
        self.assertEqual(node.role, "human")


class TestFlow(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_advance_creates_next_step(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        self.store.complete_node(b, "done")
        rc, out, err = call(_cli_mod.cmd_advance, b, "done")
        self.assertEqual(rc, 0, err)
        new = out.strip()
        self.assertTrue(new)
        rc2, out2, _ = call(_cli_mod.cmd_show, new)
        nt = json.loads(out2)
        self.assertEqual(nt["role"], "agent")
        self.assertEqual(nt["stage"], "review")

    def test_ready_roles(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, _ = call(_cli_mod.cmd_ready_roles)
        self.assertIn("agent", out.split())


class TestDoneBlock(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_done_closes_and_advances(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, b, "done")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip())
        self.assertEqual(self.store.get_node(b).state, "done")

    def test_done_unknown_outcome_errors_without_closing(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_done, b, "banana")
        self.assertEqual(rc, 1)
        self.assertEqual(self.store.get_node(b).state, State.QUEUED)

    def test_done_on_a_fileless_terminal_closes_it(self):
        write_workflow(
            self.root,
            {"scope-and-code": {"model": "sonnet", "step": "scope-and-code",
                                 "routes": {"too-big": "review-scope"}}},
            name="small-change",
        )
        item = self.store.create_item(
            "st", "a description", workflow="lightcycle/small-change@%s" % _SHA)
        sac = self.store.create_step(stage="scope-and-code", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, sac, "too-big")
        self.assertEqual(rc, 0, err)
        rs = out.strip()
        rc2, out2, err2 = call(_cli_mod.cmd_done, rs, "rescoped")
        self.assertEqual(rc2, 0, err2)
        node = self.store.get_node(rs)
        self.assertEqual(node.state, "done")
        self.assertEqual(node.outcome, "rescoped")

    def test_block_writes_metadata_and_routes_human(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(
            _cli_mod.cmd_set, b, "--state", "waiting",
            "--needs", "confirm aud", "--reason", "audit was inconclusive",
        )
        self.assertEqual(rc, 0, err)
        step = self.store.get_step(b)
        self.assertEqual(step.park.needs, "confirm aud")
        self.assertEqual(step.park.reason, "audit was inconclusive")
        self.assertEqual(step.role, "human")

    def test_block_clears_assignee_and_surfaces_in_inbox(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        self.store.claim_ready("agent")
        rc, out, err = call(
            _cli_mod.cmd_set, b, "--state", "waiting", "--needs", "rebase first",
            "--reason", "conflicts on rebase",
        )
        self.assertEqual(rc, 0, err)
        self.assertIsNone(self.store.get_node(b).claimed_by)
        rc2, inbox_out, _ = call(_cli_mod.cmd_inbox)
        self.assertIn(b, inbox_out)

    def test_done_note_forwards_to_next_task(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, b, "done", "--note", "fix the coverage")
        self.assertEqual(rc, 0, err)
        new = out.strip()
        self.assertTrue(new)
        self.assertEqual(self.store.get_node(b).report, "fix the coverage")
        self.assertIsNone(self.store.get_node(new).notes)
        rc2, shown_out, _ = call(_cli_mod.cmd_show, new)
        shown = json.loads(shown_out)
        self.assertIn("from build (done):", shown.get("notes") or "")
        self.assertIn("fix the coverage", shown.get("notes") or "")

    def test_done_without_note_unchanged(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, b, "done")
        self.assertEqual(rc, 0, err)
        new = out.strip()
        self.assertTrue(new)
        self.assertNotIn("from build", self.store.get_node(new).notes or "")

    def test_done_note_accepts_unquoted_multiword(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, b, "done", "--note", "fix", "the", "flaky", "test")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(b).report, "fix the flaky test")


class TestSweep(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)
        (Path(self.root) / "logs").mkdir(exist_ok=True)

    def test_sweep_releases_orphaned_claim(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        self.store.claim_ready("agent")
        rc, out, err = call(_cli_mod.cmd_sweep)
        self.assertEqual(rc, 0, err)
        step = self.store.get_node(b)
        self.assertEqual(step.state, State.QUEUED)
        self.assertIsNone(step.claimed_by)


class TestWorkersAdapterEffects(unittest.TestCase):
    def test_pid_alive_and_kill_hit_a_real_process_never_the_test(self):
        from lightcycle.adapters import workers as workers_adapter

        alive = subprocess.Popen(["sleep", "300"])
        self.addCleanup(lambda: alive.poll() is None and alive.kill())
        done = subprocess.Popen(["true"])
        done.wait()

        self.assertTrue(workers_adapter.pid_alive(alive.pid))
        self.assertFalse(workers_adapter.pid_alive(done.pid))

        workers_adapter.kill(alive.pid)
        alive.wait(timeout=5)
        self.assertIsNotNone(alive.poll())

    def _await_zombie(self, proc):
        from lightcycle.adapters import workers as workers_adapter

        deadline = time.time() + 5
        state = ""
        while time.time() < deadline:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(proc.pid)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ).stdout.decode().strip()
            if state.startswith("Z"):
                break
            time.sleep(0.01)
        self.assertTrue(state.startswith("Z"), "child never became a zombie")
        self.assertTrue(workers_adapter.pid_alive(proc.pid))

    def setUp(self):
        from lightcycle.adapters import workers as workers_adapter

        workers_adapter._TRACKED_CHILDREN.clear()
        self.addCleanup(workers_adapter._TRACKED_CHILDREN.clear)

    def test_reap_children_clears_a_zombie_left_by_an_unwaited_child(self):
        from lightcycle.adapters import workers as workers_adapter

        sacrifice = subprocess.Popen(["true"])
        workers_adapter.track_child(sacrifice)
        self._await_zombie(sacrifice)

        workers_adapter.reap_children()

        self.assertFalse(workers_adapter.pid_alive(sacrifice.pid))
        self.assertEqual(sacrifice.returncode, 0)

    def test_reap_children_leaves_an_untracked_childs_exit_status_alone(self):
        from lightcycle.adapters import workers as workers_adapter

        foreign = subprocess.Popen(["sh", "-c", "exit 3"])
        self._await_zombie(foreign)

        workers_adapter.reap_children()

        self.assertEqual(foreign.wait(timeout=5), 3)

    def test_reap_children_reaps_the_tracked_child_and_spares_the_untracked_one(self):
        from lightcycle.adapters import workers as workers_adapter

        tracked = subprocess.Popen(["true"])
        foreign = subprocess.Popen(["sh", "-c", "exit 3"])
        workers_adapter.track_child(tracked)
        self._await_zombie(tracked)
        self._await_zombie(foreign)

        workers_adapter.reap_children()

        self.assertFalse(workers_adapter.pid_alive(tracked.pid))
        self.assertEqual(foreign.wait(timeout=5), 3)


class TestSpawn(unittest.TestCase):
    def setUp(self):
        self.root = new_store()
        (Path(self.root) / "logs").mkdir(exist_ok=True)
        _steps_dir(self.root).mkdir(parents=True, exist_ok=True)
        for r in ("coder", "reviewer", "pr-watcher"):
            (_steps_dir(self.root) / ("%s.md" % r)).write_text(
                "---\nmodel: sonnet\n---\nstub %s" % r
            )
        _write_origin(self.root)
        os.environ["LC_CONFIG"] = write_config(projects=self.root, specs=self.root)
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def test_spawn_records_worker_log_and_lists_in_ps(self):
        env = dict(os.environ, LC_HOME=self.root, LC_SPAWN_CMD="echo started >> {log}")
        r = subprocess.run(
            [sys.executable, LC, "spawn", "agent"], capture_output=True, text=True, env=env
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        workers = json.loads((Path(self.root) / "logs" / "workers.json").read_text())
        self.assertEqual(len(workers), 1)
        self.assertEqual(workers[0]["role"], "agent")
        self.assertTrue(os.path.exists(workers[0]["log"]))
        r = subprocess.run(
            [sys.executable, LC, "ps", "--all", "--json"], capture_output=True, text=True, env=env
        )
        self.assertEqual(json.loads(r.stdout)[0]["role"], "agent")


class TestPs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = new_store()
        (Path(cls.root) / "logs").mkdir(exist_ok=True)

    def _write_workers(self, workers):
        (Path(self.root) / "logs" / "workers.json").write_text(json.dumps(workers))

    def _run_ps(self, *args):
        env = dict(os.environ, LC_HOME=self.root)
        return subprocess.run(
            [sys.executable, LC, "ps", *args, "--json"], capture_output=True, text=True, env=env
        )

    def test_default_shows_only_alive_workers(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self._write_workers(
            [
                {
                    "spawnid": "A",
                    "role": "coder",
                    "pid": os.getpid(),
                    "pid_started": process_start_time(os.getpid()),
                    "log": "x",
                    "step": "t1",
                },
                {"spawnid": "B", "role": "reviewer", "pid": dead.pid, "log": "y", "step": "t2"},
            ]
        )
        r = self._run_ps()
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["role"], "coder")

    def test_all_shows_alive_and_dead_workers(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self._write_workers(
            [
                {"spawnid": "A", "role": "coder", "pid": os.getpid(), "log": "x", "step": "t1"},
                {"spawnid": "B", "role": "reviewer", "pid": dead.pid, "log": "y", "step": "t2"},
            ]
        )
        r = self._run_ps("--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertEqual(len(rows), 2)
        self.assertEqual({w["role"] for w in rows}, {"coder", "reviewer"})

    def test_corrupt_registry_exits_one_with_a_clean_message(self):
        (Path(self.root) / "logs" / "workers.json").write_text("{not valid json")
        r = self._run_ps()
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("warning: could not read worker registry", r.stderr)
        self.assertLessEqual(len(r.stderr.strip().splitlines()), 2)


class TestRun(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        for d in ("logs", "flows"):
            (Path(self.root) / d).mkdir(exist_ok=True)
        _steps_dir(self.root).mkdir(parents=True, exist_ok=True)
        (Path(self.root) / "store.db").touch()
        for r in ("coder", "reviewer", "pr-watcher"):
            (_steps_dir(self.root) / ("%s.md" % r)).write_text(
                "---\nmodel: sonnet\nstep: %s\n---\nstub %s" % (_AGENT_SPECS[r][1], r)
            )
        write_workflow_from_steps(self.root)
        os.environ["LC_HOME"] = self.root
        os.environ["LC_SPAWN_CMD"] = "echo x >> {log}"
        os.environ["LC_CONFIG"] = write_config(projects=self.root, specs=self.root)
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.pop("LC_SPAWN_CMD", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def _run_once(self):
        return call(_cli_mod.cmd_start, "--once")

    def _workers(self):
        return json.loads((Path(self.root) / "logs" / "workers.json").read_text())

    def _preset_worker(self, **w):
        (Path(self.root) / "logs" / "workers.json").write_text(json.dumps([w]))

    def _run_log(self):
        return (Path(self.root) / "logs" / "run.log").read_text()

    def test_run_once_spawns_for_ready_role(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertTrue(any(w["role"] == "agent" for w in self._workers()))
        self.assertTrue((Path(self.root) / "logs" / "run.log").exists())
        run_log = self._run_log()
        self.assertIn("state", run_log)
        self.assertIn("active=", run_log)
        self.assertIn("ready=", run_log)
        self.assertIn("inflight=", run_log)

    def test_queue_lists_ready(self):
        c = create_owned_step(self.store, "build: y", stage="build", role="agent")
        rc, out, _ = call(_cli_mod.cmd_queue, "5")
        self.assertIn(c, out)

    def test_run_skips_role_with_inflight_worker(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        prior = create_owned_step(self.store, "audit: prior", stage="material-audit", role="agent")
        self.store.complete_node(prior, "done")
        self._preset_worker(
            spawnid="boot",
            role="agent",
            pid=os.getpid(),
            pid_started=process_start_time(os.getpid()),
            log="x",
            step=None,
            started=time.time(),
        )
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self._workers()), 1)
        self.assertIn("reason=ready-role-already-inflight", self._run_log())

    def test_run_pool_fills_up_to_max_agents(self):
        for i in range(7):
            create_owned_step(self.store, "build: %d" % i, stage="build", role="agent")
        for i in range(3):
            create_owned_step(self.store, "review: %d" % i, stage="review", role="agent")
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LC_MAX_AGENTS", None)
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self._workers()), 5)

    def test_run_pool_respects_max_agents_env(self):
        for i in range(5):
            create_owned_step(self.store, "build: %d" % i, stage="build", role="agent")
        os.environ["LC_MAX_AGENTS"] = "2"
        self.addCleanup(lambda: os.environ.pop("LC_MAX_AGENTS", None))
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self._workers()), 2)

    def _breaker_state(self):
        return json.loads((Path(self.root) / "logs" / "breaker.json").read_text())

    def test_run_opens_breaker_on_a_rejected_rate_limit_event_and_stops_spawning(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        log_path = Path(self.root) / "logs" / "worker-agent-dead.log"
        log_path.write_text(
            '{"type":"rate_limit_event","rate_limit_info":'
            '{"status":"rejected","resetsAt":9999999999}}\n'
        )
        dead = subprocess.Popen(["true"])
        dead.wait()
        self._preset_worker(
            spawnid="dead", role="agent", pid=dead.pid, log=str(log_path), step=None, started=0
        )
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            self._breaker_state(), {"open": True, "reset_at": 9999999999, "trips": 1}
        )
        self.assertEqual(len(self._workers()), 1)

    def test_run_pool_wide_spin_guard_trips_and_parks_both_never_claimed_steps(self):
        step1 = create_owned_step(self.store, "build: a", stage="build", role="agent")
        step2 = create_owned_step(self.store, "build: b", stage="build", role="agent")
        no_work_text = (
            "session started\n"
            "Failed to authenticate: OAuth session expired and could not be refreshed\n"
            "error: api_error\n"
        )
        for i in range(3):
            log1 = Path(self.root) / "logs" / ("dead-a-%d.log" % i)
            log2 = Path(self.root) / "logs" / ("dead-b-%d.log" % i)
            log1.write_text(no_work_text)
            log2.write_text(no_work_text)
            dead1 = subprocess.Popen(["true"])
            dead1.wait()
            dead2 = subprocess.Popen(["true"])
            dead2.wait()
            (Path(self.root) / "logs" / "workers.json").write_text(
                json.dumps(
                    [
                        {
                            "spawnid": "dead-a-%d" % i, "pid": dead1.pid, "step": step1,
                            "log": str(log1), "started": 0,
                        },
                        {
                            "spawnid": "dead-b-%d" % i, "pid": dead2.pid, "step": step2,
                            "log": str(log2), "started": 0,
                        },
                    ]
                )
            )
            rc, _, err = self._run_once()
            self.assertEqual(rc, 0, err)
        self.assertIn("opened - workers died with no observed work", self._run_log())
        spin_state = json.loads((Path(self.root) / "logs" / "spin.json").read_text())
        self.assertTrue(spin_state["pool"]["tripped"])
        parked = [
            n for n in (self.store.get_node(step1), self.store.get_node(step2))
            if n.role == "human"
        ]
        self.assertEqual(len(parked), 2)

    def test_run_spawns_nothing_while_breaker_open_pre_reset(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        (Path(self.root) / "logs" / "workers.json").write_text("[]")
        (Path(self.root) / "logs" / "breaker.json").write_text(
            json.dumps({"open": True, "reset_at": time.time() + 9999})
        )
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._workers(), [])
        self.assertIn("reason=breaker-open", self._run_log())

    def test_run_no_free_slots_logs_reason(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        create_owned_step(self.store, "review: t", stage="review", role="agent")
        claimed = self.store.claim_ready("agent", "boot")
        self._preset_worker(
            spawnid="boot",
            role="agent",
            pid=os.getpid(),
            pid_started=process_start_time(os.getpid()),
            log="x",
            step=claimed.id,
            started=time.time(),
        )
        os.environ["LC_MAX_AGENTS"] = "1"
        self.addCleanup(lambda: os.environ.pop("LC_MAX_AGENTS", None))
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        self.assertIn("reason=no-free-slots", self._run_log())

    def test_run_once_tick_exception_is_logged_and_reraised(self):
        with patch.object(TickUseCase, "execute", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                _cli_mod.cmd_start(["--once"])
        run_log = self._run_log()
        self.assertIn("tick raised", run_log)
        self.assertIn("RuntimeError: boom", run_log)
        self.assertIsNone(_lock_mod.holder_pid(self.root))

    def test_detach_spawns_the_pool_and_reports_the_pid(self):
        spawned = []

        class RecordingSpawner:
            def spawn_worker(self, role):
                raise AssertionError("--detach must not spawn a worker")

            def spawn_pool(self):
                spawned.append(True)
                return 31337

        _cli_mod._container.spawner = RecordingSpawner()
        rc, out, err = call(_cli_mod.cmd_start, "--detach")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(spawned), 1)
        self.assertIn("31337", out)
        self.assertIn("run.log", out)
        self.assertFalse((Path(self.root) / ".lc-run.pid").exists())

    def test_detach_refuses_when_a_pool_is_already_running(self):
        (Path(self.root) / ".lc-run.pid").write_text(str(os.getpid()))

        class RefusingSpawner:
            def spawn_worker(self, role):
                raise AssertionError("no worker")

            def spawn_pool(self):
                raise AssertionError("--detach must not spawn a second pool")

        _cli_mod._container.spawner = RefusingSpawner()
        rc, _, err = call(_cli_mod.cmd_start, "--detach")
        self.assertEqual(rc, 1)
        self.assertIn("already running", err)
        self.assertIn(str(os.getpid()), err)

    def test_detach_refuses_to_combine_with_once(self):
        rc, _, err = call(_cli_mod.cmd_start, "--detach", "--once")
        self.assertEqual(rc, 1)
        self.assertIn("--detach", err)

    def test_stop_signals_the_running_pool_and_reports_the_pid(self):
        (Path(self.root) / ".lc-run.pid").write_text(str(os.getpid()))
        killed = []

        class RecordingWorkers:
            def kill(self, pid):
                killed.append(pid)

        _cli_mod._container.workers = RecordingWorkers()
        rc, out, err = call(_cli_mod.cmd_stop)
        self.assertEqual(rc, 0, err)
        self.assertEqual(killed, [os.getpid()])
        self.assertIn(str(os.getpid()), out)

    def test_stop_says_no_pool_running_when_none_is(self):
        class RefusingWorkers:
            def kill(self, pid):
                raise AssertionError("nothing to signal")

        _cli_mod._container.workers = RefusingWorkers()
        rc, _, err = call(_cli_mod.cmd_stop)
        self.assertEqual(rc, 1)
        self.assertIn("no pool running", err)

    def test_lc_logs_run_returns_content_after_a_tick(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        rc, out, err = call(_cli_mod.cmd_logs, "run")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip())

    def test_run_once_builds_exactly_one_flow_service_and_worktree_service(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        flow_calls = []
        worktree_calls = []
        orig_make_flow = _context_mod.make_flow_service
        orig_make_worktrees = _container_mod.make_worktrees

        def _flow_spy(*a, **kw):
            svc = orig_make_flow(*a, **kw)
            flow_calls.append(svc)
            return svc

        def _worktrees_spy(*a, **kw):
            svc = orig_make_worktrees(*a, **kw)
            worktree_calls.append((svc, a[4]))
            return svc

        with patch.object(_context_mod, "make_flow_service", side_effect=_flow_spy), \
                patch.object(_container_mod, "make_worktrees", side_effect=_worktrees_spy):
            rc, _, err = self._run_once()

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(flow_calls), 1)
        self.assertEqual(len(worktree_calls), 1)
        self.assertIs(worktree_calls[0][1], flow_calls[0])

    def test_run_loop_first_tick_does_not_replay_old_hook_completions(self):
        (_steps_dir(self.root) / "auditor.md").write_text(
            "---\nmodel: sonnet\nstep: audit\non_theme_close: true\n---\nstub auditor"
        )
        tid = create_owned_step(self.store, "audit: theme", stage="audit", role="agent")
        self.store.complete_node(tid, "done")
        self.store._records[tid]["closed_at"] = "2020-01-01T00:00:00"
        with patch("time.sleep", side_effect=KeyboardInterrupt):
            rc, out, err = call(_cli_mod.cmd_start)
        self.assertEqual(rc, 0, err)
        self.assertNotIn(tid, out)

    def test_a_node_closing_during_a_failed_tick_still_gets_its_hook_fired_later(self):
        from lightcycle.application.pool.hook_completions import _iso

        (_steps_dir(self.root) / "auditor.md").write_text(
            "---\nmodel: sonnet\nstep: audit\non_theme_close: true\n---\nstub auditor"
        )
        write_workflow_from_steps(self.root)
        tid = create_owned_step(self.store, "audit: theme", stage="audit", role="agent")

        orig_run_tick = _cli_mod._run_tick
        calls = {"n": 0}

        def flaky_run_tick(tick, fs, tick_input, now):
            calls["n"] += 1
            if calls["n"] == 1:
                self.store.complete_node(tid, "done")
                self.store._records[tid]["closed_at"] = _iso(now)
                raise RuntimeError("boom")
            return orig_run_tick(tick, fs, tick_input, now)

        def sleep_until_second_tick(seconds):
            if calls["n"] >= 2:
                raise KeyboardInterrupt

        with patch.object(_cli_mod, "_run_tick", side_effect=flaky_run_tick), \
                patch("time.sleep", side_effect=sleep_until_second_tick):
            rc, out, err = call(_cli_mod.cmd_start)

        self.assertEqual(rc, 0, err)
        self.assertEqual(calls["n"], 2)
        self.assertIn(tid, out)

    def test_start_restores_sigint_and_sigterm_after_shutting_down(self):
        before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        try:
            with patch("time.sleep", side_effect=KeyboardInterrupt):
                rc, out, err = call(_cli_mod.cmd_start)
            after = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        finally:
            signal.signal(signal.SIGINT, before[0])
            signal.signal(signal.SIGTERM, before[1])
        self.assertEqual(rc, 0, err)
        self.assertEqual(after, before)

    def test_a_child_spawned_after_start_shuts_down_still_dies_on_sigterm(self):
        before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        child = None
        try:
            with patch("time.sleep", side_effect=KeyboardInterrupt):
                call(_cli_mod.cmd_start)
            child = subprocess.Popen(["sleep", "300"])
            child.terminate()
            returncode = child.wait(timeout=10)
        finally:
            signal.signal(signal.SIGINT, before[0])
            signal.signal(signal.SIGTERM, before[1])
            if child is not None and child.poll() is None:
                child.kill()
                child.wait()
        self.assertEqual(returncode, -signal.SIGTERM)


class TestRunSingletonLock(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        for d in ("logs", "flows"):
            (Path(self.root) / d).mkdir(exist_ok=True)
        _steps_dir(self.root).mkdir(parents=True, exist_ok=True)
        (Path(self.root) / "store.db").touch()
        for r in ("coder", "reviewer", "pr-watcher"):
            (_steps_dir(self.root) / ("%s.md" % r)).write_text(
                "---\nmodel: sonnet\nstep: %s\n---\nstub %s" % (_AGENT_SPECS[r][1], r)
            )
        write_workflow_from_steps(self.root)
        os.environ["LC_HOME"] = self.root
        os.environ["LC_SPAWN_CMD"] = "echo x >> {log}"
        os.environ["LC_CONFIG"] = write_config(projects=self.root, specs=self.root)
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.pop("LC_SPAWN_CMD", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def _run_once(self):
        return call(_cli_mod.cmd_start, "--once")

    def _lock_path(self):
        return Path(self.root) / ".lc-run.pid"

    def _hold_the_lock(self):
        acquired, pid, fd = _lock_mod.acquire(self.root)
        self.assertTrue(acquired)
        self.addCleanup(lambda: _lock_mod.release(self.root, fd))
        return pid

    def test_second_start_refused_while_holder_alive(self):
        pid = self._hold_the_lock()
        rc, _, err = self._run_once()
        self.assertNotEqual(rc, 0)
        self.assertIn("already running, pid %d" % pid, err)

    def test_start_succeeds_after_holder_releases(self):
        rc1, _, err1 = self._run_once()
        self.assertEqual(rc1, 0, err1)
        self.assertIsNone(_lock_mod.holder_pid(self.root))
        rc2, _, err2 = self._run_once()
        self.assertEqual(rc2, 0, err2)

    def test_stale_lock_reclaimed_not_treated_as_live_holder(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self._lock_path().write_text(str(dead.pid))
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, _, err = self._run_once()
        self.assertEqual(rc, 0, err)
        workers = json.loads((Path(self.root) / "logs" / "workers.json").read_text())
        self.assertTrue(any(w["role"] == "agent" for w in workers))

    def test_clean_exit_releases_lock(self):
        self._run_once()
        self.assertIsNone(_lock_mod.holder_pid(self.root))
        acquired, _, fd = _lock_mod.acquire(self.root)
        _lock_mod.release(self.root, fd)
        self.assertTrue(acquired, "the lock was not free after a clean exit")


class TestAdd(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_new_item_is_an_untethered_todo(self):
        self.store.add_project("acme/app", shortcode="APP", local_path=self.root)
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--project", "app", "--description", "a description")
        self.assertEqual(rc, 0, err)
        new = out.strip()
        self.assertTrue(new)
        rc2, out2, _ = call(_cli_mod.cmd_show, new)
        t = json.loads(out2)
        self.assertIn("description", t)
        self.assertEqual(t["state"], "backlogged")
        self.assertEqual(t["title"], "look at X later")

    def test_new_item_with_repo_attaches_repo_artifact(self):
        self.store.add_project("acme/lightcycle", shortcode="LC")
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--repo", "lightcycle", "--description", "a description")
        self.assertEqual(rc, 0, err)
        new = out.strip()
        self.assertEqual(self.store.get_item(new).repo, "lightcycle")

    def test_new_item_with_unregistered_project_refuses_and_creates_nothing(self):
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--project", "ghost/repo", "--description", "a description")
        self.assertEqual(rc, 1)
        self.assertIn("ghost/repo", err)
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_with_ambiguous_project_refuses_and_creates_nothing(self):
        self.store.add_project("acme/app", shortcode="ACME", local_path=self.root)
        self.store.add_project("other/app", shortcode="OTHER")
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--project", "app", "--description", "a description")
        self.assertEqual(rc, 1)
        self.assertIn("app", err)
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_with_shortcodeless_project_refuses_and_creates_nothing(self):
        self.store.add_project("acme/ghost", local_path="/x")
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--project", "acme/ghost", "--description", "a description")
        self.assertEqual(rc, 1)
        self.assertIn("acme/ghost", err)
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_refuses_a_parent_and_creates_nothing(self):
        self.store.add_project("acme/app", shortcode="APP", local_path=self.root)
        owner = call(_cli_mod.cmd_new, "item", "an owning item", "--project", "app", "--description", "a description")[1].strip()
        before = self.store.all_nodes()
        rc, out, err = call(_cli_mod.cmd_new, "item", "a nested item", "--parent", owner, "--description", "a description")
        self.assertEqual(rc, 2)
        self.assertIn("top-level", err)
        self.assertEqual(self.store.all_nodes(), before)

    def test_new_item_with_neither_project_nor_repo_refuses_naming_both_fixes(self):
        rc, out, err = call(_cli_mod.cmd_new, "item", "look at X later", "--description", "a description")
        self.assertEqual(rc, 1)
        self.assertIn("--project", err)
        self.assertIn("lc project add <repo> --shortcode <PREFIX>", err)
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_with_registered_repo_and_no_project_derives_project_and_no_warning(self):
        self.store.add_project("kenmclennan/lightcycle", shortcode="LC")
        rc, out, err = call(
            _cli_mod.cmd_new, "item", "look at X later",
            "--repo", "kenmclennan/lightcycle", "--description", "a description",
        )
        self.assertEqual(rc, 0, err)
        new = out.strip()
        rc2, out2, _ = call(_cli_mod.cmd_show, new)
        t = json.loads(out2)
        self.assertEqual(t["project"], "lightcycle")
        self.assertEqual(err, "")

    def test_new_item_with_unregistered_repo_and_no_project_refuses_naming_repo_and_both_fixes(self):
        rc, out, err = call(
            _cli_mod.cmd_new, "item", "look at X later",
            "--repo", "ghost/repo", "--description", "a description",
        )
        self.assertEqual(rc, 1)
        self.assertIn("ghost/repo", err)
        self.assertIn("lc project add ghost/repo --shortcode <PREFIX>", err)
        self.assertIn("--project", err)
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_with_repo_registered_without_a_shortcode_gives_the_project_flags_refusal(self):
        self.store.add_project("acme/ghost", local_path="/x")
        by_repo = call(
            _cli_mod.cmd_new, "item", "look at X later", "--repo", "acme/ghost",
            "--description", "a description",
        )
        by_project = call(
            _cli_mod.cmd_new, "item", "look at X later", "--project", "acme/ghost",
            "--description", "a description",
        )
        self.assertEqual(by_repo[0], 1)
        self.assertIn("registered but has no shortcode", by_repo[2])
        self.assertEqual(by_repo[2], by_project[2])
        self.assertEqual(self.store.all_nodes(), [])

    def test_new_item_with_ambiguous_repo_refuses_with_the_registry_ambiguity(self):
        self.store.add_project("acme/app", shortcode="ACME", local_path=self.root)
        self.store.add_project("other/app", shortcode="OTHER")
        rc, out, err = call(
            _cli_mod.cmd_new, "item", "look at X later", "--repo", "app",
            "--description", "a description",
        )
        self.assertEqual(rc, 1)
        self.assertIn("ambiguous", err)
        self.assertEqual(self.store.all_nodes(), [])


def _git_repo_with(files, path=None):
    path = path or tempfile.mkdtemp()
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", path], check=True)
    for rel, text in files.items():
        full = os.path.join(path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    subprocess.run(
        ["git", "-C", path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"],
        check=True,
    )
    return path


class TestProjectScanCli(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_scan_lists_a_found_repo_and_json_round_trips(self):
        tree = tempfile.mkdtemp()
        repo = os.path.join(tree, "found")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(
            ["git", "-C", repo, "remote", "add", "origin", "git@github.com:acme/found.git"],
            check=True,
        )

        rc, out, err = call(_cli_mod.cmd_project, "scan", tree)
        self.assertEqual(rc, 0, err)
        self.assertIn("acme/found", out)

        rc2, out2, err2 = call(_cli_mod.cmd_project, "scan", tree, "--json")
        self.assertEqual(rc2, 0, err2)
        data = json.loads(out2)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["identity"], "acme/found")
        self.assertEqual(data[0]["status"], "new")

    def test_scan_reports_an_unreadable_repo_on_its_own_line(self):
        tree = tempfile.mkdtemp()
        broken = os.path.join(tree, "broken")
        os.makedirs(os.path.join(broken, ".git"))

        rc, out, err = call(_cli_mod.cmd_project, "scan", tree)
        self.assertEqual(rc, 0, err)
        self.assertIn("unreadable\t%s" % broken, out)
        self.assertNotIn("new\t", out)

    def test_scan_without_a_guidance_repo_says_there_are_no_suggestions(self):
        rc, out, err = call(_cli_mod.cmd_project, "scan", tempfile.mkdtemp())
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "no facet suggestions: no guidance repo is registered")

    def test_scan_prints_and_dumps_the_suggested_facet_for_a_matching_repo(self):
        guide = _git_repo_with({
            "languages/python.md": "---\ndetected-by: [pyproject.toml]\n---\nx\n",
            "languages/markdown.md": "---\ndetected-by: [*.md]\n---\nx\n",
            "patterns/hexagonal.md": "---\ntitle: h\n---\nx\n",
        })
        self.store.add_project(GUIDANCE_WORKSPACE, local_path=guide)
        tree = tempfile.mkdtemp()
        repo = os.path.join(tree, "found")
        _git_repo_with({"pyproject.toml": "x\n"}, repo)
        subprocess.run(
            ["git", "-C", repo, "remote", "add", "origin", "git@github.com:acme/found.git"],
            check=True,
        )

        rc, out, err = call(_cli_mod.cmd_project, "scan", tree)
        self.assertEqual(rc, 0, err)
        self.assertIn("  facet\tpython\tpyproject.toml", out)
        self.assertNotIn("markdown", out)
        self.assertNotIn("hexagonal", out)
        self.assertNotIn("no facet suggestions", out)

        rc2, out2, err2 = call(_cli_mod.cmd_project, "scan", tree, "--json")
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(
            json.loads(out2)[0]["suggested_facets"],
            [{"facet": "python", "file": "pyproject.toml"}],
        )


class TestArtifacts(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))

    def test_add_and_read_artifacts_append(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        self.store.add_artifact(sid, "spec", "specs/X.md")
        self.store.add_artifact(sid, "pr", "https://gh/9", "PR 9")
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 2)
        self.assertEqual(arts[0].type, "spec")
        self.assertEqual(arts[1].type, "pr")
        self.assertEqual(arts[1].label, "PR 9")


class TestCompositionRoot(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))

    def test_cmd_status_in_process_with_injected_store(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ret = _cli_mod.cmd_status(["--json"])
        self.assertEqual(ret, 0)
        s = json.loads(buf.getvalue())
        self.assertIn("inbox", s)

    def test_store_is_replaced_and_restored(self):
        self.assertIs(_cli_mod._container.store, self.store)
        _cli_mod.set_container(self._orig)
        self.assertIs(_cli_mod._container, self._orig)
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))


class TestLink(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_link_appends_artifact(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "design", "https://gh/9", "--label", "PR 9")
        self.assertEqual(rc, 0, err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(arts[0].type, "design")
        self.assertEqual(arts[0].value, "https://gh/9")
        self.assertEqual(arts[0].label, "PR 9")

    def test_attach_internal_and_kind_flags_round_trip(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(
            _cli_mod.cmd_attach, sid, "design", "https://gh/9", "--internal", "--kind", "sometext"
        )
        self.assertEqual(rc, 0, err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(arts[0].kind, "sometext")
        self.assertTrue(arts[0].internal)

    def test_attach_replace_replaces_same_type(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "spec", "specs/old.md")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "spec", "specs/new.md", "--replace")
        self.assertEqual(rc, 0, err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/new.md")

    def test_attach_plain_second_spec_fails_naming_item_and_type(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "spec", "specs/old.md")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "spec", "specs/new.md")
        self.assertEqual(rc, 1)
        self.assertIn(sid, err)
        self.assertIn("spec", err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/old.md")

    def test_attach_plain_second_brief_fails(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "brief", "first text")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "brief", "second text")
        self.assertEqual(rc, 1)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "first text")

    def test_attach_second_artifact_with_different_label_succeeds(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "design", "http://x/1", "--label", "PR 1")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "design", "http://x/2", "--label", "PR 2")
        self.assertEqual(rc, 0, err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 2)

    def test_attach_file_reads_file_content_into_artifact_value(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        f = Path(self.root) / "brief-draft.md"
        f.write_text("the brief's literal text")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "brief", "--file", str(f))
        self.assertEqual(rc, 0, err)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(arts[0].type, "brief")
        self.assertEqual(arts[0].value, "the brief's literal text")

    def test_attach_spec_with_worktrees_segment_fails(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        value = "/home/u/specs/.worktrees/LC-1-spec/widget/LC-1.md"
        rc, out, err = call(_cli_mod.cmd_attach, sid, "spec", value)
        self.assertEqual(rc, 1)
        self.assertIn(value, err)
        self.assertEqual(self.store.item_artifacts(sid), [])

    def test_attach_spec_with_mismatched_repo_directory_fails(self):
        self.store.add_project("acme/widget", local_path=tempfile.mkdtemp())
        self.store.add_project("acme/other", local_path=tempfile.mkdtemp())
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "repo", "widget")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "spec", "other/LC-1.md")
        self.assertEqual(rc, 1)
        self.assertIn("other", err)
        self.assertIn("acme/widget", err)
        self.assertEqual(self.store.get_item(sid).repo, "widget")

    def test_attach_without_value_or_file_fails(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "brief")
        self.assertEqual(rc, 2)

    def test_attach_file_missing_path_fails_loudly(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(
            _cli_mod.cmd_attach, sid, "brief", "--file", str(Path(self.root) / "nope.md")
        )
        self.assertEqual(rc, 1)
        self.assertIn("nope.md", err)

    def test_attach_empty_value_is_refused(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "design", "")
        self.assertEqual(rc, 1)
        self.assertEqual(self.store.item_artifacts(sid), [])

    def test_attach_replace_empty_value_does_not_wipe_existing_artifact(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "spec", "specs/old.md")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "spec", "", "--replace")
        self.assertEqual(rc, 1)
        arts = self.store.item_artifacts(sid)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].value, "specs/old.md")

    def test_attach_repo_empty_value_is_refused(self):
        self.store.add_project("acme/widget", local_path=tempfile.mkdtemp())
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, sid, "repo", "widget")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "repo", "")
        self.assertEqual(rc, 1)
        self.assertEqual(self.store.get_item(sid).repo, "widget")

    def test_attach_file_empty_file_is_refused_with_a_distinct_message(self):
        sid = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        f = Path(self.root) / "empty-brief.md"
        f.write_text("")
        rc, out, err = call(_cli_mod.cmd_attach, sid, "brief", "--file", str(f))
        self.assertEqual(rc, 1)
        self.assertIn(str(f), err)
        self.assertEqual(self.store.item_artifacts(sid), [])


class TestModelV2(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_task_exposes_type_parent_and_parent_artifacts(self):
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        self.store.update_metadata(item, {"artifacts": [{"type": "spec", "value": "specs/X.md"}]})
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, _ = call(_cli_mod.cmd_show, step)
        v = json.loads(out)
        self.assertIn("item", v)
        self.assertEqual(v["item"], item)
        self.assertEqual(v["item_artifacts"][0]["value"], "specs/X.md")

    def test_an_item_exposes_its_own_artifacts(self):
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        self.store.update_metadata(item, {"artifacts": [{"type": "spec", "value": "specs/X.md"}]})
        rc, out, _ = call(_cli_mod.cmd_show, item)
        v = json.loads(out)
        self.assertIn("description", v)
        self.assertIsNone(v.get("item"))
        self.assertEqual([a["value"] for a in v["artifacts"]], ["specs/X.md"])
        self.assertNotIn("item_artifacts", v)


class TestItemBacklogLink(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_new_item_links_backlog(self):
        rc, out, _ = call(_cli_mod.cmd_new, "item", "--project", "app", "a backlog item", "--description", "a description")
        backlog = out.strip()
        rc2, out2, err2 = call(_cli_mod.cmd_new, "item", "--project", "app", "the work", "--backlog", backlog, "--description", "a description")
        self.assertEqual(rc2, 0, err2)
        tid = out2.strip()
        arts = self.store.item_artifacts(tid)
        self.assertEqual([(a.type, a.value) for a in arts], [("resolves", backlog)])

    def test_new_item_links_multiple_backlog_ids(self):
        rc, out, _ = call(_cli_mod.cmd_new, "item", "--project", "app", "a backlog item", "--description", "a description")
        b1 = out.strip()
        rc, out, _ = call(_cli_mod.cmd_new, "item", "--project", "app", "another backlog item", "--description", "a description")
        b2 = out.strip()
        rc2, out2, err2 = call(_cli_mod.cmd_new, "item", "--project", "app", "the work", "--backlog", b1, "--backlog", b2, "--description", "a description")
        self.assertEqual(rc2, 0, err2)
        tid = out2.strip()
        arts = self.store.item_artifacts(tid)
        self.assertEqual([(a.type, a.value) for a in arts], [("resolves", b1), ("resolves", b2)])

    def test_new_item_unknown_backlog_errors(self):
        rc, _, err = call(_cli_mod.cmd_new, "item", "--project", "app", "the work", "--backlog", "does-not-exist", "--description", "a description")
        self.assertNotEqual(rc, 0)
        self.assertIn("does-not-exist", err)

    def test_set_links_backlog(self):
        rc, out, _ = call(_cli_mod.cmd_new, "item", "--project", "app", "a backlog item", "--description", "a description")
        backlog = out.strip()
        rc, out, _ = call(_cli_mod.cmd_new, "item", "--project", "app", "the work", "--description", "a description")
        tid = out.strip()
        rc2, _, err2 = call(_cli_mod.cmd_set, tid, "--backlog", backlog)
        self.assertEqual(rc2, 0, err2)
        arts = self.store.item_artifacts(tid)
        self.assertEqual([(a.type, a.value) for a in arts], [("resolves", backlog)])


class TestFileItem(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_file_creates_story_with_spec_and_build_task(self):
        rc, out, err = call(_file_compat, "specs/HSS-435.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        sid = out.strip()
        self.assertTrue(sid)
        self.assertEqual(self.store.get_node(sid).type, "item")
        self.assertEqual(self.store.item_artifacts(sid)[0].value, "specs/HSS-435.md")
        kids = self.store.children(sid)
        self.assertEqual(len(kids), 1)
        rc2, out2, _ = call(_cli_mod.cmd_show, kids[0].id)
        self.assertEqual(json.loads(out2)["stage"], "build")

    def test_advance_parents_next_task_to_same_story(self):
        rc, out, _ = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        build = self.store.children(sid)[0].id
        self.store.complete_node(build, "done")
        rc2, out2, err2 = call(_cli_mod.cmd_advance, build, "done")
        new = out2.strip()
        rc3, out3, _ = call(_cli_mod.cmd_show, new)
        nt = json.loads(out3)
        self.assertEqual(nt["item"], sid)
        self.assertEqual(nt["stage"], "review")
        self.assertEqual(nt["item_artifacts"][0]["value"], "specs/X.md")


class TestNewStep(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def _active_item(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--workflow", "lightcycle/spec-driven", "--description", "a description")
        self.assertEqual(rc, 0, err)
        item = item.strip()
        rc, entry_step, err = call(_cli_mod.cmd_set, item, "--state", "active")
        self.assertEqual(rc, 0, err)
        self.store.complete_node(entry_step.strip(), "done")
        return item

    def test_missing_step_flag_refuses_and_creates_nothing(self):
        item = self._active_item()
        before = {c.id for c in self.store.children(item)}
        rc, out, err = call(_cli_mod.cmd_new, "step", "rework it", "--parent", item)
        self.assertNotEqual(rc, 0)
        self.assertIn("--step", err)
        after = {c.id for c in self.store.children(item)}
        self.assertEqual(after, before)

    def test_a_title_is_refused_and_creates_nothing(self):
        item = self._active_item()
        before = {c.id for c in self.store.children(item)}
        rc, out, err = call(
            _cli_mod.cmd_new, "step", "rework it", "--step", "build", "--parent", item)
        self.assertNotEqual(rc, 0)
        self.assertIn("title", err)
        after = {c.id for c in self.store.children(item)}
        self.assertEqual(after, before)

    def test_step_resolves_role_from_parents_pinned_workflow(self):
        item = self._active_item()
        rc, out, err = call(
            _cli_mod.cmd_new, "step", "", "--step", "build", "--parent", item)
        self.assertEqual(rc, 0, err)
        sid = out.strip()
        node = self.store.get_node(sid)
        self.assertEqual(node.stage, "build")
        self.assertEqual(node.role, "agent")
        self.assertEqual(node.item, item)
        claimed = self.store.claim_ready("agent")
        self.assertEqual(claimed.id, sid)

    def test_unknown_step_name_refuses_and_lists_owned_steps(self):
        item = self._active_item()
        before = {c.id for c in self.store.children(item)}
        rc, out, err = call(
            _cli_mod.cmd_new, "step", "rework it", "--step", "nope", "--parent", item)
        self.assertNotEqual(rc, 0)
        self.assertIn("nope", err)
        self.assertIn("build", err)
        after = {c.id for c in self.store.children(item)}
        self.assertEqual(after, before)

    def test_neither_parent_nor_workflow_refuses(self):
        rc, out, err = call(_cli_mod.cmd_new, "step", "rework it", "--step", "build")
        self.assertNotEqual(rc, 0)
        self.assertIn("--parent", err)

    def test_explicit_workflow_resolves_role_without_parent(self):
        rc, out, err = call(
            _cli_mod.cmd_new, "step", "rework it", "--step", "build",
            "--workflow", _DEFAULT_WORKFLOW)
        self.assertNotEqual(rc, 0)
        self.assertIn("--parent", err)

    def test_step_owned_by_human_is_created_not_refused(self):
        root = tempfile.mkdtemp()
        make_syncable_git_repo(root)
        cfg = write_config(projects=root, specs=root)
        wdir = _workflows_dir(root)
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "spec-driven.md").write_text("entry: build\n\nedges:\n  build  gate  approve\n")
        _write_origin(root)
        adir = _steps_dir(root)
        adir.mkdir(parents=True, exist_ok=True)
        (adir / "coder.md").write_text("---\nmodel: sonnet\nstep: build\n---\n# coder\nstub\n")
        (adir / "approve.md").write_text("---\nstep: approve\n---\n# approve\nstub\n")
        store = FakeStore()
        inject_container(self, store=store, home=root, config_path=cfg)
        item = store.create_item("an item", "a description", workflow=_DEFAULT_WORKFLOW)
        rc, out, err = call(
            _cli_mod.cmd_new, "step", "", "--step", "approve", "--parent", item)
        self.assertEqual(rc, 0, err)
        sid = out.strip()
        node = store.get_node(sid)
        self.assertEqual(node.stage, "approve")
        self.assertEqual(node.role, "human")


class TestFileBlockedBy(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_blocked_by_creates_dependency_on_first_task(self):
        gate = create_owned_step(self.store, "review-plan: foo", stage="review-plan", role="human")
        rc, out, err = call(
            _file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--blocked-by", gate
        )
        self.assertEqual(rc, 0, err)
        sid = out.strip()
        self.assertTrue(sid)
        node_id = self.store.children(sid)[0].id
        self.assertIn(gate, self.store._deps.get(node_id, set()))

    def test_blocked_task_not_claimable_until_gate_closes(self):
        gate = create_owned_step(self.store, "review-plan: foo", stage="review-plan", role="human")
        call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--blocked-by", gate)
        rc, out, _ = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(out.strip(), "")
        self.store.complete_node(gate, "approved")
        rc2, out2, _ = call(_cli_mod.cmd_claim, "agent")
        self.assertTrue(out2.strip())

    def test_multiple_blocked_by_ids(self):
        gate1 = create_owned_step(self.store, "gate1", role="human")
        gate2 = create_owned_step(self.store, "gate2", role="human")
        rc, out, _ = call(
            _file_compat,
            "specs/X.md",
            "--step",
            "build",
            "--workflow",
            "lightcycle/spec-driven",
            "--blocked-by",
            gate1,
            "--blocked-by",
            gate2,
        )
        sid = out.strip()
        node_id = self.store.children(sid)[0].id
        blocker_ids = self.store._deps.get(node_id, set())
        self.assertIn(gate1, blocker_ids)
        self.assertIn(gate2, blocker_ids)


def _input_values(claim):
    return {row["name"]: row["value"] for row in claim["inputs"]["item"]}


def _string_leaves(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, (dict, list)):
        for child in node.values() if isinstance(node, dict) else node:
            yield from _string_leaves(child)


class TestClaimArtifacts(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_claim_surfaces_story_artifacts(self):
        call(_file_compat, "specs/Y.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(_input_values(t)["spec"], "specs/Y.md")

    def test_claim_surfaces_artifact_replacement(self):
        rc, out, err = call(_file_compat, "specs/Y.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        item = out.strip()
        self.store.replace_artifact(item, "spec", "specs/Y-revised.md")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(_input_values(t)["spec"], "specs/Y-revised.md")

    def _claim_with_three_item_artifacts(self):
        values = {"spec": "specs/V.md", "pr-body": "the body text", "checks-run": "the checks ran"}
        rc, out, err = call(_file_compat, values["spec"], "--step", "build", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        item = out.strip()
        for name in ("pr-body", "checks-run"):
            rc, _out, err = call(_cli_mod.cmd_attach, item, name, values[name])
            self.assertEqual(rc, 0, err)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        return json.loads(out), values

    def test_claim_carries_each_item_artifact_value_once(self):
        t, values = self._claim_with_three_item_artifacts()
        leaves = list(_string_leaves(t))
        for value in values.values():
            self.assertEqual(leaves.count(value), 1, value)
        self.assertEqual(_input_values(t), values)
        self.assertEqual(
            {a["type"]: a.get("value_in") for a in t["item_artifacts"]},
            {name: "inputs.item" for name in values},
        )

    def test_claim_carries_the_item_description_once(self):
        brief = "the brief for this item"
        rc, out, err = call(_file_compat, "specs/V.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        rc, _out, err = call(_cli_mod.cmd_set, out.strip(), "--description", brief)
        self.assertEqual(rc, 0, err)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        self.assertEqual(list(_string_leaves(t)).count(brief), 1)
        self.assertEqual(t["description"], brief)
        self.assertEqual(t["inputs"]["context"]["description"], {"value_in": "description"})
        rc, out, err = call(_cli_mod.cmd_show, t["id"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["inputs"]["context"]["description"], brief)

    def test_show_after_claim_still_carries_item_artifact_values(self):
        t, values = self._claim_with_three_item_artifacts()
        rc, out, err = call(_cli_mod.cmd_show, t["id"])
        self.assertEqual(rc, 0, err)
        shown = json.loads(out)
        self.assertEqual({a["type"]: a["value"] for a in shown["item_artifacts"]}, values)

class TestTrace(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_trace_shows_story_artifacts_and_tasks(self):
        rc, out, err = call(_file_compat, "specs/Z.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        rc2, out2, err2 = call(_cli_mod.cmd_trace, sid, "--json")
        self.assertEqual(rc2, 0, err2)
        tr = json.loads(out2)
        self.assertEqual(tr["item"]["id"], sid)
        self.assertEqual(tr["artifacts"][0]["value"], "specs/Z.md")
        self.assertEqual(len(tr["steps"]), 1)
        self.assertEqual(tr["steps"][0]["step"], "build")

    def test_trace_text_rendering_distinguishes_labelled_artifacts(self):
        rc, out, err = call(_file_compat, "specs/Z.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        self.store.add_artifact(sid, "pr", "https://github.com/x/y/pull/1", label="spec")
        self.store.add_artifact(sid, "pr", "https://github.com/x/y/pull/2", label="code")

        rc2, out2, err2 = call(_cli_mod.cmd_trace, sid)

        self.assertEqual(rc2, 0, err2)
        self.assertIn("artifact pr [spec]: https://github.com/x/y/pull/1", out2)
        self.assertIn("artifact pr [code]: https://github.com/x/y/pull/2", out2)

    def test_trace_text_shows_each_steps_call_count_and_a_dash_when_never_metered(self):
        rc, out, err = call(_file_compat, "specs/Z.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        step = self.store.children(sid)[0].id

        _rc, before, _err = call(_cli_mod.cmd_trace, sid)
        self.store.record_gh_calls("sp-1", step, 4)
        _rc, after, _err = call(_cli_mod.cmd_trace, sid)

        self.assertIn("  calls:-", before)
        self.assertIn("  calls:4", after)

    def test_trace_of_a_step_id_refuses_naming_the_parent_item(self):
        rc, out, err = call(_file_compat, "specs/Z.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        step = self.store.children(sid)[0].id
        for extra in ((), ("--json",)):
            rc2, out2, err2 = call(_cli_mod.cmd_trace, step, *extra)
            self.assertEqual(rc2, 1)
            self.assertEqual(out2, "")
            self.assertEqual(err2.strip(), "lc trace takes an item id; %s is a step of %s" % (step, sid))

    def test_corrupt_registry_exits_one_with_a_clean_message(self):
        rc, out, err = call(_file_compat, "specs/Z.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        (Path(self.root) / "logs").mkdir(exist_ok=True)
        (Path(self.root) / "logs" / "workers.json").write_text("{not valid json")
        rc2, out2, err2 = call(_cli_mod.cmd_trace, sid)
        self.assertEqual(rc2, 1)
        self.assertNotIn("Traceback", err2)
        self.assertIn("warning: could not read worker registry", err2)
        self.assertLessEqual(len(err2.strip().splitlines()), 2)


class TestAgentFrontmatter(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)
        _steps_dir(self.root).mkdir(parents=True, exist_ok=True)
        (_steps_dir(self.root) / "coder.md").write_text(
            "---\nmodel: sonnet\n---\n# Coder\n\nDo the thing.\n"
        )

    def test_parse_step_extracts_model_and_strips_frontmatter(self):
        a = _cli_mod.container().workflow_bundle.parse_step("coder", _bundle(self.root))
        self.assertEqual(a.meta["model"], "sonnet")
        self.assertTrue(a.body.startswith("# Coder"))
        self.assertNotIn("model:", a.body)

    def test_parse_step_reads_nested_routes(self):
        (_steps_dir(self.root) / "reviewer.md").write_text(
            "---\nmodel: opus\nstep: review\nroutes:\n  done: open-pr\n"
            "  rejected: build\n---\n# Reviewer\n"
        )
        a = _cli_mod.container().workflow_bundle.parse_step("reviewer", _bundle(self.root))
        self.assertEqual(a.meta["step"], "review")
        self.assertEqual(a.meta["routes"], {"done": "open-pr", "rejected": "build"})
        self.assertTrue(a.body.startswith("# Reviewer"))


class TestFlowFromAgents(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def _flow(self):
        c = _cli_mod.container()
        return FlowService(c.workflow_bundle, c.store, c.config, c.workflow_source)

    def test_flow_next_derives_role_from_owner(self):
        t = self._flow().flow_next("build", "done")
        self.assertEqual((t.to_stage, t.to_role), ("review", "agent"))
        t2 = self._flow().flow_next("review", "rejected")
        self.assertEqual((t2.to_stage, t2.to_role), ("build", "agent"))

    def test_flow_next_unowned_target_routes_to_human(self):
        t = self._flow().flow_next("open-pr", "done")
        self.assertEqual((t.to_stage, t.to_role), ("ready-merge", "human"))

    def test_flow_next_unknown_outcome_is_none(self):
        self.assertIsNone(self._flow().flow_next("build", "banana"))

    def test_check_of_a_selector_prints_only_the_result_line(self):
        rc, out, err = call(_cli_mod.cmd_workflow, "check", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "spec-driven: ok\n")

    def test_flow_command_lists_steps_and_human_terminal(self):
        rc, out, err = call(_cli_mod.cmd_workflow, "check", "lightcycle/spec-driven", "--graph")
        self.assertEqual(rc, 0, err)
        self.assertIn("build", out)
        self.assertIn("review", out)
        self.assertIn("human", out)


class TestFileStep(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)


    def test_file_rejects_unknown_step(self):
        rc, _, err = call(_file_compat, "specs/X.md", "--step", "bogus", "--workflow", "lightcycle/spec-driven")
        self.assertNotEqual(rc, 0)
        self.assertIn("bogus", err)

    def test_file_starts_at_given_step(self):
        _, out, _ = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        kid = self.store.get_node(self.store.children(out.strip())[0].id)
        self.assertEqual(kid.stage, "build")
        self.assertEqual(kid.role, "agent")

class TestArtifactContracts(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, contract_steps=True)

    def test_claim_escalates_when_required_input_missing(self):
        item = self.store.create_item("i", "a description", workflow="lightcycle/spec-driven")
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "")
        step = self.store.get_node(b)
        self.assertEqual(step.role, "human")
        self.assertEqual(step.state, State.WAITING)

    def test_claim_proceeds_when_inputs_present(self):
        rc, out, err = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        rc2, out2, err2 = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc2, 0, err2)
        t = json.loads(out2)
        self.assertEqual(t["state"], "running")
        self.assertEqual(t["item"], sid)

    def test_done_refused_when_required_output_missing(self):
        rc, out, _ = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        step = self.store.children(sid)[0].id
        rc2, out2, err2 = call(_cli_mod.cmd_done, step, "done")
        self.assertEqual(rc2, 1)
        self.assertIn("branch", err2)
        self.assertEqual(self.store.get_node(step).state, State.QUEUED)

    def test_done_succeeds_when_output_present(self):
        rc, out, _ = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        step = self.store.children(sid)[0].id
        call(_cli_mod.cmd_attach, sid, "branch", "grid/x")
        rc2, out2, err2 = call(_cli_mod.cmd_done, step, "done")
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(self.store.get_node(step).state, "done")

    def test_attach_run_field_empty_value_is_refused(self):
        rc, out, _ = call(_file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven")
        sid = out.strip()
        call(_cli_mod.cmd_attach, sid, "branch", "grid/x")
        rc2, out2, err2 = call(_cli_mod.cmd_attach, sid, "branch", "")
        self.assertEqual(rc2, 1)
        run = self.store.open_runs_of(sid)[-1]
        self.assertEqual(run.branch, "grid/x")

    def test_file_rejects_non_entry_step(self):
        rc, out, err = call(_file_compat, "specs/X.md", "--step", "review", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("branch", err)

    def test_flow_reports_composition_ok(self):
        rc, out, err = call(_cli_mod.cmd_workflow, "check", "lightcycle/spec-driven", "--graph")
        self.assertEqual(rc, 0, err)
        self.assertIn("branch", out)

    def test_flow_flags_broken_composition(self):
        specs = {k: dict(v) for k, v in _CONTRACT_SPECS.items()}
        specs["reviewer"] = dict(
            specs["reviewer"], accepts={"spec": "required", "design": "required"}
        )
        write_contract_steps(self.root, specs)
        rc, out, err = call(_cli_mod.cmd_workflow, "check", "lightcycle/spec-driven")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "spec-driven: FAILED\n")
        self.assertIn("design", err)

    def test_flow_flags_incomplete_phase_block(self):
        specs = {k: dict(v) for k, v in _CONTRACT_SPECS.items()}
        specs["coder"] = dict(specs["coder"], phase="code")
        write_contract_steps(self.root, specs)
        rc, out, err = call(_cli_mod.cmd_workflow, "check", "lightcycle/spec-driven")
        self.assertEqual(rc, 1)
        self.assertIn("phase", err)


class TestReviewGateWithRealLibrary(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.environ["LC_HOME"] = self.root
        os.environ["LC_CONFIG"] = write_config(projects=self.root, specs=self.root)
        write_real_library_bundle(self.root)
        self.store = FakeStore()
        self.store.add_project("acme/widget", shortcode="WID", local_path=tempfile.mkdtemp())
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def _armed_item(self):
        rc, item, err = call(
            _cli_mod.cmd_new, "item", "--project", "widget", "widget", "--description", "the settled design")
        self.assertEqual(rc, 0, err)
        item = item.strip()
        call(_cli_mod.cmd_attach, item, "repo", "widget")
        return item

    def test_arming_files_the_spec_writer_entry(self):
        item = self._armed_item()
        rc, step_id, err = call(_cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc, 0, err)
        step = self.store.get_node(step_id.strip())
        self.assertEqual(step.stage, "spec-writer")
        self.assertEqual(step.role, "agent")

    def test_spec_writer_advances_to_the_spec_pr(self):
        item = self._armed_item()
        _, step_id, _ = call(_cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/spec-driven")
        call(_cli_mod.cmd_attach, item, "spec", "widget/X.md")
        rc, out, err = call(_cli_mod.cmd_done, step_id.strip(), "done")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(out.strip()).stage, "spec-open-pr")

    def test_arming_without_repo_fails_fast_with_no_step_created(self):
        item = self.store.create_item("widget", "the settled design", project="widget")
        rc2, out, err2 = call(_cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/spec-driven")
        self.assertEqual(rc2, 1)
        self.assertIn("repo", err2)
        self.assertEqual(self.store.children(item), [])

    def test_attaching_a_run_field_to_a_step_id_refuses(self):
        item = self._armed_item()
        _, step_id, _ = call(_cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/spec-driven")
        step_id = step_id.strip()
        rc, out, err = call(_cli_mod.cmd_attach, step_id, "pr", "https://gh/1")
        self.assertEqual(rc, 1)
        self.assertIn(step_id, err)
        self.assertIn("step", err)
        self.assertEqual(len(err.strip().splitlines()), 1)


class TestPruneWorkers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = new_store()
        (Path(cls.root) / "logs").mkdir(exist_ok=True)

    def setUp(self):
        self.wfile = Path(self.root) / "logs" / "workers.json"
        os.environ["LC_CONFIG"] = write_config(projects=self.root, specs=self.root)
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def _dead_pid(self):
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def _write(self, workers):
        self.wfile.write_text(json.dumps(workers))

    def _sweep(self, history=None):
        env = dict(os.environ, LC_HOME=self.root)
        if history is not None:
            env["LC_WORKER_HISTORY"] = str(history)
        return subprocess.run(
            [sys.executable, LC, "sweep"], capture_output=True, text=True, env=env
        )

    def test_sweep_prunes_dead_keeps_live(self):
        dead = self._dead_pid()
        self._write(
            [
                {
                    "spawnid": "a",
                    "role": "coder",
                    "pid": os.getpid(),
                    "pid_started": process_start_time(os.getpid()),
                    "log": "x",
                    "step": None,
                    "started": time.time(),
                },
                {"spawnid": "b", "role": "coder", "pid": dead, "log": "y", "step": None},
            ]
        )
        r = self._sweep(history=0)
        self.assertEqual(r.returncode, 0, r.stderr)
        ids = [w["spawnid"] for w in json.loads(self.wfile.read_text())]
        self.assertEqual(ids, ["a"])

    def test_sweep_keeps_recent_dead_for_log_lookup(self):
        dead = self._dead_pid()
        self._write(
            [
                {"spawnid": "d%d" % i, "role": "coder", "pid": dead, "log": "l", "step": None}
                for i in range(3)
            ]
        )
        self._sweep(history=2)
        ids = [w["spawnid"] for w in json.loads(self.wfile.read_text())]
        self.assertEqual(ids, ["d1", "d2"])


class TestInitAndStoreGuard(unittest.TestCase):
    def _bare(self):
        d = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q"], cwd=d, check=True)
        return d

    def _cfg(self, d):
        return os.path.join(d, "grid-config")

    def test_init_creates_store_and_is_idempotent(self):
        d = self._bare()
        cfg = self._cfg(d)
        kb = os.path.join(d, "guidance")
        r = run_lc("init", "--guidance-path", kb, root=d, config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(d, "store.db")))
        r2 = run_lc("init", "--guidance-path", kb, root=d, config=cfg)
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_run_without_store_errors(self):
        d = self._bare()
        r = run_lc("start", "--once", root=d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("init", r.stderr)

    def test_up_is_gone(self):
        r = run_lc("up")
        self.assertEqual(r.returncode, 2)


class TestContractsOptional(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_done_without_contract_needs_no_artifacts(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        b = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, b, "done")
        self.assertEqual(rc, 0, err)


class TestWorktree(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = tempfile.mkdtemp()
        cls.root = make_repo(parent, "engine")
        write_steps(cls.root)

    def setUp(self):
        os.environ["LC_CONFIG"] = write_config(
            projects=os.path.dirname(self.root), specs=self.root
        )
        os.environ["LC_HOME"] = self.root
        self.store = FakeStore()
        self.store.add_project("acme/engine", local_path=self.root)
        self.store.add_project("specs", local_path=self.root)
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))

    def tearDown(self):
        os.environ["LC_CONFIG"] = _ABSENT_CONFIG
        _reset_git_repo(self.root)

    def _branch_of(self, path):
        return git_in(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def _file(self):
        _, out, _ = call(
            _file_compat, "specs/W.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--repo", "engine"
        )
        return out.strip()

    def test_claim_returns_isolated_workspace(self):
        sid = self._file()
        _, out, err = call(_cli_mod.cmd_claim, "agent")
        t = json.loads(out)
        ws = t["workspace"]
        self.assertTrue(os.path.isdir(ws))
        self.assertEqual(os.path.basename(ws), sid)
        self.assertEqual(os.path.dirname(ws), os.path.join(self.root, ".worktrees"))
        branch = "feat/%s-w" % sid
        self.assertEqual(self._branch_of(ws), branch)
        self.assertEqual(t["branch"], branch)

    def test_claim_omits_phase_for_an_unlabeled_workflow(self):
        self._file()
        _, out, _ = call(_cli_mod.cmd_claim, "agent")
        self.assertNotIn("phase", json.loads(out))

    def test_claim_does_not_switch_root_branch(self):
        self._file()
        before = self._branch_of(self.root)
        call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(self._branch_of(self.root), before)
        self.assertEqual(self._branch_of(self.root), "main")

    def test_worktree_reused_across_roles(self):
        sid = self._file()
        _, out, _ = call(_cli_mod.cmd_claim, "agent")
        ws1 = json.loads(out)["workspace"]
        build = self.store.children(sid)[0].id
        call(_cli_mod.cmd_done, build, "done")
        _, out2, _ = call(_cli_mod.cmd_claim, "agent")
        ws2 = json.loads(out2)["workspace"]
        self.assertEqual(ws1, ws2)

    def test_branch_artifact_autolinked_on_claim(self):
        sid = self._file()
        call(_cli_mod.cmd_claim, "agent")
        branches = [r.branch for r in self.store.runs_of(sid) if r.branch]
        self.assertEqual(len(branches), 1)
        self.assertEqual(branches[0], "feat/%s-w" % sid)

    def test_worktrees_dir_excluded_via_git_info_exclude(self):
        self._file()
        call(_cli_mod.cmd_claim, "agent")
        exclude = (Path(self.root) / ".git" / "info" / "exclude").read_text().splitlines()
        self.assertIn(".worktrees/", [l.strip() for l in exclude])
        self.assertFalse((Path(self.root) / ".gitignore").exists())

    def test_reclaim_reuses_existing_branch(self):
        sid = self._file()
        ws = _cli_mod._worktrees().ensure(_cli_mod._container.store.get_node(sid))
        (Path(ws) / "f.txt").write_text("x")
        git_in(ws, "add", ".")
        git_in(ws, "commit", "-q", "-m", "w")
        git_in(self.root, "worktree", "remove", "--force", ws)
        self.assertFalse(os.path.isdir(ws))
        ws2 = _cli_mod._worktrees().ensure(_cli_mod._container.store.get_node(sid))
        self.assertEqual(ws, ws2)
        self.assertEqual(self._branch_of(ws2), "feat/%s-w" % sid)
        self.assertTrue(os.path.isfile(os.path.join(ws2, "f.txt")))


class TestSpecsWorkspaceWorktree(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs_repo = make_repo(tempfile.mkdtemp(), "specs")

    def setUp(self):
        engine_root = tempfile.mkdtemp()
        os.environ["LC_CONFIG"] = write_config(
            projects=tempfile.mkdtemp(), specs=self.specs_repo
        )
        os.environ["LC_HOME"] = engine_root
        write_real_library_bundle(engine_root)
        self.store = FakeStore()
        self.store.add_project("specs", local_path=self.specs_repo)
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def tearDown(self):
        _reset_git_repo(self.specs_repo)

    def test_claim_creates_a_worktree_inside_the_specs_repo_not_the_project(self):
        item = self.store.create_item(
            "phase b1", "the settled design", workflow="lightcycle/spec-driven@%s" % _SHA)
        self.store.create_step(stage="spec-writer", role="agent", item=item)

        rc, out, err = call(_cli_mod.cmd_claim, "agent")

        self.assertEqual(rc, 0, err)
        t = json.loads(out)
        ws = t["workspace"]
        self.assertTrue(os.path.isdir(ws))
        self.assertEqual(os.path.dirname(ws), os.path.join(self.specs_repo, ".worktrees"))
        self.assertEqual(t["description"], "the settled design")

    def test_activating_a_spec_workflow_item_without_a_repo_fails_fast(self):
        item = self.store.create_item("phase b1", "a description", workflow="lightcycle/spec-driven")

        rc, out, err = call(_cli_mod.cmd_set, item, "--state", "active")

        self.assertNotEqual(rc, 0)
        self.assertIn("repo", err)


class TestWorktreeNoOrigin(unittest.TestCase):
    def setUp(self):
        parent = tempfile.mkdtemp()
        self.root = os.path.join(parent, "engine")
        subprocess.run(["git", "init", "-q", self.root], check=True)
        write_steps(self.root)
        os.environ["LC_CONFIG"] = write_config(projects=parent, specs=self.root)
        os.environ["LC_HOME"] = self.root
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))

    def tearDown(self):
        os.environ["LC_CONFIG"] = _ABSENT_CONFIG

    def test_claim_omits_workspace_without_origin(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        _, out, _ = call(_cli_mod.cmd_claim, "agent")
        t = json.loads(out)
        self.assertEqual(t["state"], "running")
        self.assertNotIn("workspace", t)


class TestNamedRepo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.projects = tempfile.mkdtemp()
        cls.engine = make_repo(cls.projects, "engine")
        write_steps(cls.engine, provides={"spec"})
        cls.app = make_repo(cls.projects, "app")

    def setUp(self):
        os.environ["LC_CONFIG"] = write_config(projects=self.projects, specs=self.engine)
        os.environ["LC_HOME"] = self.engine
        self.store = FakeStore()
        self.store.add_project("acme/app", local_path=self.app)
        self.store.add_project("specs", local_path=self.engine)
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))

    def tearDown(self):
        os.environ["LC_CONFIG"] = _ABSENT_CONFIG
        _reset_git_repo(self.engine)
        _reset_git_repo(self.app)

    def _has_branch(self, repo, branch):
        return (
            subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch],
                capture_output=True,
            ).returncode
            == 0
        )

    def _claim(self, repo=None):
        args = ["specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven"]
        if repo:
            args += ["--repo", repo]
        call(_file_compat, *args)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def test_named_repo_worktree_created_under_the_named_repo_engine_untouched(self):
        view = self._claim("app")
        branch = "feat/%s-x" % view["item"]
        self.assertEqual(view["workspace"], os.path.join(self.app, ".worktrees", view["item"]))
        self.assertTrue(os.path.isdir(view["workspace"]))
        self.assertTrue(self._has_branch(self.app, branch))
        self.assertFalse(self._has_branch(self.engine, branch))
        exclude = (Path(self.app) / ".git" / "info" / "exclude").read_text().splitlines()
        self.assertIn(".worktrees/", [l.strip() for l in exclude])
        self.assertFalse((Path(self.app) / ".gitignore").exists())

    def test_activating_an_item_with_an_unresolvable_named_repo_fails_loudly(self):
        rc, out, err = call(
            _file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--repo", "ghost"
        )
        self.assertEqual(rc, 1)
        self.assertIn("ghost", err)

    def test_claim_includes_absolute_spec_path(self):
        view = self._claim("app")
        self.assertTrue(os.path.isabs(view["spec_path"]))
        self.assertTrue(view["spec_path"].endswith("specs/X.md"))
        self.assertTrue(view["spec_path"].startswith(self.engine))

    def test_claim_includes_absolute_repo_path(self):
        view = self._claim("app")
        self.assertEqual(view["repo_path"], self.app)

    def test_claim_with_absolute_repo_path_creates_worktree_outside_projects_root(self):
        outside = tempfile.mkdtemp()
        elsewhere = make_repo(outside, "elsewhere")
        view = self._claim(elsewhere)
        self.assertEqual(view["repo_path"], elsewhere)
        self.assertEqual(view["workspace"], os.path.join(elsewhere, ".worktrees", view["item"]))
        self.assertTrue(os.path.isdir(view["workspace"]))
        self.addCleanup(_reset_git_repo, elsewhere)

    def test_file_stores_single_repo_artifact(self):
        _, out, _ = call(
            _file_compat, "specs/X.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--repo", "app"
        )
        self.assertEqual(self.store.get_item(out.strip()).repo, "app")

    def test_lc_project_add_registers_a_project_the_claim_then_resolves(self):
        (Path(self.engine) / "store.db").touch()
        self.addCleanup(lambda: (Path(self.engine) / "store.db").unlink(missing_ok=True))

        rc, out, err = call(_cli_mod.cmd_project, "add", "acme2/app2", "--path", self.app)
        self.assertEqual(rc, 0, err)
        self.assertIn("acme2/app2", out)

        view = self._claim("acme2/app2")

        self.assertEqual(view["repo_path"], self.app)
        self.assertEqual(view["workspace"], os.path.join(self.app, ".worktrees", view["item"]))
        self.assertTrue(os.path.isdir(view["workspace"]))


class _StubCloneGit(GitAdapter):
    def clone_identity(self, identity, dest):
        os.makedirs(dest, exist_ok=True)
        subprocess.run(["git", "init", "-q", dest], check=True)
        return True


class TestActivationClonesAnAbsentRegisteredProject(unittest.TestCase):
    def setUp(self):
        self.projects = tempfile.mkdtemp()
        self.engine = make_repo(self.projects, "engine")
        write_steps(self.engine)
        (Path(self.engine) / "store.db").touch()
        self.addCleanup(lambda: (Path(self.engine) / "store.db").unlink(missing_ok=True))
        os.environ["LC_CONFIG"] = write_config(projects=self.projects, specs=self.engine)
        os.environ["LC_HOME"] = self.engine
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(
            _cli_mod.Container(store=self.store, git=_StubCloneGit(), machine=FakeMachine())
        )
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))

    def tearDown(self):
        os.environ["LC_CONFIG"] = _ABSENT_CONFIG
        _reset_git_repo(self.engine)

    def test_activate_clones_a_registered_project_with_no_local_checkout(self):
        rc, out, err = call(_cli_mod.cmd_project, "add", "acme3/app3")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(self.store.get_project("acme3/app3").local_path)

        item = self.store.create_item("add refunds", "a description")
        self.store.add_artifact(item, "repo", "acme3/app3")

        rc, out, err = call(
            _cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/spec-driven"
        )

        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip())
        expected = os.path.join(self.projects, "acme3", "app3")
        self.assertEqual(self.store.get_project("acme3/app3").local_path, expected)
        self.assertTrue(os.path.isdir(expected))


class TestUnblock(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_unblock_returns_blocked_task_to_agent_role(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        self.store.claim_ready("agent")
        call(
            _cli_mod.cmd_set, b, "--state", "waiting", "--needs", "rebase first",
            "--reason", "conflicts on rebase",
        )
        rc, out, err = call(_cli_mod.cmd_set, b, "--state", "ready")
        self.assertEqual(rc, 0, err)
        t = self.store.get_node(b)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual(t.role, "agent")
        self.assertIsNone(t.claimed_by)

    def test_unblock_clears_needs_and_blocked_note(self):
        b = create_owned_step(self.store, "build: t", stage="build", role="agent")
        self.store.claim_ready("agent")
        call(
            _cli_mod.cmd_set, b, "--state", "waiting", "--needs", "rebase first",
            "--reason", "conflicts on rebase",
        )
        rc, out, err = call(_cli_mod.cmd_set, b, "--state", "ready")
        self.assertEqual(rc, 0, err)
        t = self.store.get_node(b)
        self.assertIsNone(t.needs)
        self.assertNotIn("BLOCKED:", t.notes or "")
        self.assertIn(
            "PARK RESOLVED: reason=conflicts on rebase | needs=rebase first",
            t.notes or "",
        )

    def test_unblock_refuses_human_step(self):
        (_steps_dir(self.root) / "ready-merge.md").write_text(
            "---\nstep: ready-merge\nroutes:\n  merged: cleanup\n---\n# ready-merge\n"
        )
        b = create_owned_step(self.store, "ready-merge: t", stage="ready-merge", role="human")
        rc, out, err = call(_cli_mod.cmd_set, b, "--state", "ready")
        self.assertEqual(rc, 1)
        self.assertIn("ready-merge", err)


class TestCloseWorktree(unittest.TestCase):
    def setUp(self):
        parent = tempfile.mkdtemp()
        self.root = make_repo(parent, "engine")
        write_steps(self.root)
        os.environ["LC_CONFIG"] = write_config(projects=parent, specs=self.root)
        os.environ["LC_HOME"] = self.root
        self.store = FakeStore()
        self.store.add_project("acme/engine", local_path=self.root)
        self.store.add_project("specs", local_path=self.root)
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))

    def tearDown(self):
        os.environ["LC_CONFIG"] = _ABSENT_CONFIG

    def _has_branch(self, repo, branch):
        return (
            subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch],
                capture_output=True,
            ).returncode
            == 0
        )

    def test_close_closes_story_and_tasks_and_removes_worktree(self):
        _, out, _ = call(
            _file_compat, "specs/W.md", "--step", "build", "--workflow", "lightcycle/spec-driven", "--repo", "engine"
        )
        sid = out.strip()
        _, cout, _ = call(_cli_mod.cmd_claim, "agent")
        ws = json.loads(cout)["workspace"]
        self.assertTrue(os.path.isdir(ws))
        build = self.store.children(sid)[0].id
        rc, _, err = call(_cli_mod.cmd_done, sid, "merged", "--disposition", "completed")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(sid).state, "done")
        self.assertEqual(self.store.get_node(build).state, "done")
        self.assertFalse(os.path.isdir(ws))
        self.assertFalse(self._has_branch(self.root, "feat/w"))


class TestClose(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_close_item_closes_and_force_closes_its_open_steps(self):
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_done, item, "wontfix", "--disposition", "abandoned")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).state, "done")
        self.assertEqual(self.store.get_node(step).state, "done")
        self.assertEqual(self.store.get_node(step).outcome, "wontfix")

    def test_close_item_attaches_no_retro_artifact(self):
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        self.store.create_step(stage="build", role="agent", item=item)
        claimed = self.store.claim_ready("agent")
        self.store.complete_node(claimed.id, "done")
        rc, out, err = call(_cli_mod.cmd_done, item, "done", "--disposition", "completed")
        self.assertEqual(rc, 0, err)
        self.assertEqual([a for a in self.store.item_artifacts(item) if a.type == "retro"], [])

    def test_close_item_resolves_bundle_declared_disposition_with_no_flag(self):
        write_workflow(self.root, {}, disposition={"wontfix": "aborted"})
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_done, item, "wontfix")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).state, "done")
        self.assertEqual(self.store.get_node(item).disposition, "aborted")

    def test_close_item_explicit_flag_overrides_bundle_declared_disposition(self):
        write_workflow(self.root, {}, disposition={"wontfix": "abandoned"})
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_done, item, "wontfix", "--disposition", "completed")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).disposition, "completed")

    def test_close_item_undeclared_outcome_refuses_with_the_disposition_message(self):
        write_workflow(self.root, {}, disposition={})
        item = self.store.create_item("item s", "a description", workflow="lightcycle/spec-driven")
        rc, out, err = call(_cli_mod.cmd_done, item, "wontfix")
        self.assertEqual(rc, 2)
        self.assertIn("--disposition", err)
        self.assertNotEqual(self.store.get_node(item).state, "done")


class TestInitPullsWorkflows(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.repo = make_workflow_repo()
        self.cfg = os.path.join(tempfile.mkdtemp(), "config")
        Path(self.cfg).write_text(
            "projects: %s\nspecs: %s\ndefault-workflow: lightcycle/standard\n"
            "workflows-remote: %s\n" % (self.root, self.root, self.repo)
        )
        os.environ["LC_HOME"] = self.root
        os.environ["LC_CONFIG"] = self.cfg
        self.home = tempfile.mkdtemp()
        home_patch = patch.dict(os.environ, {
            "HOME": self.home,
            "GIT_CONFIG_GLOBAL": os.path.join(self.home, ".gitconfig"),
        })
        home_patch.start()
        Path(self.home, ".gitconfig").write_text("[user]\n\tname = t\n\temail = t@t\n")
        self.addCleanup(home_patch.stop)
        self.addCleanup(shutil.rmtree, self.home, True)
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def test_init_pulls_the_default_origin_when_absent(self):
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertIn("pulled lightcycle", out)
        registry = _cli_mod.container().workflow_source.read_registry("lightcycle")
        self.assertIsNotNone(registry)
        self.assertEqual(registry.url, self.repo)

    def test_init_without_a_git_identity_finishes_the_rest_then_exits_non_zero(self):
        from lightcycle.adapters.gitio import GitAdapter

        class NoIdentityGit(GitAdapter):
            def missing_identity(self, root):
                return ["user.name", "user.email"]

        _cli_mod.set_container(
            _cli_mod.Container(store=self.store, machine=FakeMachine(), git=NoIdentityGit())
        )
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 1)
        self.assertIn("lightcycle store initialised", out)
        self.assertIn("pulled lightcycle", out)
        self.assertIn("guidance repo not created", err)
        self.assertIn('git config --global user.name "<name>"', err)
        self.assertFalse(os.path.exists(os.path.join(self.home, "workspace", "agent-guidance")))

    def test_init_is_idempotent_and_does_not_repull(self):
        call(_cli_mod.cmd_init)
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("pulled lightcycle", out)

    def test_init_with_no_workflows_remote_does_not_crash(self):
        Path(self.cfg).write_text(
            "projects: %s\nspecs: %s\ndefault-workflow: lightcycle/standard\n"
            "workflows-remote: \n" % (self.root, self.root)
        )
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertIn("workflows-remote", err)

    def _git(self, repo, *args):
        return subprocess.run(
            ["git", "-C", repo, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_init_creates_the_guidance_repo_with_one_skeleton_commit(self):
        from lightcycle.frontmatter import split_frontmatter
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        kb = os.path.join(self.root, "agent-guidance")
        self.assertIn(kb, out)
        self.assertEqual(self._git(kb, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(
            self._git(kb, "ls-tree", "-r", "--name-only", "HEAD").split("\n"),
            ["CONVENTIONS.md", "index.md"],
        )
        meta, _ = split_frontmatter(Path(kb, "index.md").read_text())
        self.assertEqual(meta, {"okf_version": '"0.2"'})
        rc, out, err = call(_cli_mod.cmd_guidance_dir)
        self.assertEqual(out.strip(), kb)

    def test_second_init_leaves_the_guidance_repo_head_unchanged(self):
        call(_cli_mod.cmd_init)
        kb = os.path.join(self.root, "agent-guidance")
        head = self._git(kb, "rev-parse", "HEAD")
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._git(kb, "rev-parse", "HEAD"), head)

    def test_guidance_repo_inside_another_repo_becomes_its_own_repo(self):
        from lightcycle.adapters.gitio import is_repo_root
        outer = os.path.join(self.home, "outer")
        os.makedirs(outer)
        self._git(outer, "init", "-q", "-b", "main")
        kb = os.path.join(outer, "kb")
        rc, out, err = call(_cli_mod.cmd_init, "--guidance-path", kb)
        self.assertEqual(rc, 0, err)
        self.assertTrue(is_repo_root(kb))

    def test_init_refuses_an_existing_non_git_directory(self):
        kb = os.path.join(self.home, "plain")
        os.makedirs(kb)
        rc, out, err = call(_cli_mod.cmd_init, "--guidance-path", kb)
        self.assertEqual(rc, 1)
        self.assertIn(kb, err)
        self.assertEqual(os.listdir(kb), [])


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.dir = tempfile.mkdtemp()
        self.cfg = os.path.join(self.dir, "config")
        os.environ["LC_HOME"] = self.root
        os.environ["LC_CONFIG"] = self.cfg
        self.home = tempfile.mkdtemp()
        home_patch = patch.dict(os.environ, {
            "HOME": self.home,
            "GIT_CONFIG_GLOBAL": os.path.join(self.home, ".gitconfig"),
        })
        home_patch.start()
        Path(self.home, ".gitconfig").write_text("[user]\n\tname = t\n\temail = t@t\n")
        self.addCleanup(home_patch.stop)
        self.addCleanup(shutil.rmtree, self.home, True)
        _write_origin(self.root)
        self.store = FakeStore()
        self._orig = _cli_mod._container
        _cli_mod.set_container(_cli_mod.Container(store=self.store, machine=FakeMachine()))
        self.addCleanup(lambda: _cli_mod.set_container(self._orig))
        self.addCleanup(lambda: os.environ.pop("LC_HOME", None))
        self.addCleanup(lambda: os.environ.__setitem__("LC_CONFIG", _ABSENT_CONFIG))

    def test_config_prints_path_and_unset_roots(self):
        rc, out, err = call(_cli_mod.cmd_config)
        self.assertEqual(rc, 0, err)
        self.assertIn(self.cfg, out)
        self.assertIn("not found", out)
        self.assertIn("projects: (not set", out)
        self.assertIn("workflows-remote: (not set", out)

    def test_init_seeds_config_when_absent_and_is_idempotent(self):
        self.assertFalse(os.path.exists(self.cfg))
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertIn("created", out)
        self.assertTrue(os.path.exists(self.cfg))
        self.assertIn("~/workspace/projects", Path(self.cfg).read_text())
        rc2, out2, err2 = call(_cli_mod.cmd_init)
        self.assertEqual(rc2, 0, err2)
        self.assertIn("already exists", out2)

    def test_written_config_overrides_roots(self):
        proj = tempfile.mkdtemp()
        Path(self.cfg).write_text("projects: %s\n" % proj)
        rc, out, err = call(_cli_mod.cmd_config)
        self.assertEqual(rc, 0, err)
        self.assertIn("projects: %s" % proj, out)

    def test_init_tops_up_existing_config_with_missing_keys(self):
        Path(self.cfg).write_text("projects: /p\nspecs: /s\n")
        rc, out, err = call(_cli_mod.cmd_init)
        self.assertEqual(rc, 0, err)
        self.assertIn("created", out)
        text = Path(self.cfg).read_text()
        self.assertIn("max-agents: 5", text)
        self.assertIn("projects: /p", text)


class TestLogRender(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)
        (Path(self.root) / "logs").mkdir(exist_ok=True)
        self.log = Path(self.root) / "logs" / "worker-agent-x.log"
        self.log.write_text(
            "\n".join(
                [
                    json.dumps({"type": "system", "subtype": "init"}),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [{"type": "text", "text": "Claiming the step."}]
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "name": "Bash",
                                        "input": {"command": "lc claim coder"},
                                    }
                                ]
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [{"type": "text", "text": "done; banner fixed"}]
                            },
                        }
                    ),
                    json.dumps(
                        {"type": "result", "result": "done; banner fixed", "stop_reason": "end_turn"}
                    ),
                ]
            )
            + "\n"
        )
        (Path(self.root) / "logs" / "workers.json").write_text(
            json.dumps(
                [
                    {
                        "spawnid": "x",
                        "role": "coder",
                        "pid": os.getpid(),
                        "log": str(self.log),
                        "step": None,
                        "started": time.time(),
                    }
                ]
            )
        )

    def test_logs_renders_stream_json(self):
        rc, out, err = call(_cli_mod.cmd_logs, "coder")
        self.assertEqual(rc, 0, err)
        self.assertIn("Claiming the step.", out)
        self.assertIn("$ lc claim coder", out)
        self.assertIn("done; banner fixed", out)
        self.assertIn("session started", out)
        self.assertNotIn('"type"', out)

    def test_logs_renders_a_final_line_with_no_trailing_newline(self):
        self.log.write_text(
            self.log.read_text().rstrip("\n")
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "no trailing newline"}]},
                }
            )
        )
        rc, out, err = call(_cli_mod.cmd_logs, "coder")
        self.assertEqual(rc, 0, err)
        self.assertIn("no trailing newline", out)

    def test_logs_follow_reads_from_start_then_stops_on_interrupt(self):
        with patch.object(
            _cli_mod._container.worker_log, "read_from",
            side_effect=[(self.log.read_bytes(), self.log.stat().st_size), (b"", 0)],
        ), patch.object(_cli_mod._container, "sleep", side_effect=KeyboardInterrupt) as sleeper:
            rc, out, err = call(_cli_mod.cmd_logs, "coder", "-f")
        self.assertEqual(rc, 0, err)
        self.assertIn("done; banner fixed", out)
        sleeper.assert_called_once_with(0.3)

    def test_corrupt_registry_exits_one_with_a_clean_message(self):
        (Path(self.root) / "logs" / "workers.json").write_text("{not valid json")
        rc, out, err = call(_cli_mod.cmd_logs, "coder")
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("warning: could not read worker registry", err)
        self.assertLessEqual(len(err.strip().splitlines()), 2)


class TestInboxBacklog(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)
        adir = _steps_dir(self.root)
        adir.mkdir(exist_ok=True)
        (adir / "coder.md").write_text(
            "---\nmodel: sonnet\nstep: build\nroutes:\n  done: review\n---\nstub"
        )
        (adir / "ready-merge.md").write_text(
            "---\nstep: ready-merge\nroutes:\n  merged: cleanup\n  changes: build\n---\nstub"
        )
        write_workflow_from_steps(self.root)

    def test_inbox_shows_action_and_blocked_only(self):
        call(_cli_mod.cmd_new, "item", "--project", "app", "a seed", "--description", "a description")
        host = self.store.create_item("host", "a description", workflow="lightcycle/spec-driven")
        self.store.create_step(stage="ready-merge", role="human", item=host)
        self.store.create_step(stage="build", role="human", item=host)
        _, out, _ = call(_cli_mod.cmd_inbox)
        self.assertIn("[action]", out)
        self.assertIn("[blocked]", out)
        self.assertNotIn("[todo]", out)
        self.assertNotIn("a seed", out)

    def test_backlog_shows_todo_only(self):
        call(_cli_mod.cmd_new, "item", "--project", "app", "a seed", "--description", "a description")
        create_owned_step(self.store, "merge: z", stage="ready-merge", role="human")
        _, out, _ = call(_cli_mod.cmd_backlog)
        self.assertNotIn("[todo]", out)
        self.assertIn("a seed", out)
        self.assertNotIn("[action]", out)

    def test_inbox_limit_n(self):
        create_owned_step(self.store, "merge: p", stage="ready-merge", role="human")
        create_owned_step(self.store, "merge: q", stage="ready-merge", role="human")
        create_owned_step(self.store, "merge: r", stage="ready-merge", role="human")
        _, out, _ = call(_cli_mod.cmd_inbox, "1")
        self.assertEqual(len([l for l in out.splitlines() if l.strip()]), 1)

    def test_backlog_limit_n(self):
        call(_cli_mod.cmd_new, "item", "--project", "app", "seed one", "--description", "a description")
        call(_cli_mod.cmd_new, "item", "--project", "app", "seed two", "--description", "a description")
        call(_cli_mod.cmd_new, "item", "--project", "app", "seed three", "--description", "a description")
        _, out, _ = call(_cli_mod.cmd_backlog, "2")
        self.assertEqual(len([l for l in out.splitlines() if l.strip()]), 2)

    def test_backlog_with_unregistered_project_refuses_and_prints_no_rows(self):
        call(_cli_mod.cmd_new, "item", "--project", "app", "a seed", "--description", "a description")
        rc, out, err = call(_cli_mod.cmd_backlog, "--project", "totally-made-up")
        self.assertEqual(rc, 1)
        self.assertIn("totally-made-up", err)
        self.assertEqual(out, "")

    def test_backlog_matches_project_by_short_name_or_full_identity(self):
        self.store.add_project("acme/horde", shortcode="HORDE")
        call(_cli_mod.cmd_new, "item", "a seed", "--project", "acme/horde", "--description", "a description")
        rc_short, out_short, err_short = call(_cli_mod.cmd_backlog, "--project", "horde")
        rc_full, out_full, err_full = call(_cli_mod.cmd_backlog, "--project", "acme/horde")
        self.assertEqual(rc_short, 0, err_short)
        self.assertEqual(rc_full, 0, err_full)
        self.assertEqual(out_short, out_full)
        self.assertIn("a seed", out_short)

    def test_inbox_shows_plan_doc_for_gate_task(self):
        item = self.store.create_item("a gate", "a description")
        self.store.create_step(stage="ready-merge", role="human", item=item)
        self.store.add_artifact(item, "plan-doc", "/docs/plan.md")
        _, out, _ = call(_cli_mod.cmd_inbox)
        self.assertIn("plan:/docs/plan.md", out)


class TestReflect(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def _file_story(self, spec_path=None):
        sid = self.store.create_item("feat", "a description", workflow="lightcycle/spec-driven")
        self.store.update_metadata(
            sid, {"artifacts": [{"type": "spec", "value": spec_path or "/tmp/no-spec.md"}]}
        )
        tid = self.store.create_step(stage="build", role="agent", item=sid)
        return sid, tid

    def test_reflect_stores_feedback_on_task(self):
        sid, tid = self._file_story()
        rc, out, err = call(
            _cli_mod.cmd_attach, tid, "feedback", "pytest not found; spec thin on errors"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            self.store.item_artifacts(sid), [Artifact(type="spec", value="/tmp/no-spec.md")]
        )
        refs = [a for a in self.store.item_artifacts(tid) if a.type == "reflection"]
        self.assertEqual(len(refs), 1)
        data = json.loads(refs[0].value)
        self.assertEqual(data["feedback"], "pytest not found; spec thin on errors")
        self.assertEqual(data["step"], tid)

    def test_the_name_the_step_prompts_use_is_stored_readably(self):
        sid, tid = self._file_story()
        rc, out, err = call(
            _cli_mod.cmd_attach, tid, "reflection", "the spec was thin on errors"
        )
        self.assertEqual(rc, 0, err)
        refs = [a for a in self.store.item_artifacts(tid) if a.type == "reflection"]
        self.assertEqual(len(refs), 1)
        self.assertEqual(
            json.loads(refs[0].value)["feedback"], "the spec was thin on errors"
        )

    def test_a_reflection_survives_all_the_way_to_what_the_retro_reads(self):
        from lightcycle.application.feedback.retro import RetroInput, RetroUseCase

        sid, tid = self._file_story()
        call(_cli_mod.cmd_attach, tid, "reflection", "the spec was thin on errors")
        self.store.complete_node(tid, "done")
        self.store.complete_node(sid, "done")

        resp = RetroUseCase(self.store, _cli_mod._flow()).execute(RetroInput(subject=sid))

        self.assertEqual([f.text for f in resp.feedback], ["the spec was thin on errors"])

    def test_reflect_multiple_calls_append(self):
        sid, tid = self._file_story()
        call(_cli_mod.cmd_attach, tid, "feedback", "first")
        call(_cli_mod.cmd_attach, tid, "feedback", "second")
        refs = [a for a in self.store.item_artifacts(tid) if a.type == "reflection"]
        self.assertEqual(len(refs), 2)

    def test_reflect_stamps_spec_hash(self):
        import tempfile as _tmpfile

        spec = _tmpfile.NamedTemporaryFile(suffix=".md", delete=False, mode="w")
        spec.write("# spec\ncontent")
        spec.close()
        sid, tid = self._file_story(spec_path=spec.name)
        self.store.update_metadata(
            sid, {"artifacts": [{"type": "spec", "value": spec.name, "kind": "filepath"}]}
        )
        write_workflow(self.root, {}, provides={"spec"})
        call(_cli_mod.cmd_attach, tid, "feedback", "ok")
        data = json.loads(
            next(a for a in self.store.item_artifacts(tid) if a.type == "reflection").value
        )
        self.assertNotEqual(data["spec_hash"], "unknown")
        self.assertEqual(len(data["spec_hash"]), 8)

    def test_reflect_no_feedback_still_valid(self):
        sid, tid = self._file_story()
        rc, out, err = call(_cli_mod.cmd_attach, tid, "feedback", "")
        self.assertEqual(rc, 0, err)
        data = json.loads(
            next(a for a in self.store.item_artifacts(tid) if a.type == "reflection").value
        )
        self.assertEqual(data["feedback"], "")

    def test_reflect_empty_file_is_refused(self):
        sid, tid = self._file_story()
        f = Path(self.root) / "empty-feedback.txt"
        f.write_text("")
        rc, out, err = call(_cli_mod.cmd_attach, tid, "feedback", "--file", str(f))
        self.assertEqual(rc, 1)
        self.assertIn(str(f), err)
        refs = [a for a in self.store.item_artifacts(tid) if a.type == "reflection"]
        self.assertEqual(refs, [])

    def test_reflect_refuses_an_item_with_no_pinned_workflow(self):
        sid = self.store.create_item("loose", "a description")
        tid = self.store.create_step(stage="build", role="agent", item=sid)
        rc, out, err = call(_cli_mod.cmd_attach, tid, "feedback", "fb")
        self.assertEqual(rc, 1)
        self.assertIn(sid, err)
        self.assertIn("no pinned workflow", err)
        self.assertIsNotNone(self.store.get_node(tid))
        refs = [a for a in self.store.item_artifacts(tid) if a.type == "reflection"]
        self.assertEqual(refs, [])


class TestRetro(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def _item(self, sid=None):
        if sid is None:
            sid = self.store.create_item("item-1", "a description", workflow="lightcycle/spec-driven")
        return sid

    def test_retro_no_reflections(self):
        sid = self._item()
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertIn("N=0", out)
        self.assertIn("no reflections yet", out)
        self.assertIn("Per-item signals", out)

    def test_retro_shows_feedback(self):
        sid = self._item()
        tid = self.store.create_step(stage="build", role="agent", item=sid)
        call(_cli_mod.cmd_attach, tid, "feedback", "edge case coverage was thin")
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertIn("N=1", out)
        self.assertIn("Feedback", out)
        self.assertIn("edge case coverage was thin", out)

    def test_retro_signals_review_rounds(self):
        sid = self._item()
        self.store.create_step(stage="review", role="agent", item=sid)
        rtid = self.store.create_step(stage="review", role="agent", item=sid)
        self.store.complete_node(rtid, "rejected")
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertIn("review_rounds=1", out)

    def test_retro_signals_conflict(self):
        sid = self._item()
        pr_tid = self.store.create_step(stage="open-pr", role="agent", item=sid)
        self.store.complete_node(pr_tid, "conflict-rebase")
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertIn("conflicts=1", out)

    def test_retro_shows_story_duration_for_claimed_and_closed_task(self):
        sid = self._item()
        self.store.create_step(stage="build", role="agent", item=sid)
        claimed = self.store.claim_ready("agent")
        self.store.complete_node(claimed.id, "done")
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertRegex(out, r"duration=\d")

    def test_retro_shows_unknown_duration_when_task_never_claimed(self):
        sid = self._item()
        tid = self.store.create_step(stage="build", role="agent", item=sid)
        self.store.complete_node(tid, "done")
        rc, out, err = call(_cli_mod.cmd_retro, sid)
        self.assertEqual(rc, 0, err)
        self.assertIn("duration=unknown", out)

    def test_retro_pending_gathers_feedback_across_projects_and_projectless_items(self):
        saga = self.store.create_item("saga work", "a description", workflow="lightcycle/spec-driven")
        self.store.complete_node(saga, "merged")
        self.store.add_artifact(saga, "repo", "saga")
        k1 = self.store.create_step(stage="build", role="agent", item=saga)
        self.store.complete_node(k1, "done")
        call(_cli_mod.cmd_attach, k1, "feedback", "saga friction")

        orphan = self.store.create_item("orphan work", "a description", workflow="lightcycle/spec-driven")
        self.store.complete_node(orphan, "merged")
        k2 = self.store.create_step(stage="build", role="agent", item=orphan)
        self.store.complete_node(k2, "done")
        call(_cli_mod.cmd_attach, k2, "feedback", "orphan friction")

        rc, out, err = call(_cli_mod.cmd_retro, "--pending")
        self.assertEqual(rc, 0, err)
        self.assertIn("== retro: pending  (2 reflections) ==", out)
        self.assertNotIn("-> fires", out)
        self.assertIn("saga friction", out)
        self.assertIn("orphan friction", out)


    def test_retro_with_unregistered_project_refuses_before_printing_any_header(self):
        rc, out, err = call(_cli_mod.cmd_retro, "--project", "totally-made-up")
        self.assertEqual(rc, 1)
        self.assertIn("totally-made-up", err)
        self.assertNotIn("== retro:", out)

    def test_retro_rejects_zero_or_multiple_selectors(self):
        rc, out, err = call(_cli_mod.cmd_retro)
        self.assertEqual(rc, 2)
        self.assertIn("provide exactly one of", err)

        sid = self._item()
        rc, out, err = call(_cli_mod.cmd_retro, sid, "--pending")
        self.assertEqual(rc, 2)
        self.assertIn("provide exactly one of", err)


class TestWorklog(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def _close_story(self, title="feat: shipped-thing", reason="merged"):
        sid = self.store.create_item(title, "a description", workflow="lightcycle/spec-driven")
        self.store.complete_node(sid, reason)
        return sid

    def test_worklog_no_args_shows_stories_closed_today(self):
        sid = self._close_story()
        rc, out, err = call(_cli_mod.cmd_worklog)
        self.assertEqual(rc, 0, err)
        self.assertIn(sid, out)
        self.assertIn("merged", out)

    def test_worklog_today_keyword_shows_story(self):
        sid = self._close_story()
        rc, out, err = call(_cli_mod.cmd_worklog, "today")
        self.assertEqual(rc, 0, err)
        self.assertIn(sid, out)

    def test_worklog_yesterday_shows_nothing_for_todays_story(self):
        self._close_story()
        rc, out, err = call(_cli_mod.cmd_worklog, "yesterday")
        self.assertEqual(rc, 0, err)
        self.assertIn("no items", out)

    def test_worklog_two_arg_range_includes_today(self):
        import datetime

        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        today = datetime.date.today().isoformat()
        sid = self._close_story()
        rc, out, err = call(_cli_mod.cmd_worklog, yesterday, today)
        self.assertEqual(rc, 0, err)
        self.assertIn(sid, out)

    def test_worklog_empty_period_prints_no_stories_message(self):
        rc, out, err = call(_cli_mod.cmd_worklog, "2020-01-01")
        self.assertEqual(rc, 0, err)
        self.assertIn("no items", out)

    def test_worklog_shows_pr_link_when_present(self):
        sid = self._close_story()
        self.store.update_metadata(
            sid, {"artifacts": [{"type": "pr", "value": "https://github.com/x/y/pull/9"}]}
        )
        rc, out, err = call(_cli_mod.cmd_worklog)
        self.assertEqual(rc, 0, err)
        self.assertIn("https://github.com/x/y/pull/9", out)

    def test_worklog_no_pr_artifact_still_lists_story(self):
        sid = self._close_story()
        rc, out, err = call(_cli_mod.cmd_worklog)
        self.assertEqual(rc, 0, err)
        self.assertIn(sid, out)
        self.assertNotIn("https://", out)

    def test_worklog_excludes_tasks(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_worklog)
        self.assertEqual(rc, 0, err)
        self.assertIn("no items", out)

    def test_worklog_shows_title_and_outcome(self):
        self._close_story(title="shipped-thing", reason="done")
        rc, out, err = call(_cli_mod.cmd_worklog)
        self.assertEqual(rc, 0, err)
        self.assertIn("shipped-thing", out)
        self.assertIn("done", out)

    def test_worklog_appears_in_help(self):
        r = run_lc("--help")
        self.assertIn("worklog", r.stdout)


class TestCadenceStepDTO(unittest.TestCase):
    """Verifies that the CLI DTO emitted by lc show / lc claim includes 'since'."""

    def setUp(self):
        _fake_setUp(self)

    def test_show_cadence_task_includes_since(self):
        tid = create_owned_step(self.store, "trend: window", stage="audit", role="agent")
        self.store.update_metadata(tid, {"since": "2025-12-01", "fired_at": "2026-01-01"})
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["fired_at"], "2026-01-01")

    def test_claim_cadence_task_includes_since(self):
        tid = create_owned_step(self.store, "trend: window", stage="audit", role="agent")
        self.store.update_metadata(tid, {"since": "2025-12-01", "fired_at": "2026-01-01"})
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["id"], tid)
        self.assertEqual(d["fired_at"], "2026-01-01")


class TestRunReadSurface(unittest.TestCase):
    RUN_FIELDS_A_STEP_READS = (
        "phase", "pass", "branch", "pr",
        "comments_handled_through", "comments_dispatched_through", "state",
    )

    def setUp(self):
        _fake_setUp(self)

    def _item_with_a_run(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        pid = self.store.open_pass(item)
        rid = self.store.open_run(item, pid, None)
        self.store.set_comments_handled_through(rid, "1500.0")
        return item, step

    def test_show_surfaces_every_run_field_a_step_reads(self):
        item, _step = self._item_with_a_run()
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        run = json.loads(out)["runs"][0]
        for field in self.RUN_FIELDS_A_STEP_READS:
            self.assertIn(field, run, "lc show dropped run field: %s" % field)
        self.assertEqual(run["comments_handled_through"], "1500.0")

    def test_claim_surfaces_every_run_field_a_step_reads(self):
        self._item_with_a_run()
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        run = json.loads(out)["runs"][0]
        for field in self.RUN_FIELDS_A_STEP_READS:
            self.assertIn(field, run, "lc claim dropped run field: %s" % field)
        self.assertEqual(run["comments_handled_through"], "1500.0")


class TestShowSurfacesSessionId(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_show_surfaces_a_recorded_session_id(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        self.store.add_artifact(step, "session-id", "sess-abc-123", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["session_id"], "sess-abc-123")

    def test_show_omits_session_id_when_none_recorded(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("session_id", json.loads(out))

    def test_show_on_an_item_never_surfaces_session_id(self):
        item = self.store.create_item("an item", "a description")
        self.store.create_step(stage="build", role="agent", item=item)
        self.store.add_artifact(item, "session-id", "sess-on-item", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("session_id", json.loads(out))

    def test_replace_artifact_overwrites_the_prior_session_id(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        self.store.add_artifact(step, "session-id", "sess-old", internal=True)
        self.store.replace_artifact(step, "session-id", "sess-new", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["session_id"], "sess-new")

    def test_claim_also_surfaces_a_prior_session_id(self):
        item = self.store.create_item("an item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        self.store.add_artifact(step, "session-id", "sess-prior", internal=True)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["session_id"], "sess-prior")


class TestShowSurfacesGuidanceRecord(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def _step(self):
        item = self.store.create_item("an item", "a description")
        return item, self.store.create_step(stage="build", role="agent", item=item)

    def test_show_surfaces_delivered_and_skipped_ids_as_lists(self):
        _, step = self._step()
        self.store.replace_artifact(step, "guidance-delivered", "a/b\nc", internal=True)
        self.store.replace_artifact(step, "guidance-skipped", "d", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["guidance_delivered"], ["a/b", "c"])
        self.assertEqual(data["guidance_skipped"], ["d"])

    def test_an_empty_record_is_an_empty_list_not_absent(self):
        _, step = self._step()
        self.store.replace_artifact(step, "guidance-delivered", "", internal=True)
        self.store.replace_artifact(step, "guidance-skipped", "", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual((data["guidance_delivered"], data["guidance_skipped"]), ([], []))

    def test_neither_field_appears_without_a_record(self):
        _, step = self._step()
        rc, out, err = call(_cli_mod.cmd_show, step)
        data = json.loads(out)
        self.assertNotIn("guidance_delivered", data)
        self.assertNotIn("guidance_skipped", data)

    def test_show_lists_every_step_artifact_internal_ones_included(self):
        _, step = self._step()
        self.store.replace_artifact(step, "session-id", "sess-1", internal=True)
        self.store.add_artifact(step, "guidance-cited", "a", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        arts = {a["type"]: a for a in json.loads(out)["artifacts"]}
        self.assertEqual(arts["session-id"]["value"], "sess-1")
        self.assertTrue(arts["guidance-cited"]["internal"])

    def test_a_step_without_artifacts_shows_an_empty_list(self):
        _, step = self._step()
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(json.loads(out)["artifacts"], [])

    def test_an_item_keeps_its_own_artifacts(self):
        item, step = self._step()
        self.store.add_artifact(item, "note", "n")
        self.store.add_artifact(step, "guidance-cited", "a", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual([a["type"] for a in json.loads(out)["artifacts"]], ["note"])

    def test_an_item_never_surfaces_the_fields(self):
        item, _ = self._step()
        self.store.replace_artifact(item, "guidance-delivered", "a", internal=True)
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertNotIn("guidance_delivered", json.loads(out))

    def test_claim_surfaces_the_record_of_a_prior_spawn(self):
        _, step = self._step()
        self.store.replace_artifact(step, "guidance-delivered", "a", internal=True)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["guidance_delivered"], ["a"])


class TestShowAndClaimAgreeOnSharedFields(unittest.TestCase):
    SHARED_KEYS = (
        "id", "item", "title", "stage", "pass", "role", "state", "claimed_by",
        "park", "runs", "workflow", "workflow_resolved", "workflow_source", "workflow_error",
    )

    def setUp(self):
        _fake_setUp(self)

    def test_claim_then_show_agree_on_every_shared_key(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        self.store.create_step(stage="build", role="agent", item=item)
        _, claim_out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(err, "")
        claimed = json.loads(claim_out)
        _, show_out, err = call(_cli_mod.cmd_show, claimed["id"])
        self.assertEqual(err, "")
        shown = json.loads(show_out)
        for key in self.SHARED_KEYS:
            self.assertEqual(claimed.get(key), shown.get(key), "field %r diverged" % key)


class TestNodeDTOReadSurface(unittest.TestCase):
    AGENT_CONSUMED_FIELDS = (
        "id", "item", "stage", "state", "notes", "watched_step",
        "park", "fired_at", "closed_at",
    )

    def setUp(self):
        _fake_setUp(self)

    def _make_task(self):
        item = self.store.create_item("an item", "a description")
        tid = self.store.create_step(stage="build", role="agent", item=item)
        self.store.update_metadata(tid, {"reason": "oops", "needs": "decide"})
        return tid

    def test_show_surfaces_agent_consumed_fields(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        for field in self.AGENT_CONSUMED_FIELDS:
            self.assertIn(field, d, "lc show dropped field: %s" % field)

    def test_claim_surfaces_agent_consumed_fields(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["id"], tid)
        for field in self.AGENT_CONSUMED_FIELDS:
            self.assertIn(field, d, "lc claim dropped field: %s" % field)
        self.assertEqual(d["workflow_config"], {})

    def test_show_surfaces_the_blockers_of_an_item_gated_through_its_entry_step(self):
        blocker = self.store.create_item("blocker", "a description")
        blocker_step = self.store.create_step(stage="build", role="agent", item=blocker)
        item = self.store.create_item("gated", "a description")
        gated = self.store.create_step(stage="build", role="agent", item=item)
        self.store.dep_add(gated, blocker_step)
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        shown = json.loads(out)
        self.assertEqual(shown["blocked_by"], [blocker_step])
        self.assertEqual(shown["deps"], 1)
        self.store.complete_node(blocker_step, "done")
        rc, out, err = call(_cli_mod.cmd_show, item)
        shown = json.loads(out)
        self.assertEqual(shown["blocked_by"], [])
        self.assertEqual(shown["deps"], 0)

    def test_show_lists_an_items_steps(self):
        item = self.store.create_item("an item", "a description")
        tid = self.store.create_step(stage="build", role="agent", item=item)
        self.store.complete_node(tid, "done")
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            json.loads(out)["steps"],
            [{"id": tid, "stage": "build", "state": "done", "outcome": "done"}],
        )

    def test_show_surfaces_the_steps_api_call_count(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        self.assertIn("usage_api_calls", json.loads(out))
        self.assertIsNone(json.loads(out)["usage_api_calls"])
        self.store.record_gh_calls("sp-1", tid, 3)
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(json.loads(out)["usage_api_calls"], 3)

    def test_show_surfaces_the_steps_effort(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        self.assertIn("effort", json.loads(out))
        self.assertIsNone(json.loads(out)["effort"])
        self.store.set_effort(tid, "low")
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(json.loads(out)["effort"], "low")

    STEP_MODEL_FIELDS = (
        "inputs", "outputs", "records", "detail", "detail_presents", "report",
        "previous_step", "log",
    )

    def test_show_and_claim_surface_the_step_model_fields(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        shown = json.loads(out)
        for field in self.STEP_MODEL_FIELDS:
            self.assertIn(field, shown, "lc show dropped field: %s" % field)
        self.assertEqual(set(shown["outputs"]), {"report", "artifacts"})
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        claimed = json.loads(out)
        for field in self.STEP_MODEL_FIELDS:
            self.assertIn(field, claimed, "lc claim dropped field: %s" % field)
        self.assertTrue(claimed["inputs"]["frozen"])

    def test_show_on_an_item_returns_outputs(self):
        item = self.store.create_item("an item", "a description")
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["outputs"], {"artifacts": []})

    def test_show_and_claim_surface_routes_as_an_object(self):
        tid = self._make_task()
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        self.assertIsInstance(json.loads(out)["routes"], dict)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertIsInstance(json.loads(out)["routes"], dict)


class TestAdmittedCommentsSurfaceOnClaim(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_the_admitted_comments_artifact_appears_in_claim_output(self):
        item = self.store.create_item("an item", "a description")
        tid = self.store.create_step(stage="handle-feedback", role="agent", item=item)
        self.store.add_artifact(
            tid, "admitted-comments", "inline:11\nmention:12", internal=True)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["id"], tid)
        found = [a for a in d["artifacts"] if a["type"] == "admitted-comments"]
        self.assertEqual([a["value"] for a in found], ["inline:11\nmention:12"])


class TestTrustedAuthorsSurfaceOnClaim(unittest.TestCase):
    _METAS = {"code-await-merge": {"step": "code-await-merge", "phase": "code"}}

    def setUp(self):
        _fake_setUp(self)
        write_workflow(self.root, self._METAS)
        self.item = self.store.create_item(
            "item", "a description", workflow="%s@%s" % (_DEFAULT_WORKFLOW, _SHA)
        )
        self.pid = self.store.open_pass(self.item)

    def _claim_step_with_pr(self, pr):
        rid = self.store.open_run(self.item, self.pid, "code")
        if pr:
            self.store.set_pr(rid, pr)
        self.store.create_step(stage="code-await-merge", role="agent", item=self.item)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        return [a["value"] for a in json.loads(out)["artifacts"] if a["type"] == "trusted-authors"]

    def _configure(self, line):
        cfg = write_config(projects=self.root, specs=self.root)
        with open(cfg, "a") as f:
            f.write(line + "\n")
        inject_container(self, store=self.store, home=self.root, config_path=cfg)

    def test_claim_carries_the_casefolded_trusted_authors_one_per_line(self):
        self._configure("trusted-authors: Ken Reviewer-Bot")
        found = self._claim_step_with_pr("https://example.com/pr/code")
        self.assertEqual(found, ["ken\nreviewer-bot"])

    def test_claim_carries_none_when_trusted_authors_is_unset(self):
        self.assertEqual(self._claim_step_with_pr("https://example.com/pr/code"), [])

    def test_claim_carries_none_when_the_phase_run_has_no_pr(self):
        self._configure("trusted-authors: ken")
        self.assertEqual(self._claim_step_with_pr(None), [])


class TestResumeFieldsSurfaceOnShow(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_show_surfaces_the_park(self):
        tid = create_owned_step(self.store, "build: t", stage="build", role="human")
        self.store.update_metadata(tid, {"reason": "oops", "tried": "a,b", "needs": "decide"})
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        park = json.loads(out)["park"]
        self.assertEqual(
            (park["reason"], park["tried"], park["needs"]), ("oops", "a,b", "decide")
        )


class TestWorkflowFieldNeverGoesMissing(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)

    def test_show_includes_workflow_key_when_unset(self):
        tid = create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_show, tid)
        self.assertEqual(rc, 0, err)
        self.assertIn("workflow", json.loads(out))

    def test_claim_includes_workflow_key_when_unset(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        self.assertIn("workflow", json.loads(out))

    def test_status_json_includes_workflow_key_when_unset(self):
        create_owned_step(self.store, "build: t", stage="build", role="agent")
        rc, out, err = call(_cli_mod.cmd_status, "--json")
        self.assertEqual(rc, 0, err)
        lanes = json.loads(out)
        nodes = [n for lane in lanes.values() for n in lane]
        self.assertTrue(nodes)
        for n in nodes:
            self.assertIn("item", n)


class TestShowSurfacesWorkflowResolution(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_own_explicit_workflow_resolves_and_sources_to_itself(self):
        item = self.store.create_item("item", "a description", workflow="%s@%s" % (_DEFAULT_WORKFLOW, _SHA))
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        pin = "%s@%s" % (_DEFAULT_WORKFLOW, _SHA)
        self.assertEqual(d["workflow"], pin)
        self.assertEqual(d["workflow_resolved"], pin)
        self.assertEqual(d["workflow_source"], item)
        self.assertIsNone(d["workflow_error"])

    def test_inherited_workflow_sources_to_the_item_not_the_step(self):
        item = self.store.create_item("item", "a description", workflow="%s@%s" % (_DEFAULT_WORKFLOW, _SHA))
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["workflow"], "%s@%s" % (_DEFAULT_WORKFLOW, _SHA))
        self.assertEqual(d["workflow_resolved"], "%s@%s" % (_DEFAULT_WORKFLOW, _SHA))
        self.assertEqual(d["workflow_source"], item)

    def test_nothing_set_anywhere_is_all_null(self):
        item = self.store.create_item("item", "a description")
        rc, out, err = call(_cli_mod.cmd_show, item)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertIsNone(d["workflow"])
        self.assertIsNone(d["workflow_resolved"])
        self.assertIsNone(d["workflow_source"])

    def test_broken_inherited_selector_reports_the_owner_and_the_error(self):
        item = self.store.create_item("item", "a description", workflow="ghost/whatever")
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertIsNone(d["workflow_resolved"])
        self.assertEqual(d["workflow_source"], item)
        self.assertIsNotNone(d["workflow_error"])


class TestValidOutcomesOnTheReadSurface(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def _audit_step(self):
        batch = self.store.create_item("batch", "a description")
        self.store.label_add(batch, "retro-origin")
        return self.store.create_step(stage="audit", role="agent", item=batch)

    def test_show_lists_the_declared_outcomes_of_an_engine_step(self):
        rc, out, err = call(_cli_mod.cmd_show, self._audit_step())
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["valid_outcomes"], ["findings", "clean"])

    def test_show_lists_the_routed_outcomes_of_a_workflow_step(self):
        item = self.store.create_item("item", "a description", workflow="%s@%s" % (_DEFAULT_WORKFLOW, _SHA))
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        self.assertIsInstance(json.loads(out)["valid_outcomes"], list)

    def test_show_lists_nothing_for_a_step_with_no_workflow(self):
        item = self.store.create_item("item", "a description")
        step = self.store.create_step(stage="build", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["valid_outcomes"], [])

    def test_done_refuses_an_undeclared_engine_outcome_and_leaves_the_step_open(self):
        step = self._audit_step()
        rc, out, err = call(_cli_mod.cmd_done, step, "bogus")
        self.assertNotEqual(rc, 0)
        self.assertIn("findings", err)
        self.assertIn("clean", err)
        self.assertNotEqual(self.store.get_node(step).state, "done")


class TestShowSurfacesPhaseAndPr(unittest.TestCase):
    _METAS = {
        "spec-await-merge": {"step": "spec-await-merge", "phase": "spec"},
        "code-await-merge": {"step": "code-await-merge", "phase": "code"},
    }

    def setUp(self):
        _fake_setUp(self)
        write_workflow(self.root, self._METAS)
        self.item = self.store.create_item(
            "item", "a description", workflow="%s@%s" % (_DEFAULT_WORKFLOW, _SHA)
        )
        self.pid = self.store.open_pass(self.item)

    def _open_run(self, phase, pr=None):
        rid = self.store.open_run(self.item, self.pid, phase)
        if pr:
            self.store.set_pr(rid, pr)
        return rid

    def test_step_in_code_phase_gets_its_own_phase_and_pr(self):
        self._open_run("spec", "https://example.com/pr/spec")
        self._open_run("code", "https://example.com/pr/code")
        step = self.store.create_step(stage="code-await-merge", role="human", item=self.item
        )
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["phase"], "code")
        self.assertEqual(d["pr"], "https://example.com/pr/code")

    def test_sibling_step_in_spec_phase_gets_the_spec_run(self):
        self._open_run("spec", "https://example.com/pr/spec")
        self._open_run("code", "https://example.com/pr/code")
        step = self.store.create_step(stage="spec-await-merge", role="human", item=self.item
        )
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["phase"], "spec")
        self.assertEqual(d["pr"], "https://example.com/pr/spec")

    def test_step_with_no_workflow_anywhere_gets_neither_key(self):
        item = self.store.create_item("item", "a description")
        step = self.store.create_step(stage="code-await-merge", role="human", item=item
        )
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertNotIn("phase", d)
        self.assertNotIn("pr", d)

    def test_phase_present_without_a_pr_when_the_run_has_none_set(self):
        self._open_run("code")
        step = self.store.create_step(stage="code-await-merge", role="human", item=self.item
        )
        rc, out, err = call(_cli_mod.cmd_show, step)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["phase"], "code")
        self.assertNotIn("pr", d)

    def test_bare_item_with_a_legacy_unphased_run_gets_neither_key(self):
        self._open_run(None, "https://example.com/pr/legacy")
        rc, out, err = call(_cli_mod.cmd_show, self.item)
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertNotIn("phase", d)
        self.assertNotIn("pr", d)


class TestClaimConfigReadSurface(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self)
        _steps_dir(self.root).mkdir(parents=True, exist_ok=True)
        (_steps_dir(self.root) / "watch-pr.md").write_text(
            "---\nmodel: sonnet\naccepts:\n  pr: required\nci-wait: 15m\n---\n# Watch-PR\n"
        )
        write_workflow(self.root, {}, entry="watch-pr")

    def test_claim_surfaces_config_ci_wait(self):
        item = self.store.create_item("st", "a description", workflow="lightcycle/spec-driven@%s" % _SHA)
        self.store.add_artifact(item, "pr", "https://github.com/x/y/pull/1")
        self.store.create_step(stage="watch-pr", role="agent", item=item)
        rc, out, err = call(_cli_mod.cmd_claim, "agent")
        self.assertEqual(rc, 0, err)
        d = json.loads(out)
        self.assertEqual(d["config"], {"ci-wait": "15m"})


class TestWorktreePushTarget(unittest.TestCase):
    def setUp(self):
        self.parent = tempfile.mkdtemp()
        self.repo = make_repo(self.parent, "app")
        self.addCleanup(shutil.rmtree, self.parent, True)

    def _svc(self, store):
        parent = self.parent

        class _Fs:
            def worktrees_dir(self, root):
                return os.path.join(root, ".worktrees")

            def ensure_worktrees_ignored(self, root):
                pass

        class _Cfg:
            def projects_root(self):
                return parent

            def engine_root(self):
                return parent

            def worktree_retries(self):
                return 2

            def worktree_retry_sleep(self):
                return 0.1

        return WorktreeService(store, GitAdapter(), _Fs(), _Cfg(), scaffold=ScaffoldAdapter(), flow=NoFlow())

    def _git(self, path, *args):
        return subprocess.run(["git", "-C", path] + list(args),
                              capture_output=True, text=True)

    def _make_store(self, branch="feat/my-feat"):
        store = FakeStore()
        store.add_project("acme/app", local_path=self.repo)
        sid = store.create_item("my-feat", "a description", workflow="lightcycle/spec-driven")
        store.add_artifact(sid, "repo", "app")
        rid = store.open_run(sid, store.open_pass(sid), None)
        store.set_branch(rid, branch)
        return store, sid

    def test_branch_tracking_targets_feature_not_main(self):
        store, sid = self._make_store()
        ws = self._svc(store).ensure(store.get_node(sid))
        self.assertIsNotNone(ws)

        remote = self._git(self.repo, "config", "branch.feat/my-feat.remote").stdout.strip()
        merge = self._git(self.repo, "config", "branch.feat/my-feat.merge").stdout.strip()
        self.assertEqual(remote, "origin")
        self.assertEqual(merge, "refs/heads/feat/my-feat")

    def test_bare_force_push_lands_on_feature_branch(self):
        store, sid = self._make_store()
        ws = self._svc(store).ensure(store.get_node(sid))
        self.assertIsNotNone(ws)

        (Path(ws) / "f.txt").write_text("hello")
        git_in(ws, "add", "f.txt")
        git_in(ws, "commit", "-m", "wip")

        r = subprocess.run(["git", "push", "--force-with-lease"],
                           cwd=ws, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

        ls = self._git(self.repo, "ls-remote", "--heads", "origin").stdout
        self.assertIn("refs/heads/feat/my-feat", ls)

        remote_feat_sha = self._git(self.repo, "rev-parse",
                                    "origin/feat/my-feat").stdout.strip()
        ws_head_sha = self._git(ws, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(remote_feat_sha, ws_head_sha)

        remote_main_sha = self._git(self.repo, "rev-parse", "origin/main").stdout.strip()
        self.assertNotEqual(remote_main_sha, ws_head_sha)

    def test_second_bare_force_push_after_amend_updates_feature_branch(self):
        store, sid = self._make_store()
        ws = self._svc(store).ensure(store.get_node(sid))
        self.assertIsNotNone(ws)

        (Path(ws) / "f.txt").write_text("v1")
        git_in(ws, "add", "f.txt")
        git_in(ws, "commit", "-m", "first")
        subprocess.run(["git", "push", "--force-with-lease"], cwd=ws,
                       check=True, capture_output=True)

        (Path(ws) / "f.txt").write_text("v2")
        git_in(ws, "add", "f.txt")
        git_in(ws, "commit", "--amend", "--no-edit")

        r = subprocess.run(["git", "push", "--force-with-lease"],
                           cwd=ws, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

        remote_sha = self._git(self.repo, "rev-parse",
                               "origin/feat/my-feat").stdout.strip()
        local_sha = self._git(ws, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(remote_sha, local_sha)


class TestWorkflowSelection(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)
        (_workflows_dir(self.root) / "solo.md").write_text(
            "entry: build\n\nnodes:\n  build  coder\n"
        )

    def _file(self, spec, workflow, *args):
        _, out, err = call(_file_compat, spec, "--workflow", workflow, *args)
        return out.strip()

    def _build_task(self, item):
        return next(
            t for t in self.store.all_nodes()
            if t.type == "step" and t.item == item and t.stage == "build"
        )

    def _open_successor_steps(self, item):
        return {
            t.stage for t in self.store.all_nodes()
            if t.type == "step" and t.item == item and t.stage != "build"
        }

    def test_two_items_route_by_their_own_workflow(self):
        std_item = self._file("A.md", "lightcycle/spec-driven")
        solo_item = self._file("B.md", "lightcycle/solo")

        call(_cli_mod.cmd_done, self._build_task(std_item).id, "done")
        self.assertIn("review", self._open_successor_steps(std_item))

        call(_cli_mod.cmd_done, self._build_task(solo_item).id, "done")
        self.assertEqual(self._open_successor_steps(solo_item), set())

    def test_file_derives_entry_step_from_the_workflow(self):
        item = self._file("A.md", "lightcycle/spec-driven")
        self.assertEqual(self._build_task(item).stage, "build")

    def test_activation_pins_the_resolved_workflow_onto_the_item(self):
        item = self._file("A.md", "lightcycle/solo")
        self.assertEqual(self.store.get_node(item).workflow, "lightcycle/solo@%s" % _SHA)

class TestSetWorkflow(unittest.TestCase):
    def setUp(self):
        _fake_setUp(self, steps=True)

    def test_new_item_with_workflow_stores_the_bare_selector_unresolved(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--workflow", _DEFAULT_WORKFLOW, "--description", "a description")
        item = item.strip()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.store.get_node(item).workflow, _DEFAULT_WORKFLOW)

    def test_set_workflow_resolves_to_a_pin_and_prints_it(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", _DEFAULT_WORKFLOW)
        pin = "%s@%s" % (_DEFAULT_WORKFLOW, _SHA)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), pin)
        self.assertEqual(self.store.get_node(item).workflow, pin)

    def test_set_workflow_unknown_name_fails_and_does_not_store(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, out, err = call(
            _cli_mod.cmd_set, item, "--workflow", "lightcycle/does-not-exist")
        self.assertNotEqual(rc, 0)
        self.assertIn("does-not-exist", err)
        self.assertIsNone(self.store.get_node(item).workflow)

    def test_set_workflow_unpulled_origin_fails_and_does_not_store(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", "ghost/whatever")
        self.assertNotEqual(rc, 0)
        self.assertIn("ghost", err)
        self.assertIsNone(self.store.get_node(item).workflow)

    def test_activating_with_an_unknown_workflow_fails_cleanly_instead_of_crashing(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, out, err = call(
            _cli_mod.cmd_set, item, "--state", "active", "--workflow", "lightcycle/does-not-exist")
        self.assertNotEqual(rc, 0)
        self.assertIn("does-not-exist", err)
        self.assertEqual(self.store.get_node(item).state, "backlogged")

    def test_set_workflow_overwriting_an_active_items_pin_still_resolves(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--workflow", "lightcycle/spec-driven", "--description", "a description")
        item = item.strip()
        rc, _, err = call(_cli_mod.cmd_set, item, "--state", "active")
        self.assertEqual(rc, 0, err)
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", _DEFAULT_WORKFLOW)
        pin = "%s@%s" % (_DEFAULT_WORKFLOW, _SHA)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), pin)
        self.assertEqual(self.store.get_node(item).workflow, pin)

    def test_set_workflow_resolved_pin_survives_the_next_complete(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, step_id, err = call(
            _cli_mod.cmd_set, item, "--state", "active", "--workflow", _DEFAULT_WORKFLOW)
        self.assertEqual(rc, 0, err)
        step_id = step_id.strip()
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", _DEFAULT_WORKFLOW)
        self.assertEqual(rc, 0, err)
        rc, out, err = call(_cli_mod.cmd_done, step_id, "done")
        self.assertEqual(rc, 0, err)
        self.assertTrue(
            any(
                t.stage == "review" for t in self.store.all_nodes()
                if t.type == "step" and t.item == item
            )
        )

    def test_set_workflow_rejects_an_unqualified_name(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--description", "a description")
        item = item.strip()
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", "solo")
        self.assertNotEqual(rc, 0)
        self.assertIn("fully qualified", err)
        self.assertIsNone(self.store.get_node(item).workflow)

    def test_set_workflow_on_an_unknown_id_fails_cleanly(self):
        rc, out, err = call(_cli_mod.cmd_set, "no-such-id", "--workflow", _DEFAULT_WORKFLOW)
        self.assertEqual(rc, 1, err)
        self.assertIn("unknown node", err)

    def test_repointing_an_item_with_no_shadowing_descendants_warns_nothing(self):
        rc, item, err = call(_cli_mod.cmd_new, "item", "--project", "app", "an item", "--workflow", "lightcycle/spec-driven", "--description", "a description")
        item = item.strip()
        rc, out, err = call(_cli_mod.cmd_set, item, "--workflow", _DEFAULT_WORKFLOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
