# State lifecycle

An item and a step each have one `state`. Six labels, one per **what the node is waiting on**.

```mermaid
stateDiagram-v2
  [*] --> backlogged: created with unmet deps
  [*] --> queued: created with no deps, non-human role
  [*] --> waiting: created with no deps, human role
  backlogged --> blocked: activated with unmet deps
  blocked --> queued: every blocker closed, non-human role
  blocked --> waiting: every blocker closed, human role
  queued --> running: a worker claims it
  running --> done: lc done with an outcome
  running --> queued: worker lost, reclaimed
  running --> waiting: worker lost, per-step spin cap parks it
  queued --> waiting: routed to a human
  waiting --> queued: resumed, routed to an agent role
  queued --> backlogged: lc set --state backlogged, refused while a claim, branch or PR exists
  waiting --> backlogged: lc set --state backlogged, refused while a claim, branch or PR exists
  done --> [*]
```

`lc reset <item>` returns an activated item to `backlogged` (or `blocked`, with an unmet item dependency) from any open state: it deletes the item's steps rather than moving them, so it is not an edge above. A closed item is refused; `lc reopen` it first.

A `done` step moved back to `waiting` or `queued` (any route through `RouteStepService.route`) is refused while a step whose `previous_step` is it is still open; `reclaim` only writes a `running` step. Re-opening a `done` step clears its `outcome` and `closed_at` in the same write; the `done` row in `history` stays, and the `outcome` is not kept.

- **backlogged** - not activated yet; nothing is waiting on anything.
- **blocked** - waiting on another item or step's unresolved dependency.
- **queued** - waiting on a worker slot.
- **running** - a worker is on it right now.
- **waiting** - waiting on the human. Two different things land here: a routine gate a workflow routes to a human owner by design (`[*] --> waiting` and `blocked --> waiting` above - the step's role was always `human`, so nothing transitioned it) and an escalation, where an agent parked it (`queued --> waiting` and `running --> waiting` above, both via `RouteStepService`). Only the park transitions write a `history` row - a step created or unblocked straight into `waiting` never does - so a `history` row with `state='waiting'` is always an escalation, never a routine gate arrival. See [ontology.md](ontology.md)'s **escalation** entry.

  A held gate (`lc hold`) is `waiting` like any other and is distinguished only by its `gate-hold` marker.

- **done** - terminal; the `outcome` says how it ended, and (for an item) `disposition` says whether that ending was a completion or an abandonment.

`role`, `outcome` and `disposition` ride alongside the state, not inside it. An unassigned, unblocked step with `role=human` is `waiting`, not `queued` - the state already encodes "needs a human." Routing a step to `human` goes through `RouteStepService` (`application/flow/route_step.py`), which derives the state from the role via `role_state` (i.e. `lc set <step> --state waiting`) and sets it to `waiting`; routing it back to an agent role sets it to `queued`.

## The raw storage column keeps its own, older vocabulary

The `items`/`steps` tables' raw `state` column still only ever holds one of four legacy strings (`backlogged`, `ready`, `in_progress`, `done`) - `claim_ready`/`ready_steps` filter and compare-and-swap against the literal string `'ready'` in SQL, not through the six-value domain type. The six domain values map onto that raw column many-to-one (`blocked` -> `backlogged`; `queued`/`waiting` -> `ready`; `running` -> `in_progress`), and `history` records the full six-value `state` on every transition regardless. A `history` row written before this model shipped still reads `in_progress`/`ready` in the old spelling; nothing rewrites those rows, and `Duration` (`domain/feedback/duration.py`) looks for either spelling permanently, not as a one-time migration.

## Steps drive it; the item rolls up

Steps store their state. A **completing step advances the flow first, then closure cascades up** - `complete_step` creates the next step _before_ checking whether the item is finished, so an item is never seen as `done` in the gap between one step closing and the next opening. A completion is a single store transaction: the step close, the pass and run closes, the next step, the `outcome:` note, the schedule completion, the report, the frozen inputs and, when it was the item's last step, the item close all commit together, so no kill can leave a step done and its item open. Git work (the teardown guard before, the worktree release after) stays outside it; the `release-pending` marker (written by the item close, the pass end and the merge path's run close) and the tick's stranded-item recovery repair what a kill or a refusal leaves. A failed git removal (non-zero exit or timeout) counts as a failed release: the marker stays and the next scan retries. While the marker is on, the item's agent steps and workspace script stages are held: not claimed, not started, no worker spawned for them (`release-hold-note-seconds` bounds the silence before a condition note), until the next tick clears the marker.

A step has at most one open successor: a close that finds an open one adds none, and still leaves the step done.

