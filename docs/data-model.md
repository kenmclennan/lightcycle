# Data model

lightcycle tracks work as **items** and **steps**, in two SQLite tables (`items`, `steps`) with no shared shape. Together they form a fixed two-level hierarchy; `passes` and `phase_runs` hang off an item as records, not as further levels.

```mermaid
graph TD
  item[item - a unit of work, holds the spec] --> step[step - one workflow stage instance]
```

- **item** - the unit of work, and the top of the tree. It carries the `description` (the brief), the workflow-defined artifacts, the `repo`, the `project` (a separate grouping label - see [ontology.md](ontology.md)), and the workflow pin, and moves through the workflow via its steps. An item has no parent, no role and no notes.
- **step** - one instance of a workflow stage (write-code, review-code, open-pr, ...). Steps are what agents actually claim and execute. A step's `item` is required and fixed at creation; it has no description and no workflow of its own, but it records its `previous_step`, its `report`, its `log_path` and its frozen inputs, and the artifacts it attaches are outputs, records or bookkeeping (see [ontology.md](ontology.md)). The branch, the PR and the comment ledger belong to the **phase run**, not to the step.
- **pass** - one traversal of the workflow for an item. A flow that loops runs several; a stage's `pass-end:` grammar declares where a traversal ends, which is why the boundary is stated and not derived (a rework back-edge and a delivery back-edge are the same shape in the graph).
- **phase run** - one phase within one pass. A phase is one PR gate, so a run owns exactly one branch and one PR, plus the comment ledger for that PR: `comments_dispatched_through` (written by the engine at spawn and by `lc done` on a PR-watching gate, unless an open handle-feedback step watches that gate) and `comments_handled_through` (written by the agent at completion). Pass and phase are orthogonal - a second pass through the same phase is a different run, and so is a phase re-entered within a pass after its run closed (a new **round**, ided `<item>.p1.amend.r2`), except that a closing script stage such as `cleanup` is filed against the merged run and opens no round), which is why a run can never resolve to an earlier pass's or round's already-merged PR.

## Identity

An id nests under its parent: a child's id is its parent's id plus `.N`.

```text
tg-18            item
  tg-18.1        step (write-code)
  tg-18.5        step (await-merge)
```

The prefix is the owning project's **shortcode** (see "Project registry" in [ontology.md](ontology.md)) - explicit at registration or defaulted from the project's identity, uppercased. Every registered project has its own; it is not a single engine-wide config value. A top-level `<shortcode>-N` is always an item. (Aligning spec/branch/PR identity to the item id is tracked as a backlog item.)

A **planned step**'s id (see "The model (nouns)" in [ontology.md](ontology.md)) follows the same `item.N` nesting as a real step's id, but is advisory, not guaranteed: it is computed positionally from the item's currently-filed step count, and the store's id counter does not roll back when a step is deleted. It matches the id the engine later mints for that position only when no step under the item has ever been deleted.

## The one lifecycle field: `state`

An item and a step each have a single `state` (see [state-lifecycle.md](state-lifecycle.md)), one label per what the node is waiting on: `backlogged`, `blocked`, `queued`, `running`, `waiting`, `done`.

A **step** stores its own state. An **item** does not store a state - it is **derived**: its own unresolved dependency outranks everything else (`blocked`), otherwise it is a precedence roll-up of its steps' states (`waiting` > `running` > `queued` > `blocked`), so an item can never disagree with its steps.

Two things are kept **orthogonal** to the state (baking them in would multiply the states):

