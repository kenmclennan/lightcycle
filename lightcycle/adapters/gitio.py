import os
import subprocess
import sys
import time

from lightcycle.adapters.process_group import run_in_group
from lightcycle.ports.git import GitOutcome, GitPort, GitReadError, WorktreeEntry

_GIT_TIMEOUT_SECONDS = 30


_NO_UPSTREAM = "no upstream configured"
_NO_BRANCH = "HEAD does not point to a branch"
_PRUNED_UPSTREAM = "ambiguous argument '@{upstream}': unknown revision or path"


def git(root, *args):
    cmd = ["git", "-C", root, *args]
    try:
        return run_in_group(cmd, capture_output=True, text=True, timeout=_GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd, returncode=124, stdout="",
            stderr="git timed out after %ds" % _GIT_TIMEOUT_SECONDS,
        )


def git_bytes(root, *args):
    cmd = ["git", "-C", root, *args]
    try:
        return run_in_group(cmd, capture_output=True, timeout=_GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd, returncode=124, stdout=b"",
            stderr=b"git timed out after %d seconds" % _GIT_TIMEOUT_SECONDS,
        )


def git_ok(root, *args):
    return git(root, *args).returncode == 0


def is_git_repo(root):
    return git_ok(root, "rev-parse", "--git-dir")


def is_repo_root(root):
    dotgit = os.path.join(root, ".git")
    return os.path.isdir(dotgit) or os.path.isfile(dotgit)


def remote_url(root):
    if not is_git_repo(root):
        raise GitReadError("cannot read remote: %s is not a readable git repo" % root)
    proc = git(root, "remote", "get-url", "origin")
    if proc.returncode != 0:
        if "No such remote" in proc.stderr:
            return None
        raise GitReadError("git remote get-url failed in %s: %s" % (root, proc.stderr.strip()))
    return proc.stdout.strip()


def branch_exists(root, branch):
    if not is_git_repo(root):
        raise GitReadError("cannot check branch %r: %s is not a readable git repo" % (branch, root))
    return git_ok(root, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch)


def worktree_base(root):
    if not is_git_repo(root):
        raise GitReadError("cannot read worktree base: %s is not a readable git repo" % root)
    head = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip():
        ref = head.stdout.strip()
        if git_ok(root, "rev-parse", "--verify", "--quiet", "refs/remotes/" + ref):
            return ref
    for ref in ("origin/main", "origin/master"):
        if git_ok(root, "rev-parse", "--verify", "--quiet", "refs/remotes/" + ref):
            return ref
    return None


