import json
import sys
import time

from lightcycle.cli_commands import COMMANDS, build_parser

from lightcycle.domain.work import (
    DONE_FIELDS_BY_TYPE, refuse_fields,
)
from lightcycle.application.work.close_item import TeardownRefused
from lightcycle.application.work import (
    CloseItemInput,
    CloseItemUseCase,
    ReopenItemInput,
    ReopenItemUseCase,
)
from lightcycle.application.errors import RouteUnavailable, UseCaseError
from lightcycle.application.flow.feedback_route import FeedbackRoute
from lightcycle.application.flow.refused_route import RefusedRoute
from lightcycle.application.flow.refuse_unexplained_send_back import (
    RefuseUnexplainedSendBackUseCase,
)
from lightcycle.application.pool.halt_step import HaltInput, HaltStepUseCase
from lightcycle.application.work.refuse_held_step import RefuseHeldStepUseCase
from lightcycle.application.work.refuse_gate_hold import RefuseGateHoldUseCase
from lightcycle.application.work.authorize_step_change import (
    AuthorizeStepChangeInput, AuthorizeStepChangeUseCase,
)
from lightcycle.application.work.hold_gate import HoldGateInput, HoldGateUseCase
from lightcycle.application.work.release_gate import ReleaseGateInput, ReleaseGateUseCase
from lightcycle.application.flow.advance_feedback_ledger import AdvanceFeedbackLedgerUseCase
from lightcycle.application.flow.record_merged_gate_run import (
    RecordMergedGateRunInput, RecordMergedGateRunUseCase,
)
from lightcycle.application.flow import (
    AdvanceInput,
    AdvanceStepUseCase,
    ClaimInput,
    ClaimStepUseCase,
    CompleteInput,
    CompleteStepUseCase,
)
from lightcycle.ports.workers import RegistryUnreadable


from lightcycle.commands.context import container, flow as _flow, worktrees as _worktrees
from lightcycle.commands.shared import refuse_over_cap, render_field_refusal


def cmd_claim(argv):
    a = build_parser(COMMANDS["claim"]).parse_args(argv)
    try:
        resp = ClaimStepUseCase(
            container().store, _flow(), _worktrees(), container().workers, container().config,
            container().github_budget(_flow()),
        ).execute(ClaimInput(role=a.role))
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    except RegistryUnreadable as e:
        sys.stderr.write("%s\n" % e)
        return 1
    if resp is None:
        return 0
    print(json.dumps(resp.as_dict(), indent=2))
    return 0


def cmd_spawn(argv):
    a = build_parser(COMMANDS["spawn"]).parse_args(argv)
    return 0 if container().spawner.spawn_worker(a.role) else 1


def cmd_advance(argv):
    a = build_parser(COMMANDS["advance"]).parse_args(argv)
    try:
        if container().store.type_of(a.id) == "step":
            RefuseGateHoldUseCase(container().store).execute(a.id)
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    resp = AdvanceStepUseCase(container().store, _flow()).execute(
        AdvanceInput(step=a.id, outcome=a.outcome)
    )
    if resp.next_step:
        print(resp.next_step)
    return 0


def cmd_ready_roles(argv):
    build_parser(COMMANDS["ready-roles"]).parse_args(argv)
    print(" ".join(_ready_roles()))
    return 0


def _log_teardown_refusal(message):
    ts = time.strftime("%H:%M:%S", time.localtime(time.time()))
    container().worker_log.append_run_log("%s  %-7s  %s\n" % (ts, "refused", message))


def _record_refused_route(step_id, outcome, route):
    if route is not None:
        RefusedRoute(container().store).record(step_id, outcome)


