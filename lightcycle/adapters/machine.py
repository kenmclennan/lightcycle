import json
import os
import re
import subprocess
import sys
import tempfile

from lightcycle.adapters.process_group import run_in_group
from lightcycle.domain.health.gh_tooling import GhTooling
from lightcycle.domain.pool.machine_headroom import MachineHeadroom
from lightcycle.domain.pool.process_info import ProcessInfo
from lightcycle.ports.machine import MachinePort

_SUBPROCESS_TIMEOUT = 2
_SMAPS_PSS_RE = re.compile(r"^Pss:\s*(\d+) kB", re.MULTILINE)
_SMAPS_SWAP_PSS_RE = re.compile(r"^SwapPss:\s*(\d+) kB", re.MULTILINE)
_STATUS_VM_HWM_RE = re.compile(r"^VmHWM:\s*(\d+) kB", re.MULTILINE)


def _run(argv):
    try:
        result = run_in_group(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=_SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def _worker_pids(workers, pid_argv_for):
    groups = []
    for w in workers:
        if w.pid is None:
            continue
        try:
            pgid = os.getpgid(int(w.pid))
        except (OSError, ValueError, TypeError):
            pgid = int(w.pid)
        out = _run(pid_argv_for(pgid))
        pids = []
        if out is not None:
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    pids.append(int(line))
                except ValueError:
                    continue
        groups.append(pids)
    return groups


def _macos_footprint_kb(pids):
    if not pids:
        return {}
    fd, path = tempfile.mkstemp(prefix="lc-footprint-", suffix=".json")
    os.close(fd)
    try:
        argv = ["footprint", "--noCategories", "-j", path] + [str(p) for p in pids]
        if _run(argv) is None:
            return None
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return {}
        result = {}
        for proc in data.get("processes") or []:
            if not isinstance(proc, dict):
                continue
            aux = proc.get("auxiliary") or {}
            pid = proc.get("pid")
            current = aux.get("phys_footprint")
            peak = aux.get("phys_footprint_peak")
            if pid is None or current is None or peak is None:
                continue
            result[pid] = (current / 1024.0, peak / 1024.0)
        return result
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _macos_pool_footprint_kb(workers):
    if not workers:
        return (0.0, None)
    groups = _worker_pids(workers, lambda pgid: ["ps", "-o", "pid=", "-g", str(pgid)])
    all_pids = [pid for g in groups for pid in g]
    if not all_pids:
        return (None, None)
    readings = _macos_footprint_kb(all_pids)
    if not readings:
        return (None, None)
    worker_current_kb = []
    worker_peak_kb = []
    for g in groups:
        if not g:
            continue
        worker_current_kb.append(sum(readings.get(p, (0.0, 0.0))[0] for p in g))
        worker_peak_kb.append(sum(readings.get(p, (0.0, 0.0))[1] for p in g))
    pool_kb = sum(worker_current_kb)
    peak_kb = max(worker_peak_kb) if worker_peak_kb else None
    return (pool_kb, peak_kb)


def _macos_total_memory_kb():
    out = _run(["sysctl", "-n", "hw.memsize"])
    if out is None:
        return None
    try:
        return int(out.strip()) / 1024
    except ValueError:
        return None


def _headroom_macos(workers):
    total_mem_kb = _macos_total_memory_kb()
    pool_share = None
    peak_worker_share = None
    if total_mem_kb:
        pool_kb, peak_kb = _macos_pool_footprint_kb(workers)
        if pool_kb is not None:
            pool_share = pool_kb / total_mem_kb
        if peak_kb is not None:
            peak_worker_share = peak_kb / total_mem_kb
    return MachineHeadroom(
        pool_share=pool_share,
        peak_worker_share=peak_worker_share,
    )


def _proc_meminfo():
    try:
        with open("/proc/meminfo") as f:
            text = f.read()
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        try:
            values[key.strip()] = float(rest.strip().split()[0])
        except (ValueError, IndexError):
            continue
    return values


def _smaps_rollup_pss_kb(pid):
    try:
        with open("/proc/%d/smaps_rollup" % pid) as f:
            text = f.read()
    except OSError:
        return None
    pss_match = _SMAPS_PSS_RE.search(text)
    if not pss_match:
        return None
    swap_pss_match = _SMAPS_SWAP_PSS_RE.search(text)
    swap_pss_kb = float(swap_pss_match.group(1)) if swap_pss_match else 0.0
    return float(pss_match.group(1)) + swap_pss_kb


def _status_vm_hwm_kb(pid):
    try:
        with open("/proc/%d/status" % pid) as f:
            text = f.read()
    except OSError:
        return None
    match = _STATUS_VM_HWM_RE.search(text)
    return float(match.group(1)) if match else None


def _linux_pid_footprint_kb(pid):
    current_kb = _smaps_rollup_pss_kb(pid)
    if current_kb is None:
        return None
    return (current_kb, _status_vm_hwm_kb(pid))


def _linux_pool_footprint_kb(workers):
    if not workers:
        return (0.0, None)
    groups = _worker_pids(workers, lambda pgid: ["ps", "-o", "pid=", "--pgid", str(pgid)])
    all_pids = [pid for g in groups for pid in g]
    if not all_pids:
        return (None, None)
    readings = {}
    for pid in all_pids:
        reading = _linux_pid_footprint_kb(pid)
        if reading is not None:
            readings[pid] = reading
    if not readings:
        return (None, None)
    worker_current_kb = []
    worker_peak_kb = []
    for g in groups:
        if not g:
            continue
        worker_current_kb.append(sum(readings.get(p, (0.0, 0.0))[0] for p in g))
        worker_peak_kb.append(sum((readings.get(p, (0.0, 0.0))[1] or 0.0) for p in g))
    pool_kb = sum(worker_current_kb)
    peak_kb = max(worker_peak_kb) if worker_peak_kb else None
    return (pool_kb, peak_kb)


def _headroom_linux(workers):
    meminfo = _proc_meminfo()
    total_mem_kb = meminfo.get("MemTotal") if meminfo else None
    pool_share = None
    peak_worker_share = None
    if total_mem_kb:
        pool_kb, peak_kb = _linux_pool_footprint_kb(workers)
        if pool_kb is not None:
            pool_share = pool_kb / total_mem_kb
        if peak_kb is not None:
            peak_worker_share = peak_kb / total_mem_kb
    return MachineHeadroom(
        pool_share=pool_share,
        peak_worker_share=peak_worker_share,
    )


def _cwd_entries():
    out = _run(["lsof", "-d", "cwd", "-Fpn"])
    if out is None:
        return []
    entries = []
    current = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("p"):
            try:
                current = int(line[1:])
            except ValueError:
                current = None
        elif line.startswith("n") and current is not None:
            entries.append((current, os.path.normpath(line[1:])))
            current = None
    return entries


def parse_etime(text):
    days = 0
    rest = text.strip()
    if "-" in rest:
        day_text, rest = rest.split("-", 1)
        days = int(day_text)
    parts = [int(p) for p in rest.split(":")]
    if len(parts) > 3:
        raise ValueError(text)
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return days * 86400 + seconds


def _parse_process_row(line):
    fields = line.split()
    if len(fields) != 4:
        return None
    try:
        pid = int(fields[0])
        ppid = int(fields[1])
        age = parse_etime(fields[3])
    except ValueError:
        return None
    return pid, ProcessInfo(ppid=ppid, has_tty=fields[2] not in ("??", "?"), age_seconds=age)


class MachineAdapter(MachinePort):
    def headroom(self, workers):
        if sys.platform == "darwin":
            return _headroom_macos(workers)
        if sys.platform == "linux":
            return _headroom_linux(workers)
        return MachineHeadroom(pool_share=None, peak_worker_share=None)

    def self_rss(self):
        out = _run(["ps", "-o", "rss=", "-p", str(os.getpid())])
        if out is None:
            return None
        try:
            return int(out.strip())
        except ValueError:
            return None

    def gh_tooling(self):
        return GhTooling(version_text=_run(["gh", "--version"]))

    def signal_pid(self, pid, sig):
        try:
            pid = int(pid)
            if pid <= 1 or pid == os.getpid():
                return False
            if os.getpgid(pid) == os.getpgid(0):
                return False
            os.kill(pid, sig)
            return True
        except (OSError, ValueError, TypeError):
            return False

    def process_info(self, pids):
        wanted = sorted({int(p) for p in pids if int(p) > 1})
        if not wanted:
            return {}
        out = _run(["ps", "-o", "pid=,ppid=,tty=,etime=", "-p", ",".join(str(p) for p in wanted)])
        if out is None:
            return {}
        found = {}
        for line in out.splitlines():
            row = _parse_process_row(line)
            if row is not None and row[0] in wanted:
                found[row[0]] = row[1]
        return found

    def cwd_pids_under(self, root):
        return self.cwd_pids_under_roots([root])[root]

    def cwd_pids_under_roots(self, roots):
        entries = _cwd_entries()
        return {root: _group_under(entries, root) for root in roots}


def _group_under(entries, root):
    base = os.path.normpath(root)
    roots = {base, os.path.realpath(root)}
    found = {}
    for pid, name in entries:
        for r in roots:
            if name.startswith(r + os.sep):
                key = os.path.join(base, name[len(r) + 1:])
                found.setdefault(key, []).append(pid)
                break
    return found