def clone(url, dest):
    os.makedirs(os.path.dirname(dest.rstrip(os.sep)) or ".", exist_ok=True)
    try:
        proc = run_in_group(
            ["git", "clone", "--quiet", url, dest], capture_output=True, text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0


def clone_identity(identity, dest):
    os.makedirs(os.path.dirname(dest.rstrip(os.sep)) or ".", exist_ok=True)
    try:
        proc = run_in_group(
            ["gh", "repo", "clone", identity, dest], capture_output=True, text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0


def remove_worktree(root, path):
    proc = git(root, "worktree", "remove", "--force", path)
    if proc.returncode != 0:
        if "is not a working tree" in proc.stderr and not os.path.exists(path):
            return
        raise GitReadError("git worktree remove failed in %s: %s" % (root, proc.stderr.strip()))
    pruned = git(root, "worktree", "prune")
    if pruned.returncode != 0:
        raise GitReadError("git worktree prune failed in %s: %s" % (root, pruned.stderr.strip()))


def delete_branch(root, branch):
    if not branch_exists(root, branch):
        return
    proc = git(root, "branch", "-D", branch)
    if proc.returncode != 0:
        raise GitReadError(
            "git branch -D %s failed in %s: %s" % (branch, root, proc.stderr.strip())
        )


def delete_remote_branch(root, branch):
    proc = git(root, "push", "origin", "--delete", branch)
    if proc.returncode == 0 or "remote ref does not exist" in proc.stderr:
        return GitOutcome(ok=True)
    return GitOutcome(ok=False, detail=proc.stderr.strip())


def worktree_registered(root, path):
    proc = git(root, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        raise GitReadError("git worktree list failed in %s: %s" % (root, proc.stderr.strip()))
    want = os.path.realpath(path)
    for line in proc.stdout.splitlines():
        if line.startswith("worktree ") and os.path.realpath(line[len("worktree ") :]) == want:
            return True
    return False


def list_worktrees(root):
    proc = git(root, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        raise GitReadError("git worktree list failed in %s: %s" % (root, proc.stderr.strip()))
    blocks = [b for b in proc.stdout.split("\n\n") if b.strip()]
    entries = []
    for block in blocks[1:]:
        lines = block.splitlines()
        path = next(
            (l[len("worktree "):] for l in lines if l.startswith("worktree ")), None
        )
        if path is None:
            continue
        entries.append(
            WorktreeEntry(path=path, prunable=any(l.startswith("prunable") for l in lines))
        )
    return entries


def repair_worktrees(root, paths):
    if paths:
        proc = git(root, "worktree", "repair", *paths)
        if proc.returncode != 0:
            return GitOutcome(ok=False, detail=proc.stderr.strip())
    proc = git(root, "worktree", "repair")
    return GitOutcome(ok=proc.returncode == 0, detail=proc.stderr.strip())


def has_uncommitted(root):
    proc = git(root, "status", "--porcelain")
    if proc.returncode != 0:
        raise GitReadError("git status failed in %s: %s" % (root, proc.stderr.strip()))
    return proc.stdout.strip() != ""


def missing_identity(root):
    probe = os.path.abspath(root)
    while not os.path.isdir(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    return [
        key
        for key in ("user.name", "user.email")
        if not git(probe, "config", "--get", key).stdout.strip()
    ]


def _stage_then_commit(root, add_args, message):
    staged = git(root, *add_args)
    if staged.returncode != 0:
        sys.stderr.write(
            "warning: git %s failed in %s, commit skipped: %s\n"
            % (" ".join(add_args), root, staged.stderr.strip())
        )
        return False
    return git_ok(root, "commit", "-m", message)


def commit_all(root, message):
    return _stage_then_commit(root, ("add", "-A"), message)


def has_tracked_changes(root):
    proc = git(root, "status", "--porcelain", "--untracked-files=no")
    if proc.returncode != 0:
        raise GitReadError("git status failed in %s: %s" % (root, proc.stderr.strip()))
    return proc.stdout.strip() != ""


def commit_tracked(root, message):
    return _stage_then_commit(root, ("add", "-u"), message)


def common_dir(root):
    proc = git(root, "rev-parse", "--git-common-dir")
    if proc.returncode != 0:
        raise GitReadError(
            "git rev-parse --git-common-dir failed in %s: %s" % (root, proc.stderr.strip())
        )
    path = proc.stdout.strip()
    if not os.path.isabs(path):
        path = os.path.join(root, path)
    return os.path.normpath(path)


def ref_sha(root, ref):
    proc = git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if proc.returncode == 0:
        return proc.stdout.strip()
    if proc.returncode == 1 and not proc.stderr.strip():
        return None
    raise GitReadError("git rev-parse failed in %s: %s" % (root, proc.stderr.strip()))


def prune_worktrees(root):
    proc = git(root, "worktree", "prune")
    return GitOutcome(ok=proc.returncode == 0, detail=proc.stderr.strip())


def _prune_logged(root):
    outcome = prune_worktrees(root)
    if not outcome.ok:
        sys.stderr.write("warning: git worktree prune failed in %s: %s\n" % (root, outcome.detail))


def is_lock_contention(stderr):
    t = (stderr or "").lower()
    return (
        "could not lock" in t
        or "already locked" in t
        or "index.lock" in t
        or ".lock': file exists" in t
    )


def add_worktree(root, path, branch, base, retries, backoff):
    args = (
        ["worktree", "add", path, "--no-track", "-b", branch, base]
        if base is not None
        else ["worktree", "add", path, branch]
    )
    _prune_logged(root)
    proc = git(root, *args)
    while proc.returncode != 0 and retries > 0 and is_lock_contention(proc.stderr):
        retries -= 1
        time.sleep(backoff)
        _prune_logged(root)
        proc = git(root, *args)
    return GitOutcome(ok=proc.returncode == 0, detail=proc.stderr.strip())


def set_branch_upstream(root, branch, remote="origin"):
    proc1 = git(root, "config", "branch.%s.remote" % branch, remote)
    proc2 = git(root, "config", "branch.%s.merge" % branch, "refs/heads/%s" % branch)
    ok = proc1.returncode == 0 and proc2.returncode == 0
    return GitOutcome(ok=ok, detail="" if ok else (proc1.stderr.strip() or proc2.stderr.strip()))


def init_repo(root, branch="main"):
    os.makedirs(root, exist_ok=True)
    proc = git(root, "init", "-q", "-b", branch)
    return GitOutcome(ok=proc.returncode == 0, detail=proc.stderr.strip())


def fetch_origin(root):
    proc = git(root, "fetch", "origin")
    return GitOutcome(ok=proc.returncode == 0, detail=proc.stderr.strip())


def default_ref(root):
    if not is_git_repo(root):
        return None
    proc = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    if git_ok(root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"):
        return "origin/main"
    if remote_url(root) is None and git_ok(
        root, "rev-parse", "--verify", "--quiet", "refs/heads/main"
    ):
        return "main"
    return None


def list_files_at(root, ref):
    proc = git_bytes(root, "ls-tree", "-r", "-z", "--name-only", ref)
    if proc.returncode != 0:
        return []
    paths = proc.stdout.decode("utf-8", errors="replace").split("\0")
    return sorted(
        p for p in paths
        if p and not any(part.startswith(".") for part in p.split("/"))
    )


def read_file_at(root, ref, path):
    proc = git_bytes(root, "show", "%s:%s" % (ref, path))
    return proc.stdout if proc.returncode == 0 else None


def path_dates(root, ref, paths):
    wanted = set(paths)
    added, last = {}, {}
    added_ok = last_ok = False
    proc = git(
        root, "log", "--first-parent", "--name-only", "-z", "--no-renames",
        "--format=%x01%H%x1f%cI%x1f%s", ref, "--", ".")
    if proc.returncode == 0:
        last_ok = True
        for record in proc.stdout.split("\x01"):
            if not record:
                continue
            header, *names = record.split("\0")
            sha, _, rest = header.partition("\x1f")
            committed, _, subject = rest.partition("\x1f")
            for name in names:
                name = name.strip("\n")
                if name in wanted and name not in last:
                    last[name] = (sha, committed, subject)
    proc = git(
        root, "log", "--diff-filter=A", "--name-only", "-z", "--no-renames",
        "--format=%x01%cI", ref, "--", ".")
    if proc.returncode == 0:
        added_ok = True
        for record in proc.stdout.split("\x01"):
            if not record:
                continue
            header, *names = record.split("\0")
            committed = header.strip()
            for name in names:
                name = name.strip("\n")
                if name in wanted and committed:
                    added[name] = committed
    return {
        path: (
            (added.get(path) if added_ok else None),
            (last.get(path, ()) if last_ok else None),
        )
        for path in paths
    }


def commits_touching(root, ref, path, limit):
    proc = git(root, "rev-list", "-n", str(limit), ref, "--", path)
    if proc.returncode != 0:
        raise GitReadError(
            "git rev-list %s -- %s failed in %s: %s" % (ref, path, root, proc.stderr.strip())
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def changed_paths(root, base):
    proc = git(root, "diff", "--name-status", "--no-renames", "%s...HEAD" % base)
    if proc.returncode != 0:
        raise GitReadError(
            "git diff %s...HEAD failed in %s: %s" % (base, root, proc.stderr.strip())
        )
    rows = []
    for line in proc.stdout.splitlines():
        status, _, path = line.partition("\t")
        if path:
            rows.append((status, path))
    return rows


def commits_beyond(root, base, branch):
    proc = git(root, "rev-list", "%s..%s" % (base, branch))
    if proc.returncode != 0:
        raise GitReadError(
            "git rev-list %s..%s failed in %s: %s" % (base, branch, root, proc.stderr.strip())
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def uncommitted_paths(root):
    proc = git(root, "status", "--porcelain", "-z", "--untracked-files=all")
    if proc.returncode != 0:
        raise GitReadError("git status failed in %s: %s" % (root, proc.stderr.strip()))
    paths = []
    entries = iter(proc.stdout.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":
            next(entries, None)
    return paths


class GitAdapter(GitPort):
    def add_worktree(self, root, path, branch, base, retries, backoff):
        return add_worktree(root, path, branch, base, retries, backoff)

    def prune_worktrees(self, root):
        return prune_worktrees(root)

    def set_branch_upstream(self, root, branch, remote="origin"):
        return set_branch_upstream(root, branch, remote)

    def init_repo(self, root, branch="main"):
        return init_repo(root, branch)

    def is_git_repo(self, root):
        return is_git_repo(root)

    def is_repo_root(self, root):
        return is_repo_root(root)

    def remote_url(self, root):
        return remote_url(root)

    def branch_exists(self, root, branch):
        return branch_exists(root, branch)

    def worktree_base(self, root):
        return worktree_base(root)

    def sync_to_origin(self, root):
        fetched = self._fetch_with_retry(root)
        if not fetched.ok:
            return fetched

        lookup = ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        upstream = git(root, *lookup)
        if upstream.returncode != 0:
            if any(m in upstream.stderr for m in (_NO_UPSTREAM, _NO_BRANCH, _PRUNED_UPSTREAM)):
                return GitOutcome(ok=True)
            return GitOutcome(ok=False, detail=self._failure_detail(lookup, upstream))

        merge = ("merge", "--ff-only", "@{upstream}")
        merged = git(root, *merge)
        if merged.returncode == 0:
            return GitOutcome(ok=True)
        return GitOutcome(ok=False, detail=self._failure_detail(merge, merged))

    def clone(self, url, dest):
        return clone(url, dest)

    def clone_identity(self, identity, dest):
        return clone_identity(identity, dest)

    def sync_to_default_branch(self, root):
        fetched = self._fetch_with_retry(root)
        if not fetched.ok:
            return fetched

        base = worktree_base(root)
        if base is None:
            return GitOutcome(
                ok=False,
                detail="no default branch found: "
                "origin/HEAD, origin/main and origin/master do not resolve",
            )

        branch = base.split("/", 1)[1]
        current = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if current == "HEAD":
            current = git(root, "rev-parse", "HEAD").stdout.strip()

        checkout = ("checkout", branch)
        checked_out = git(root, *checkout)
        if checked_out.returncode != 0:
            track = ("checkout", "--track", base)
            tracked = git(root, *track)
            if tracked.returncode != 0:
                return GitOutcome(
                    ok=False,
                    detail="%s; %s" % (
                        self._failure_detail(checkout, checked_out),
                        self._failure_detail(track, tracked),
                    ),
                )

        merge = ("merge", "--ff-only", base)
        merged = git(root, *merge)
        if merged.returncode == 0:
            return GitOutcome(ok=True)

        if current and current != branch:
            git(root, "checkout", current)
        return GitOutcome(ok=False, detail=self._failure_detail(merge, merged))

    def _fetch_with_retry(self, root):
        fetch = ("fetch", "origin")
        fetched = git(root, *fetch)
        if fetched.returncode != 0:
            fetched = git(root, *fetch)
        if fetched.returncode != 0:
            return GitOutcome(ok=False, detail=self._failure_detail(fetch, fetched))
        return GitOutcome(ok=True)

    def _failure_detail(self, args, proc):
        output = (
            " ".join(proc.stderr.split())
            or " ".join(proc.stdout.split())
            or "exit status %d" % proc.returncode
        )
        return "git %s failed: %s" % (" ".join(args), output)

    def remove_worktree(self, root, path):
        return remove_worktree(root, path)

    def delete_branch(self, root, branch):
        return delete_branch(root, branch)

    def delete_remote_branch(self, root, branch):
        return delete_remote_branch(root, branch)

    def worktree_registered(self, root, path):
        return worktree_registered(root, path)

    def list_worktrees(self, root):
        return list_worktrees(root)

    def repair_worktrees(self, root, paths):
        return repair_worktrees(root, paths)

    def has_uncommitted(self, root):
        return has_uncommitted(root)

    def uncommitted_paths(self, root):
        return uncommitted_paths(root)

    def commits_beyond(self, root, base, branch):
        return commits_beyond(root, base, branch)

    def commit_all(self, root, message):
        return commit_all(root, message)

    def missing_identity(self, root):
        return missing_identity(root)

    def has_tracked_changes(self, root):
        return has_tracked_changes(root)

    def commit_tracked(self, root, message):
        return commit_tracked(root, message)

    def common_dir(self, root):
        return common_dir(root)

    def ref_sha(self, root, ref):
        return ref_sha(root, ref)

    def fetch_origin(self, root):
        return fetch_origin(root)

    def default_ref(self, root):
        return default_ref(root)

    def list_files_at(self, root, ref):
        return list_files_at(root, ref)

    def read_file_at(self, root, ref, path):
        return read_file_at(root, ref, path)

    def read_files_at(self, root, ref, paths):
        paths = list(paths)
        out = {}
        batched = []
        for path in paths:
            if "\n" in path:
                out[path] = read_file_at(root, ref, path)
            else:
                batched.append(path)
        if batched:
            out.update(self._read_batch(root, ref, batched))
        return {path: out.get(path) for path in paths}

    def _read_batch(self, root, ref, paths):
        request = "".join("%s:%s\n" % (ref, path) for path in paths).encode("utf-8")
        cmd = ["git", "-C", root, "cat-file", "--batch"]
        try:
            proc = run_in_group(
                cmd, capture_output=True, input=request, timeout=_GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return {}
        if proc.returncode != 0:
            return {}
        data = proc.stdout
        out = {}
        pos = 0
        for path in paths:
            end = data.find(b"\n", pos)
            if end < 0:
                break
            fields = data[pos:end].split(b" ")
            pos = end + 1
            if len(fields) >= 3 and fields[-1].isdigit():
                size = int(fields[-1])
                body = data[pos:pos + size]
                pos += size + 1
                out[path] = body if fields[-2] == b"blob" else None
            else:
                out[path] = None
        return out

    def path_dates(self, root, ref, paths):
        return path_dates(root, ref, paths)

    def commits_touching(self, root, ref, path, limit):
        return commits_touching(root, ref, path, limit)

    def changed_paths(self, root, base):
        return changed_paths(root, base)