def cmd_done(argv):
    a = build_parser(COMMANDS["done"]).parse_args(argv)
    note = " ".join(a.note) if a.note else None
    node_type = container().store.type_of(a.id)
    if node_type is None:
        sys.stderr.write("unknown node '%s'\n" % a.id)
        return 1
    if container().config.is_worker():
        try:
            AuthorizeStepChangeUseCase(container().store, container().workers).execute(
                AuthorizeStepChangeInput(
                    node=a.id, verb="close", done="closed",
                    spawnid=container().config.spawn_id(),
                )
            )
        except UseCaseError as e:
            sys.stderr.write("%s\n" % e)
            return 1
    route = None
    if node_type == "step":
        route = FeedbackRoute.watched_close(container().store, _flow(), a.id, a.outcome)
    given = set()
    if note:
        given.add("note")
    if a.disposition:
        given.add("disposition")
    refusal = refuse_fields(node_type, given, table=DONE_FIELDS_BY_TYPE)
    if refusal is not None:
        _record_refused_route(a.id, a.outcome, route)
        sys.stderr.write("%s\n" % render_field_refusal(refusal))
        return 2
    rc = refuse_over_cap([("--note", note)])
    if rc is not None:
        _record_refused_route(a.id, a.outcome, route)
        return rc
    try:
        if node_type == "step":
            RefuseUnexplainedSendBackUseCase(container().store, _flow()).execute(
                a.id, a.outcome, note)
            RefuseGateHoldUseCase(container().store).execute(a.id)
            if route is not None and route[0] is not None:
                RefuseGateHoldUseCase(container().store).execute(route[0])
            gate = RecordMergedGateRunUseCase(
                container().store, container().github, _flow())
            gate_input = RecordMergedGateRunInput(step=a.id, outcome=a.outcome)
            gate.execute(gate_input)
            merged_prs = gate.merged_prs_at_pass_end(gate_input)
            resp = CompleteStepUseCase(
                container().store, _flow(), _worktrees(), container().config).execute(
                CompleteInput(step=a.id, outcome=a.outcome, note=note, merged_prs=merged_prs)
            )
            AdvanceFeedbackLedgerUseCase(
                container().store, _flow(), container().clock).execute(a.id)
            if resp.next_step:
                print(resp.next_step)
            if resp.teardown_refusal:
                sys.stderr.write("%s\n" % resp.teardown_refusal)
                _log_teardown_refusal(resp.teardown_refusal)
        else:
            disposition = a.disposition
            if disposition is None:
                item = container().store.get_node(a.id)
                disposition = _flow().flow_for(item).disposition_for(a.outcome)
            if disposition is None:
                sys.stderr.write(
                    "outcome '%s' is not bundle-declared; pass --disposition "
                    "{completed,abandoned} explicitly\n" % a.outcome
                )
                return 2
            RefuseHeldStepUseCase(container().store, container().workers).execute(a.id)
            CloseItemUseCase(container().store, _worktrees()).execute(
                CloseItemInput(item=a.id, reason=a.outcome, disposition=disposition, note=note)
            )
    except UseCaseError as e:
        if not isinstance(e, RouteUnavailable):
            _record_refused_route(a.id, a.outcome, route)
        sys.stderr.write("%s\n" % e)
        if isinstance(e, TeardownRefused):
            _log_teardown_refusal(str(e))
        return 1
    return 0


def cmd_close(argv):
    a = build_parser(COMMANDS["close"]).parse_args(argv)
    node_type = container().store.type_of(a.id)
    if node_type is None:
        sys.stderr.write("unknown node '%s'\n" % a.id)
        return 1
    if node_type == "step":
        sys.stderr.write(
            "lc close ends an item; a step is closed with `lc done <step> <outcome>`\n"
        )
        return 2
    note = " ".join(a.note) if a.note else None
    rc = refuse_over_cap([("--note", note)])
    if rc is not None:
        return rc
    try:
        RefuseHeldStepUseCase(container().store, container().workers).execute(a.id)
        CloseItemUseCase(container().store, _worktrees()).execute(
            CloseItemInput(item=a.id, reason=a.outcome, disposition=a.disposition, note=note)
        )
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        if isinstance(e, TeardownRefused):
            _log_teardown_refusal(str(e))
        return 1
    return 0


def cmd_halt(argv):
    a = build_parser(COMMANDS["halt"]).parse_args(argv)
    note = " ".join(a.note).strip() if a.note else ""
    if not note:
        sys.stderr.write("lc halt needs --note \"<reason>\"\n")
        return 2
    rc = refuse_over_cap([("--note", note)])
    if rc is not None:
        return rc
    try:
        resp = HaltStepUseCase(
            container().store, container().workers, _worktrees()
        ).execute(HaltInput(target=a.id, note=note))
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    print(
        "halted %s: stopped worker %s (pid %s); resume with lc set %s --state ready"
        % (resp.step, resp.spawnid, resp.pid, resp.step)
    )
    return 0


def cmd_hold(argv):
    a = build_parser(COMMANDS["hold"]).parse_args(argv)
    note = " ".join(a.note).strip() if a.note else ""
    if not note:
        sys.stderr.write("lc hold needs --note \"<why>\"\n")
        return 2
    rc = refuse_over_cap([("--note", note)])
    if rc is not None:
        return rc
    try:
        resp = HoldGateUseCase(container().store).execute(HoldGateInput(target=a.id, note=note))
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    print("held %s: %s" % (resp.step, resp.note))
    return 0


def cmd_release(argv):
    a = build_parser(COMMANDS["release"]).parse_args(argv)
    try:
        resp = ReleaseGateUseCase(container().store).execute(ReleaseGateInput(target=a.id))
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    print("released %s" % resp.step)
    return 0


def cmd_reopen(argv):
    a = build_parser(COMMANDS["reopen"]).parse_args(argv)
    node_type = container().store.type_of(a.id)
    if node_type is None:
        sys.stderr.write("unknown node '%s'\n" % a.id)
        return 1
    try:
        ReopenItemUseCase(container().store).execute(ReopenItemInput(item=a.id))
    except UseCaseError as e:
        sys.stderr.write("%s\n" % e)
        return 1
    return 0


def _ready_roles():
    return _flow().ready_roles()
