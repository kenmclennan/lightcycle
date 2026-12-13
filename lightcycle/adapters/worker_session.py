import contextlib
import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Optional

from lightcycle.adapters.claude_stream import parse_rate_limit_event
from lightcycle.domain.guidance.guidance import GuidanceSelection
from lightcycle.domain.work.effort import effort_problem
from lightcycle.domain.pool.worker_session import CLOSE, NUDGE, SessionPolicy


class SessionError(Exception):
    pass


@dataclass(frozen=True)
class SessionPlan:
    model: str
    sysprompt: str
    workspace: Optional[str] = None
    stage: Optional[str] = None
    step_id: Optional[str] = None
    guidance_delivered: tuple = ()
    guidance_skipped: tuple = ()
    guidance_notes: tuple = ()
    guidance_recorded: bool = False
    effort: Optional[str] = None


def _no_guidance(resp):
    return GuidanceSelection()


def plan_session(claim, resolve, reclaim, role, guidance=_no_guidance):
    resp = claim(role)
    if resp is None:
        return None
    step_file = resp.step_file
    agent = resolve(step_file, resp.pin)
    if agent is None:
        reclaim(resp.view.step.id)
        raise SessionError("no step definition %r" % step_file)
    model = agent.meta.get("model")
    if not model:
        reclaim(resp.view.step.id)
        raise SessionError("step %r has no 'model' in frontmatter" % step_file)
    effort = agent.meta.get("effort") or None
    if effort is not None and effort_problem(effort) is not None:
        reclaim(resp.view.step.id)
        raise SessionError(
            "step %r has an invalid 'effort' in frontmatter: %s" % (step_file, effort_problem(effort)))
    recorded = True
    try:
        selection = guidance(resp)
    except Exception as e:
        recorded = False
        selection = GuidanceSelection(notes=(str(e) or type(e).__name__,))
    sysprompt = agent.body
    if selection.section:
        sysprompt = agent.body.rstrip("\n") + "\n\n" + selection.section
    return SessionPlan(
        model=model, sysprompt=sysprompt, workspace=resp.workspace, stage=resp.view.step.stage,
        step_id=resp.view.step.id, guidance_delivered=selection.delivered,
        guidance_skipped=selection.skipped, guidance_notes=selection.notes,
        guidance_recorded=recorded,
        effort=effort,
    )


def record_guidance(store, plan):
    for note in plan.guidance_notes:
        sys.stderr.write("worker_main: guidance: %s\n" % note)
    if not plan.guidance_recorded:
        return
    try:
        store.replace_artifact(
            plan.step_id, "guidance-delivered", "\n".join(plan.guidance_delivered), internal=True)
        store.replace_artifact(
            plan.step_id, "guidance-skipped", "\n".join(plan.guidance_skipped), internal=True)
    except Exception as e:
        sys.stderr.write("worker_main: guidance: %s\n" % e)


def record_session(store, step_id, session_id):
    try:
        store.replace_artifact(step_id, "session-id", session_id, internal=True)
    except Exception as e:
        sys.stderr.write("worker_main: session-id: %s\n" % e)


def session_cwd(workspace):
    if workspace:
        return contextlib.nullcontext(workspace)
    return tempfile.TemporaryDirectory(prefix="lc-worker-")

MAX_LINE_BYTES = 1_000_000
KICKOFF = ("You are the %s step. Claim your next step and complete it per your step instructions, "
           "then exit.")
NUDGE_TEXT = ("Your previous turn ended but your step is not resolved yet. Continue and finish it, "
              "reach your terminal lc outcome, then exit.")
EXIT_GRACE_SECONDS = 20
TERMINATE_GRACE_SECONDS = 2
KILL_WAIT_SECONDS = 10
PS_TIMEOUT_SECONDS = 5


def descendant_pids(root_pid):
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                             timeout=PS_TIMEOUT_SECONDS)
        if out.returncode != 0:
            return []
        children = {}
        for line in out.stdout.splitlines():
            fields = line.split()
            if not fields:
                continue
            pid, ppid = int(fields[0]), int(fields[1])
            children.setdefault(ppid, []).append(pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []
    found = []
    seen = {root_pid}
    frontier = [root_pid]
    while frontier:
        nxt = []
        for parent in frontier:
            for child in children.get(parent, []):
                if child not in seen:
                    seen.add(child)
                    found.append(child)
                    nxt.append(child)
        frontier = nxt
    return found


def kill_descendants(pids):
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def user_message(text):
    return json.dumps({"type": "user",
                       "message": {"role": "user", "content": [{"type": "text", "text": text}]}})


RESULT = "result"
RATE_LIMIT = "rate-limit"
SESSION_ID = "session-id"


def dispatch_event(d, line, events):
    t = d.get("type")
    if t == "result":
        events.put((RESULT, None))
    elif t == "rate_limit_event":
        events.put((RATE_LIMIT, parse_rate_limit_event([line])))
    elif t == "system" and d.get("subtype") == "init":
        events.put((SESSION_ID, d.get("session_id")))


def has_open_step(store, spawnid):
    try:
        return any(t.claimed_by == spawnid for t in store.claimed_steps())
    except sqlite3.Error:
        return True


def build_command(model, sysprompt, root, effort=None):
    effort_args = ["--effort", effort] if effort is not None else []
    return ["claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--model", model,
            *effort_args,
            "--append-system-prompt", sysprompt,
            "--add-dir", root,
            "--dangerously-skip-permissions",
            "--strict-mcp-config",
            "--disable-slash-commands"]


def drain(events, policy):
    results = 0
    while True:
        try:
            kind, payload = events.get_nowait()
        except queue.Empty:
            return results
        if kind == RATE_LIMIT:
            policy.observe_rate_limit(payload)
        elif kind == SESSION_ID:
            policy.observe_session_id(payload)
        elif kind == RESULT:
            results += 1


def poll_decision(open_step, policy, events):
    if not drain(events, policy):
        return None
    return policy.on_result(open_step())


def run(add_dir, cwd, stage, model, sysprompt, max_session_seconds, *, open_step,
        clock=time.monotonic, record_session_id=lambda session_id: None, env=None,
        effort=None):
    proc = subprocess.Popen(build_command(model, sysprompt, add_dir, effort=effort), cwd=cwd,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, env=env)
    policy = SessionPolicy()
    events = queue.Queue()
    session_recorded = False

    def send(text):
        try:
            proc.stdin.write(user_message(text) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def reader():
        while True:
            raw = proc.stdout.readline(MAX_LINE_BYTES)
            if raw == "":
                break
            sys.stdout.write(raw)
            sys.stdout.flush()
            line = raw.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            dispatch_event(d, line, events)

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    send(KICKOFF % stage)

    start = clock()
    while proc.poll() is None:
        if clock() - start > max_session_seconds:
            proc.terminate()
            break
        decision = poll_decision(open_step, policy, events)
        if not session_recorded and policy.session_id:
            record_session_id(policy.session_id)
            session_recorded = True
        if decision == CLOSE:
            try:
                proc.stdin.close()
            except (BrokenPipeError, ValueError):
                pass
            break
        if decision == NUDGE:
            send(NUDGE_TEXT)
        time.sleep(1)

    deadline = clock() + EXIT_GRACE_SECONDS
    while proc.poll() is None and clock() < deadline:
        time.sleep(0.5)
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            snapshot = descendant_pids(proc.pid)
            proc.kill()
            kill_descendants(snapshot)
    try:
        rc = proc.wait(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        rc = -signal.SIGKILL
    reader_thread.join(timeout=5)
    return rc