A **rebase-retry** close is refused when it repeats a check. `lc done` on a rebase-retry stage (the stage a CI stage routes its failure to, with an outcome that routes back to that CI stage) refuses a retry outcome when an earlier step of the same stage and item, inside the current phase run, already closed a retry outcome for any of the same checks; the message names the earlier step, the check and the failure outcome the stage declares with `ci_failed_cap`, which the worker closes instead. The check is read from the note's `rebase-retried: <check>` lines only; a note with no such line is never matched, whatever else it contains. A stage with no `ci_failed_cap` is never refused, and re-driving an already-closed step is a repair, not a close. The refusal parks nothing and writes nothing.

An item's state is derived from its own unresolved dependency first, then its steps (`roll_up`):

| Item's `blocked_by` | Children                              | State      |
| ------------------- | ------------------------------------- | ---------- |
| non-empty           | (any)                                 | blocked    |
| empty               | none, or all done                     | backlogged |
| empty               | any `waiting`                         | waiting    |
| empty               | any `running` (no `waiting`)          | running    |
| empty               | any `queued` (no `waiting`/`running`) | queued     |
| empty               | any `blocked` and the rest `done`     | blocked    |

An item that rolls up to `blocked` lists, in its `blocked_by`, the unresolved blockers of its blocked steps as well as its own, excluding the item itself and its own steps; an item in any other state lists only its own. The item's own dependency block outranks whatever its children are doing - it does not compete in the child-state precedence race. Within the children themselves, precedence is `waiting > running > queued > blocked`: if any part of the item needs the human, that outranks everything else, because it is the only position where the item stops until they act.

## Lanes are a view of `state` alone

The `lc status` / `lc inbox` / `lc queue` / `lc active` boards are not stored - they are derived from each step's `state` by `lane_for`. `role` is no longer a separate input: `waiting` already encodes "this needs a human."

| state      | lane   |
| ---------- | ------ |
| waiting    | inbox  |
| running    | active |
| done       | done   |
| backlogged | queue  |
| blocked    | queue  |
| queued     | queue  |

Lanes run over **steps only** - items never appear in a lane (they live in `lc backlog` and the item roll-up). A `blocked` step shows in the `queue` lane alongside runnable steps, not in a lane of its own - nothing is asked of anyone while it waits on its dependency, so it is not treated as an attention signal. It stays distinguishable by its `blocked_by` field, which every reader of the queue (`lc status`, `lc queue`, the priority list) can use to show what it is waiting on.

## A held comment's own lifecycle

A held comment (the `held_comments` row, see the ontology) has a state machine of its own, separate from the node `state`: `held` goes to `dealt` or `rejected` when a human completes the review gate (`lc done <step> dealt|reject`), and to `superseded` or `withdrawn` only when the engine closes the gate, because an operator answered in the thread or the reviewer deleted the comment. A top-level comment or review first goes to the triage step (`triage-held-comment`): `held` goes to `noted` when triage closes `quiet` (the comment asks the operator nothing, so no gate opens), and stays `held` when triage closes `asks`, at which point the engine files the review gate. `lc rm` and `lc reset` of the item whose pull request carries the comment close its open hold step `reject` first. Approving a comment is retired and refused. A row already `approved` before the retirement still goes to `dispatched` when the pool opens a `handle-feedback` step carrying it. Any other transition is refused by the store; every state but `held` and `approved` is terminal. Comments an operator or review bot routes by `/lc` (or by being a bot) are admitted by the pool and never enter the ledger.

```mermaid
graph LR
  held -->|dealt| dealt
  held -->|reject| rejected
  held -->|operator replies in thread| superseded
  held -->|comment deleted| withdrawn
  held -->|triage closes quiet| noted
  approved -->|dispatch| dispatched
```

## Disposition: how a closed item ended

An item's `disposition` (`completed` or `abandoned`) is set once, at close, alongside `outcome`. It answers a different question than `outcome` does: `outcome` is the workflow's own routing label (`merged`, `abandoned`, `wontfix`, ...); `disposition` is the engine's classification of whether that label was a delivery or an abandonment. A workflow bundle declares the mapping per outcome name in its `disposition:` section; `lc done <item> <outcome>` resolves it from the bundle, or refuses and asks for `--disposition` explicitly when the outcome isn't bundle-declared, rather than writing a guessed or `NULL` value. When the item closes because its last open step closed on a terminal edge, the bundle's mapping for that step's outcome applies. When it declares none, the engine's own mapping applies to an engine-owned step (`abandoned` for a daily summary closed `abandoned` and for a held comment closed `reject`, `withdrawn` or `superseded`), and every other outcome is `completed`. Every closing outcome must have a `disposition:` entry, or the workflow checks refuse the bundle. A closing outcome is one that closes the item when it ends the item's last open step: an edge outcome with no target on a stage with an owner, or a `pr_merge` or `pr_close` outcome with no edge, an edge with no target, or a target with no owner. They also refuse any entry whose value is not `completed` or `abandoned`. `lc reopen` clears the item's `disposition` and `note` together with its `outcome` and `closed_at`, in the same write; the `done` row in `history` stays as the record of the earlier close, and the cleared values are not kept.