- **role** - who processes the node: `agent`, `human`, or `engine`. An unassigned, unblocked step with `role=human` is `waiting` (it shows in the inbox); an `engine`-owned step is `queued` like an agent step, but is completed directly by the engine's own per-tick poll rather than claimed by a worker. Role stays a separate field rather than folding into the state name. The stage a step performs is its `stage` field.
- **outcome** - how a `done` node ended: `done`, `merged`, `abandoned`, `rejected`, ... `done` is the single terminal state; the outcome records the flavour. An **item** additionally carries a **disposition** (`completed` or `abandoned`) once closed - an engine-owned classification of whether its outcome was a delivery or an abandonment, declared per outcome name by the workflow bundle (or by the engine for its own steps' outcomes) rather than interpreted from the outcome string itself.

## Held comments

One further additive table, `held_comments`, created by `CREATE TABLE IF NOT EXISTS` (so no migration of existing tables). Primary key `(run_id, key)` where `key` is `<kind>:<comment id>` with kind `inline`, `review` or `mention`; columns `author`, `body`, `path`, `line`, `created_at` (the comment's own epoch), `state`, `item_id` and `step_id` (the hold item and its current step: `triage-held-comment`, then `review-held-comment`), and `decided_at`. Two indexes: `idx_held_comments_step_id` for completion and `idx_held_comments_run_id_state` for "approved holds for this run". `state` is one of `held`, `dealt`, `superseded`, `withdrawn`, `rejected`, `noted`, `dispatched` or the retired `approved`; `body` follows the live comment while the row is `held`. No foreign keys, and rows are never deleted: a terminal row is what stops a closed comment being re-gated. It is a ledger beside the nodes, not a node, and nothing in claim, lanes or roll-up reads it.

## Review escapes

One further additive table, `review_escapes`, created by `CREATE TABLE IF NOT EXISTS` (no migration of existing tables, `user_version` stays 3). Primary key `trigger_step` (the completed gate step for a change request, the new feedback step for a PR comment), so a replay writes no second row. A rework routed from a PR comment is stored as two rows (the feedback step's `pr-comment` row and the gate's `change-request` row), and `lc review-yield` reports it once, under the comment's row. A `pr-comment` row is written at dispatch but reported only when the watched gate sent the work back. Columns are `item`, `run_id`, `verdict_step` (the latest passing review verdict of the phase run), `via` (`change-request` or `pr-comment`), `at`, `note`, `source` (`trusted`, `bot`, `other`, `mixed`, `unknown`), `authors` (sorted, comma-joined distinct logins) and the nullable `comments`. On a `pr-comment` row `comments` is a JSON array with one `key`, `author` and `source` object per dispatched comment, in batch order; on a `change-request` row, and on rows written before the column existed, it is null. The stored `note`, `authors` and `source` cover the whole batch, but when the feedback step recorded `rework-decision` records `lc review-yield` narrows the reported row to the reworked comments. Two indexes, `idx_review_escapes_item` and `idx_review_escapes_verdict`. No foreign keys; `lc rm` of an item deletes its rows. Review verdicts have no table of their own: they are the done `steps` rows of review stages. Only those closed since the engine began writing the `review-verdict` artifact carry one; steps closed before that have none.

## Feedback cutoff persistence

Two further additive tables, created by `CREATE TABLE IF NOT EXISTS` (no migration, no `user_version` bump). `pr_feedback_cutoffs` has primary key `pr` (the PR url) and columns `cutoff` (the **feedback cutoff**, an epoch), `cutoff_head` (the head SHA it was computed for) and `updated_at`. `pr_pool_updates` has primary key `(pr, head_sha)` and `updated_at`: one row per head the pool updated a PR from. Neither has a foreign key or an index beyond its primary key. The poll thread cannot touch the store, so `GithubPollUseCase` drains changes from the **pr snapshot** and **pr writes** into them at the start of every `execute` and in `settle`, updates first, then cutoffs, in one transaction; on a PR's first appearance after a start it seeds the snapshot and writes from them, so the carry rule survives a pool restart. Rows idle for 30 days are deleted once per process. Nothing in claim, lanes or roll-up reads them.

## Attachments

- **callout-runs** - an internal step artifact (bookkeeping, never listed as an output) holding one JSON object keyed by callout id: `status` (`running`, `ok` or `failed`), `phase` (`preflight` or `run`; absent means `run`), `wait`, `started`, `deadline`, `timeout`, `finished` (set once the record leaves `running`), `message`, `artifacts` and `errors` (a list of `{message, fix}`, empty by default), `subject` (the subject the run request carried, stored when it was built; absent on a record written before it existed), a `cleanup` object once a [cleanup](callouts.md#cleanup) has started (`status`, `started`, `deadline`, `outcome`, and `finished`, `message`, `cost_usd`, `model` once it ends; it never changes the top-level `status`), and, when the response reported `usage`, `cost_usd` and `model`. The reported cost is added to the gate step's `usage_cost_usd` with `usage_cost_basis` `reported` (the cost was stated by the callout, neither priced from list rates nor derived from tokens; a basis already on the step is kept). `CalloutDispatchUseCase` is its only writer; the Detail tab and `lc inbox` read it. See `docs/callouts.md`.
- **review artifacts** - internal artifacts the engine validates: `review-findings` on a review step (a JSON array, see **review finding** in `docs/ontology.md`), `rework-decision` on a running feedback step (one per reworked comment, labelled by its comment key; see **rework decision** in `docs/ontology.md`), and `caused-by` (one per source item) and at most one `found-by` on a fix item, set only through `lc new item` / `lc set`. `review-verdict` sits beside them: the engine writes it when a review step closes (see **verdict record**), and `lc attach` refuses it.
- **artifacts** - typed values attached to an **item** (or to a **step**, whose declared `produces` are promoted to the item at read time): `repo`, `spec`, `brief`, `blueprint`, `spec-amendment`. A write naming neither an item nor a step is refused with `unknown node '<id>'` and writes nothing; a read of such an id returns no artifacts, while a removal is refused the same way. `lc attach <id> <type> --clear` deletes the rows of one type and label, leaving no history, and rewrites the `step_inputs` of the item's steps that are neither done nor running so they no longer carry them. `repo` attaches only to an item: naming a step is refused with `'<step id>' is a step - repo belongs to its item '<item id>'`. Steps declare `accepts` / `produces` in their frontmatter, and the engine checks the item's artifacts against that contract before a step may close. `branch`, `pr` and `comments-handled` are NOT artifacts: `lc attach` routes them onto the item's current phase run, which is where every reader looks for them.
- **deps** - a node can be blocked by another. A step with an unmet dependency is `blocked` and becomes claimable (`queued`, or `waiting` for a human role) only once every blocker is closed. An item's `blocked_by` and `deps` are derived on read: its own unresolved blockers, plus those of its blocked steps when it rolls up to `blocked`, so an item gated through its entry step names the blocker.

```mermaid
graph LR
  item[item] -->|has| art[artifacts repo spec brief]
  step1[step write-code] -->|blocks| step2[step review-code]
  step1 -->|role| r[agent]
  step1 -->|state| s[running]
```

## Schema version

`PRAGMA user_version` is 3. A new store is stamped 3, and opening a version-1 or version-2 store migrates it and stamps 3. Version 2 added these: the `steps` table gains `previous_step`, `report` and `log_path`, and a `step_inputs(step, frozen_at, body)` table holds the inputs frozen at claim. The additions are columns and one table, applied on open. Opening a version-1 store runs a one-time backfill: each forwarded note (`from <stage> (<outcome>): text`) is copied as the `report` of the same-item, same-stage, same-outcome step that closed last before the receiver was created (also recorded as the receiver's `previous_step`), and every `log` artifact is copied onto its step's `log_path`. The original `notes` and `log` rows are left in place; the counts are written to stderr once and kept as the store's `last_migration`. Version 3 retired the `brief`, `design` and `backlog` artifact types: opening a store below version 3 deletes those artifacts once, and a version-3 store keeps any it holds. Opening a store whose `phase_runs` table still has a `stack` or `stack_seen` column deletes the artifact rows left by the removed stacked-PR support and drops both columns.

A `step_sessions(step, n, log_path, started_at, ended_reason)` table, primary key `(step, n)`, keeps one row per session of a step: `set_log` with a path that differs from the newest row's opens the next `n`, and the sweep or a failed claim sets `ended_reason` on the newest row. It is created on open with no version bump and no backfill; a step with no rows reads as one session from `steps.log_path`. `steps.log_path` stays the newest log. Deleting a step deletes its rows explicitly (no foreign key).
