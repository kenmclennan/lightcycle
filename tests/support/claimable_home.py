import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.realpath(__file__))
_ENGINE = os.path.dirname(os.path.dirname(_HERE))
_LC = os.path.join(_ENGINE, "bin", "lc")
_FAKE_GH = os.path.join(_HERE, "fake_gh")
_DEFAULT_BUNDLE = os.path.join(_HERE, "library")

_IDENTITY = {
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "user.name",
    "GIT_CONFIG_VALUE_0": "lc-throwaway",
    "GIT_CONFIG_KEY_1": "user.email",
    "GIT_CONFIG_VALUE_1": "lc@throwaway.invalid",
}


class LiveHomeRefused(Exception):
    pass


def _live_paths():
    paths = []
    live = os.environ.get("LC_HOME")
    if live:
        paths.append(os.path.realpath(live))
    real_home = os.environ.get("LC_TEST_REAL_HOME") or os.path.expanduser("~")
    paths.append(os.path.realpath(os.path.join(real_home, ".lightcycle")))
    return paths


def _within(path, parent):
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _refuse_live(root):
    target = os.path.realpath(root)
    for live in _live_paths():
        if _within(target, live) or _within(live, target):
            raise LiveHomeRefused(
                "refusing to build a throwaway home at %s: it overlaps the live home %s"
                % (target, live)
            )


def _run(cmd, env, cwd):
    r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise AssertionError(
            "%s exited %d: %s" % (" ".join(cmd), r.returncode, r.stderr.strip())
        )
    return r


def _git_repo(path, env, *, self_origin):
    os.makedirs(path, exist_ok=True)
    _run(["git", "init", "-q", "-b", "main", path], env, path)
    _run(["git", "-C", path, "commit", "-q", "--allow-empty", "-m", "init"], env, path)
    if self_origin:
        _run(["git", "-C", path, "remote", "add", "origin", path], env, path)


class ClaimableHome:
    def __init__(self, root, home, env):
        self.root = root
        self.home = home
        self.env = env

    @classmethod
    def build(cls, root=None, *, bundle=None, origin="lightcycle"):
        if root is None:
            root = tempfile.mkdtemp(prefix="lc-claimable-")
        else:
            _refuse_live(root)
            os.makedirs(root, exist_ok=True)
        root = os.path.realpath(root)
        _refuse_live(root)
        home = os.path.join(root, "home")
        fake_home = os.path.join(root, "HOME")
        os.makedirs(fake_home, exist_ok=True)
        env = {
            "LC_HOME": home,
            "HOME": fake_home,
            "PATH": os.pathsep.join(
                [_FAKE_GH, os.environ.get("PATH", "/usr/bin:/bin")]
            ),
            **_IDENTITY,
        }
        built = cls(root, home, env)
        built._seed(bundle or _DEFAULT_BUNDLE, origin)
        return built

    def _seed(self, bundle, origin):
        root, env = self.root, self.env
        _run([sys.executable, _LC, "init"], env, root)
        clone = os.path.join(root, "clone")
        _git_repo(clone, env, self_origin=False)
        _run(
            [sys.executable, _LC, "project", "add", "acme/demo", "--shortcode", "DM",
             "--path", clone],
            env, root,
        )
        _git_repo(os.path.join(self.home, "specs"), env, self_origin=True)
        bundle_copy = os.path.join(root, "bundle")
        shutil.copytree(
            bundle, bundle_copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git")
        )
        _run(["git", "init", "-q", "-b", "main", bundle_copy], env, root)
        _run(["git", "-C", bundle_copy, "add", "-A"], env, root)
        _run(["git", "-C", bundle_copy, "commit", "-q", "-m", "bundle"], env, root)
        _run(
            [sys.executable, _LC, "workflow", "add", bundle_copy, "--name", origin],
            env, root,
        )
        self.origin = origin

    def lc(self, *args):
        return subprocess.run(
            [sys.executable, _LC, *args],
            env=self.env, cwd=self.root, capture_output=True, text=True,
        )

    def file_item(self, title, *, description="x", workflow=None):
        workflow = workflow or "%s/spec-driven" % self.origin
        made = self.lc(
            "new", "item", title, "--description", description,
            "--workflow", workflow, "--repo", "acme/demo",
        )
        if made.returncode != 0:
            raise AssertionError("lc new item failed: %s" % made.stderr.strip())
        item = _item_id(made.stdout)
        active = self.lc("set", item, "--state", "active")
        if active.returncode != 0:
            raise AssertionError("lc set %s --state active failed: %s" % (item, active.stderr.strip()))
        return item


def _item_id(stdout):
    text = stdout.strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict) and data.get("id"):
            return data["id"]
    except ValueError:
        pass
    for token in text.replace(":", " ").split():
        if token.startswith("DM-"):
            return token.strip(".,'\"")
    raise AssertionError("no item id in lc new output: %s" % text)


def shell_lines(home):
    lines = ["export %s=%s" % (k, shlex.quote(v)) for k, v in home.env.items()]
    names = {"LC_CONFIG", "LC_WORKER", "LC_ROLE", "LC_SPAWNID"}
    names.update(k for k in os.environ if k.startswith("LC_"))
    names.difference_update(home.env)
    lines.append("unset %s" % " ".join(sorted(names)))
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(prog="claimable_home.py")
    parser.add_argument("--bundle")
    parser.add_argument("--origin", default="lightcycle")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    try:
        home = ClaimableHome.build(args.root, bundle=args.bundle, origin=args.origin)
    except (LiveHomeRefused, AssertionError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("\n".join(shell_lines(home)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
