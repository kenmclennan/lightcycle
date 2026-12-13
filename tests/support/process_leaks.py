import os
import signal
import subprocess
import sys
import time
from collections import namedtuple

MARKER_ENV = "LC_TEST_RUN_MARKER"
PS_TIMEOUT_SECONDS = 10
SETTLE_SECONDS = 10.0
SETTLE_ENV = "LC_TEST_LEAK_SETTLE_SECONDS"
SETTLE_INTERVAL = 0.2
COMMAND_LIMIT = 200

Row = namedtuple("Row", "pid ppid pgid command")
KillPlan = namedtuple("KillPlan", "pids pgids")
Outcome = namedtuple("Outcome", "failed lines survivors plan")


def should_sweep(environ):
    return "PYTEST_XDIST_WORKER" not in environ


def settle_seconds(environ):
    return float(environ.get(SETTLE_ENV) or SETTLE_SECONDS)


def parse_ps(text):
    rows = []
    for line in text.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3 or not all(p.isdigit() for p in parts[:3]):
            continue
        rows.append(Row(int(parts[0]), int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else ""))
    return rows


def _scan_ps():
    out = subprocess.run(
        ["ps", "-ww", "-E", "-A", "-o", "pid=,ppid=,pgid=,command="],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=PS_TIMEOUT_SECONDS,
    )
    if out.returncode != 0:
        return None
    return parse_ps(out.stdout.decode("utf-8", "replace"))


def _read_proc(name):
    with open("/proc/%s/stat" % name, "rb") as f:
        stat = f.read().decode("utf-8", "replace")
    tail = stat[stat.rindex(")") + 2:].split()
    with open("/proc/%s/cmdline" % name, "rb") as f:
        cmdline = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    with open("/proc/%s/environ" % name, "rb") as f:
        environ = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    return Row(int(name), int(tail[1]), int(tail[2]), cmdline + " " + environ)


def _scan_proc():
    rows = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            rows.append(_read_proc(name))
        except (OSError, ValueError):
            continue
    return rows


def scan_processes(own_pid):
    try:
        if sys.platform.startswith("linux") and os.path.isdir("/proc"):
            rows = _scan_proc()
        elif sys.platform == "darwin":
            rows = _scan_ps()
        else:
            return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if rows is None:
        return None
    return [r for r in rows if not (r.ppid == own_pid and os.path.basename(r.command.split(" ", 1)[0]) == "ps")]


def _protected(rows, own_pid):
    by_pid = {r.pid: r for r in rows}
    pids = {own_pid}
    pid = own_pid
    while pid in by_pid and by_pid[pid].ppid > 1 and by_pid[pid].ppid not in pids:
        pid = by_pid[pid].ppid
        pids.add(pid)
    pgids = {by_pid[p].pgid for p in pids if p in by_pid}
    return pids, pgids


def select_survivors(rows, marker, own_pid):
    pids, pgids = _protected(rows, own_pid)
    matched = [r for r in rows if marker in r.command and r.pid not in pids]
    kill_groups = {r.pgid for r in matched if r.pgid not in pgids}
    chosen = {r.pid for r in matched}
    chosen.update(r.pid for r in rows if r.pgid in kill_groups and r.pid not in pids)
    survivors = [r for r in rows if r.pid in chosen]
    return survivors, KillPlan(sorted(chosen), sorted(kill_groups))


def kill(plan):
    for pgid in plan.pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in plan.pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def sweep(scan, marker, own_pid, clock=time.monotonic, sleep=time.sleep, settle=SETTLE_SECONDS):
    deadline = clock() + settle
    while True:
        rows = scan()
        if rows is None:
            return Outcome(True, ["process leak guard: the process table could not be scanned"], [], KillPlan([], []))
        survivors, plan = select_survivors(rows, marker, own_pid)
        if not survivors:
            return Outcome(False, [], [], plan)
        if clock() >= deadline:
            lines = [
                "process leak guard: %d process(es) left behind, killed: pid %d pgid %d %s"
                % (len(survivors), r.pid, r.pgid, r.command[:COMMAND_LIMIT])
                for r in survivors
            ]
            return Outcome(True, lines, survivors, plan)
        sleep(SETTLE_INTERVAL)
