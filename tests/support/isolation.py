import atexit
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import lightcycle.cli as cli
from lightcycle.config import Config
from lightcycle.container import Container
from tests.support.fake_gh_shim import FakeGhShim

REPO_ROOT = Path(__file__).resolve().parents[2]


def engine_lc_outside_any_worktree():
    dst = tempfile.mkdtemp()
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(
        str(REPO_ROOT / "lightcycle"), os.path.join(dst, "lightcycle"), ignore=ignore
    )
    shutil.copytree(str(REPO_ROOT / "bin"), os.path.join(dst, "bin"), ignore=ignore)
    return os.path.join(dst, "bin", "lc")


class FrozenEnvironError(Exception):
    pass


class _GuardedEnviron(Mapping):
    def __init__(self, overrides):
        self._overrides = dict(overrides)
        self._baseline = dict(os.environ)

    def __getitem__(self, key):
        if key in self._overrides:
            return self._overrides[key]
        current = os.environ.get(key)
        if current != self._baseline.get(key):
            raise FrozenEnvironError(
                "os.environ[%r] changed after inject_container built this config; "
                "pass extra_env to inject_container instead of mutating os.environ" % key
            )
        raise KeyError(key)

    def __iter__(self):
        return iter(self._overrides)

    def __len__(self):
        return len(self._overrides)


_template_repo = []


def _git(path, *args):
    subprocess.run(["git", "-C", path, *args], check=True)


def _build_template_repo():
    path = tempfile.mkdtemp(prefix="lc-template-repo-")
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    subprocess.run(["git", "init", "-q", path], check=True)
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    _git(path, "remote", "add", "origin", path)
    return path


def make_syncable_git_repo(path):
    if not _template_repo:
        _template_repo.append(_build_template_repo())
    template = _template_repo[0]
    shutil.copytree(os.path.join(template, ".git"), os.path.join(path, ".git"))
    config = Path(path, ".git", "config")
    config.write_text(config.read_text().replace(template, path))


def inject_container(test, *, store, home, config_path, extra_env=None, github=None, clock=None):
    overrides = {"LC_HOME": home, "LC_CONFIG": config_path}
    if extra_env:
        overrides.update(extra_env)
    config = Config(environ=_GuardedEnviron(overrides))
    if hasattr(store, "bind_config"):
        store.bind_config(config)
    orig = cli._container
    extra = {} if clock is None else {"clock": clock}
    cli.set_container(
        Container(store=store, config=config, github=github, gh_shim=FakeGhShim(), **extra))
    if hasattr(test, "addCleanup"):
        test.addCleanup(lambda: cli.set_container(orig))
    return config
