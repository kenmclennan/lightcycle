# lightcycle

A workflow-agnostic agent engine fronted by **`lc`**, a single Python CLI that owns all work and its lifecycle. Work lives in a local SQLite store (hidden behind `lc`) as nodes chained by dependencies. A run-loop spawns headless `claude` workers that each claim one step, do it, and exit. tmux is optional - every part runs as a standalone command. You define how you work by composing **workflows** - routing graphs pulled from git **sources** - over reusable **steps**; the engine imposes no spec format or fixed pipeline, and different items can run different workflows at once.

The name is the double meaning: work rides its **lifecycle** through the engine, and every node leaves a light-trail - the audit trail of what happened, when, and why.

The live backlog and roadmap live in the store - run `lc backlog` for open items, `lc status` for the whole picture.

## Prerequisites

- **`python3`** (3.11+, stdlib only - the engine has no pip deps)
- **`claude`** CLI, **signed in to a Claude subscription** (workers bill to your subscription, not the API). Run `claude` once and complete login before starting the pool.
- **`git`**, and **`gh`** (authenticated) for the PR steps and clone-on-demand at activation
- **`pipx`** to install the engine
- optional: **`glow`** (for `bin/lc-spec.sh` spec preview)

## Install

The canonical way onto a machine is the **[lightcycle-plugin](https://github.com/kenmclennan/lightcycle-plugin)** for Claude Code: it bootstraps this engine (pipx install / upgrade / `lc init`) and ships a `setup` skill that walks you through onboarding - prerequisites, config, registering your repos, an optional personal workflow origin. Start there; its README is the getting-started guide.

To install the engine **directly** - for engine development, or a host without Claude Code:

```bash
pipx install git+https://github.com/kenmclennan/lightcycle   # lc + lightcycle on PATH
lc init                                                       # create ~/.lightcycle (store + config) and the guidance repo
```

Everything that is _yours_ lives in **`~/.lightcycle/`** (config, store, logs, worktrees, and the workflow bundles pulled from origins) - separate from the installed engine, so a `pipx` upgrade never touches your data. `~/.lightcycle` is found by default (override with `$LC_HOME`).

## Quickstart

```bash
# 0. one-time prereq: sign in to your Claude subscription
claude            # complete login, then exit

# 1. install + initialise
pipx install git+https://github.com/kenmclennan/lightcycle
lc init                              # creates ~/.lightcycle (store + config); creates the guidance repo (`--guidance-path` to relocate); pulls the built-in workflow origin
lc config --edit                     # point `projects` + `specs` at your dirs (defaults: ~/workspace/{projects,specs})

# 2. register a repo you want it to work in - any git repo, anywhere on disk
#    (or let the plugin's `setup` skill discover and register them for you via `lc project scan`)
lc project add owner/myapp --path ./myapp   # a project is its github identity in the registry

# 3. drive some work in
item=$(lc new item "health endpoint" --description "$(cat health-brief.md)" \
  --workflow lightcycle/spec-driven --repo myapp)   # a todo item carrying its brief and target repo, e.g. MYAPP-1
lc set $item --state active                    # files spec-writer; it authors the spec on a spec PR

# 4. run the pool (separate terminal) and watch
lc start                             # the agent loop: claims ready steps, spawns workers, advances the flow
lc status                            # inbox / active / queue / blocked, all at once
```

`lc start` runs in the foreground; Ctrl-C stops it (workers are ephemeral and exit on their own). The pool runs the agent steps; you drive from the **`driver` skill** (in the lightcycle plugin - invoke it in your Claude Code session) and clear the human gates (the spec PR, `await-merge`) that surface in `lc inbox`.

**Developing the engine itself?** Work in a checkout and run it directly (`python -m lightcycle.cli …`, or the `bin/lc` shim) so you dogfood your changes; use `bin/setup` for the dev environment (`uv` + tests). See [DEVELOPING.md](DEVELOPING.md).

## Model

Work is **items** and **steps**, in their own tables with no shared shape ("node" survives only as a loose word for either), and the CLI is a small set of generic primitives over them (`new`/`set`/`show`/`done`/`rm`/`attach`/`dep`, plus `claim`). The workflow supplies the meaning; the engine ships no per-workflow verbs.

- **The engine is workflow-agnostic.** `lc` owns nodes and the flow, but has no opinion on _how you work_ - including your spec format. It only stores a spec's path as an artifact; it never parses it. The built-in `spec-driven` workflow is an _example_ (brief -> spec PR -> write-code -> open-pr -> watch-ci -> review-code -> await-merge -> cleanup). You define your own way of working by composing [workflows](#workflows), authored in a pullable **source**. A spec is whatever your steps understand.
- **Hierarchy: item / step.** An **item** is the unit you plan and ship (one spec -> one branch -> one PR), the top of the tree, and **holds the artifacts**; a **step** is one stage of the item's workflow running (or the reusable step definition). An item's state is **derived** from its steps, never stored: `backlogged` (captured, nothing filed) -> `in_progress` (steps running) -> `done`. `lc new item` captures it backlogged; `lc set <item> --state active` **plans** it - filing the workflow's entry step, and first ensuring the item's repo is cloned if the registry knows it but it isn't checked out here yet.
- **Artifacts live on the item** as a `{type, value, label?}` list (spec, branch, pr, repo, ...) via `lc attach`. The brief is not one of them - it is the item's mandatory `description`, which `lc new item` refuses to go without and the entry step reads. Steps read their parent item's artifacts - nothing is copied between steps.
- **Steps can declare an artifact contract** (optional) in frontmatter: `accepts:` (inputs) and `produces:` (outputs), keyed by artifact type (`<type>: required|optional`). A step may also list `config: [<key>, ...]`: the declared workflow config keys it receives, as `workflow_config` on an agent claim or `LC_WORKFLOW_CONFIG_<KEY>` in a script stage's environment. A required input gates the work; an optional input is read if present but never gates (e.g. write-code accepts `branch: optional`, since on a rework pass the branch already exists). `lc` enforces the required parts mechanically: a step whose required inputs are absent routes to `for:human` instead of running (precondition); `lc done` refuses to close until the required outputs are attached (postcondition); activating an item (`lc set --state active`) rejects an entry step whose inputs the item's artifacts can't satisfy; and `lc workflow check` statically checks the whole pipeline composes - every step's required inputs are guaranteed by some upstream producer on every path. Presence-only: it checks the item's artifact list, never git/GitHub reality. Agents with no contract are unconstrained.
- **A step is a stage running.** "write-code", "open-pr", "review-code" are steps chained by dependencies; closing one makes its dependents ready. Which step is ready IS the stage. The chain is defined by the **workflow graph** (see [Workflows](#workflows)), not by the steps: a workflow file names the entry stage, the `outcome -> next-stage` edges, and which step file performs each stage. `lc` resolves each step's workflow (from its item) and routes its outcome through that graph - the next performer is the step file the target stage maps to (an unowned target is a `for:human` terminal). `lc workflow check --graph` prints the graph.
- **`lc` owns the domain and the processes.** It is the only caller of the store. It spawns/tracks workers and runs the loop. No tmux required.
- **Workers are ephemeral and claim their own step.** The loop spawns a generic `agent` worker; its first act is `lc claim agent` (atomic), which takes the next ready agent step whatever its stage, and the step's own prompt and model are resolved from that stage. Then it works and exits. A worker that dies before claiming leaves nothing stuck. Human steps (`await-merge`/`review-conflict`) are never spawned; they surface in `lc inbox`.
- **Three homes: engine / `~/.lightcycle` / projects.** The **engine** is the pipx-installed package - code plus `prompts/` (the engine-owned agent prompts: `prompts/steps/*.md` run an engine audit or summary step already open, or the triage step the engine itself files for a held PR comment, and `lc audit-criteria` prints `prompts/steps/material-audit.md`; audits are started by scheduled workflows, never by the engine directly). It ships no workflow library. **`~/.lightcycle/`** is everything that is _yours_: `config`, the store (`store.db`), `logs/`, `.worktrees/`, and the **pulled workflow bundles** under `workflows/<origin>/<sha>/` - independent of the engine, so upgrades never touch it (found by default, or `$LC_HOME`). **`projects/`** is the conventional default location for your repo checkouts - it's just where `lc project add --path` and `lc workflow init` conventionally point; the engine does not require repos to live there (see the project registry below).
- **Workflows come from pullable sources, not the engine.** A **workflow source** is a git **origin** holding `source.toml` + `workflows/*.md` + `steps/*.md`; the engine pulls it into an immutable, sha-pinned **bundle**, and each item pins `<origin>/<name>@<sha>` at activation. The loader reads the flow and steps from that pin - there is no `.lightcycle/` override and no resolution chain. `lc init` pulls the built-in `lightcycle` origin (`workflows-remote`); `lc workflow add|upgrade|set|list|rm` manages origins (an origin is read-only unless added with `--writable` or changed with `lc workflow set <origin> --writable`); author your own with the plugin's `author-workflow` skill.
- **The config names where your work lives.** `~/.lightcycle/config` (or `$LC_CONFIG`) names `projects` (the dir whose named subdirs are repos; default `~/workspace/projects`) and `specs` (base for relative spec paths; default `~/workspace/specs`), plus `default-origin` and `workflows-remote`. There is **no default workflow**: activation requires the item to carry `--workflow <origin>/<name>`. `lc init` seeds it; `lc config` shows it, `lc config --edit` edits it, and `lc config get|set|unset|add|remove` changes one key.
- **The project registry: a project is its GitHub identity.** A project is registered by its `owner/name` GitHub identity in the store's `projects` table, via `lc project add <owner/name> [--shortcode X] [--path P] [--facets a,b,c]`; `lc project set <identity> --facets a,b,c` replaces a project's facets (`--facets ""` clears them); `lc project set <identity> --path <dir>` re-points a project at a folder you already moved by hand, and `lc project mv <identity> <new-dir>` (or `lc project mv --prefix <old-dir> <new-dir>`) moves the folder, repairs every worktree before any prune, updates the path and rewrites config values under the old folder; both refuse while a step is running in the repo. `lc project list` shows every registered project, its checkout status and its facets, `lc project rm <owner/name>` unregisters one (the checkout on disk is left alone). A registered project can have its own `shortcode` (new item ids under it mint as `SHORTCODE-N`, and it's the prefix its specs use); there is no global `shortcode`: `lc new item` against a project absent from the registry, matched ambiguously, or with no shortcode is refused with the fix named. `lc project scan [dir]` walks `dir` (default the current directory) for git repos and lists each as a candidate - its derived `owner/name`, a proposed shortcode, and whether it's new, already registered, or has no usable GitHub remote; `--json` emits the same list as structured data (`identity`, `path`, `shortcode`, `status`, `remote`, `registered_path`, `registered_shortcode` - `null` where not applicable, plus `suggested_facets`, a list of `{facet, file}`). Each candidate also lists the facets suggested for it: those whose concept page in the guidance repo carries a `detected-by` list that matches the repo's tracked files, with the file that matched, or one `no facet suggestions: <reason>` line when no page declares any. It never registers anything or sets a facet itself.
- **One repo per item, anywhere.** An item targets exactly one repo, named by a `repo` artifact (`lc attach <item> repo <owner/name-or-path>`). The engine resolves that artifact through the project registry to the registered `local_path`; a bare name resolves when it unambiguously matches one registered identity's trailing segment, and an absolute path is used as-is with no registry lookup - repos need not live under `projects/`. A registered project with no local checkout is cloned into `<projects>/<owner>/<name>` via `gh repo clone` when the item is activated (`lc set --state active`); only an unregistered or ambiguous name is still a clear error, and a clone/auth failure fails activation without filing a step. Cross-repo work is handled by splitting the spec into one item per repo, never by a multi-repo workspace.
- **`lc` owns worktree isolation.** On claim, `lc` creates (or reuses) a per-item git worktree of the item's repo on branch `feat/<slug>` (the `branch-prefix` config, default `feat`) from `origin/main`, under `~/.lightcycle/.worktrees/<item>`, and hands the worker its path as the claim JSON's `workspace` field (it also auto-attaches the `branch` artifact). The spec lives under `specs`, so the claim JSON also carries `spec_path` (absolute) - workers read the spec from there and do all git work in the worktree, never touching the primary tree.
- **Labels route work:** `for:<role>` (`agent`, `human`, or `engine`), `step:<step>` (flow stage), `project:`. `for:human` steps never auto-run; they surface to you. `for:engine` steps are never spawned either - the engine completes them itself.

## Workflows

A **workflow** is a routing graph over a set of steps, authored as markdown in a **source** - a git **origin** with a `source.toml` manifest, `workflows/*.md`, and `steps/*.md`. **Steps are reusable prompts** (`steps/*.md`, carrying `model` + the optional `accepts`/`produces` contract); the **workflow owns the routing**. A source is self-contained and immutable once pulled: the engine pins each item to a `<origin>/<name>@<sha>` bundle under `~/.lightcycle/workflows/`.

The built-in `lightcycle` origin ships one workflow, **`spec-driven`**: a brief becomes a formal spec on a spec PR, and once that PR merges the same item continues into the code build (`write-code -> open-pr -> watch-ci -> review-code -> await-merge`). The spec PR is the human review gate; `open-pr`/`await-merge` appear at both the spec and code phases, each with its own `workspace` (the specs repo, then the project repo).

A workflow file has these sections; only `entry` is required:

```yaml
# spec-driven

entry: spec-writer
requires: repo # artifacts the item must carry to start

workspace: # which repo a stage runs in (default: project)
  spec-writer  specs

nodes: # stage -> step file (when one step serves two positions)
  spec-open-pr  open-pr

edges: # from-stage  outcome  to-stage
  spec-writer       done         spec-open-pr spec-await-merge  spec-merged  write-code write-code        done         code-open-pr

hooks: # engine event -> handling stage (+ value)
  pr_merge  code-await-merge  merged

signals: # stage  metric-name  outcome
  review-code  review_rounds  rejected

run-count: # stage  counted stage  outcome
  write-code  review-code  rejected
```

- Each **stage** names a step file (stage = file by default). The `nodes:` block maps a stage to a differently named file (or one step serving two positions); a target with no step file is a `for:human` terminal, and a step with no `model` is a human step.
- The engine recognises a fixed set of **hooks** (`pr_merge`, `pr_close`, `pr_feedback`, `pr_feedback_route`, `pr_conflict`/`_cap`/`_total_cap`/`_escalate`, `pr_head_moved`, `ci_failed_cap`, `ci_success`, `ci_failure`, `review_rounds_cap`, `mention_token`); the graph names which stage handles each. `pr_head_moved` completes the gate with the declared outcome when the PR head differs from the one recorded for the step. A workflow that omits `pr_*` never opens a PR. `lc workflow check`, `add` and `upgrade` refuse any other name as an unknown hook, naming the file, line and hook, and also refuse a section heading the parser does not read (such as `hook:` or `hooks`), naming the file, line and unknown section heading, and also refuse a top-level front-matter key the engine does not read (such as schedul:), naming the file, line and key, and also refuse a scalar key (`entry`, `requires`, `provides`, `workspace`) written without its colon on a line of its own, naming the file, line and fix; step-file front matter is not checked. The two retired names (`review_bot_allowlist` and `pr_stack_shape`) pass and are read by nothing, and an already-pinned bundle still loads.
- **`run-count:`** chooses what Current work counts for a stage's pass line (`2nd pass`, `3rd pass` and so on). Without a line, the count is the number of that stage's steps in the current phase run. With `<stage>  <counted stage> <outcome>`, it is the number of closes of the counted stage with that outcome in the current phase run, so a counted stage in another phase counts nothing. `lc workflow check`, `add` and `upgrade` refuse a stage or counted stage the workflow does not run, an outcome the counted stage has no `edges:` line for, and a stage declared twice.
- The periodic retro **audit**, the material audit and the daily summary are **scheduled workflows** (`lightcycle/retro-audit`, `lightcycle/material-audit`, `lightcycle/daily-summary`), not engine services - a fresh config seeds a `schedule-<id>` block for each, and findings surface in `lc inbox`.
- `lc workflow add <url>` and `lc workflow upgrade` validate a source at pull time and **refuse** rather than materialize a bundle that fails: the graph must compose, and every `lc` call and JSON field read in `steps/*.md`, and in every fragment those steps include, must exist on the engine doing the pull - a prompt naming a command, flag, state or field the engine does not have is a step that gets an error or a null at runtime, and a step's top-level numbered list must not restart, repeat or skip a number, and an `@include`, in a step file or in a fragment a step includes, must sit at column 0 on its own line with a blank line above it and name an engine fragment or one in the origin's own `fragments/` (the origin's wins on a collision), so the pull stops and the origin stays on its current sha. An `lc` call whose backticked span wraps across lines is read as one call. A literal `lc done STEP <outcome>` naming an outcome that a stage running that step file, or a step file that includes that fragment, does not declare is refused the same way, by both and by `lc workflow check --dir`; placeholders, `lc done ITEM` and `lc done WATCHED` calls, and outcomes named in prose are not read. `lc workflow check [--json] [--graph]` statically checks the resolved graph and prints one `<name>: ok` or `<name>: FAILED` line per workflow, writing problems to stderr (`--graph` also prints the graph); `lc workflow check --dir <bundle-dir> [name]` runs the same checks on a bundle directory's working tree with no pin and no store write, and is the one `workflow` form a worker may run.

**Selecting a workflow.** There is no default; selection lives on the item:

```bash
lc new item "ship the thing" --description "<...>" --project myapp --workflow lightcycle/spec-driven
lc set <item> --state active                                     # uses the item's workflow
lc set <item> --state active --workflow lightcycle/spec-driven   # or name it at activation
```

Because selection is per item, two items can run different workflows concurrently. To customise or add a workflow, author a **source** (the plugin's `author-workflow` skill guides it) and `lc workflow add` it - you never edit files inside the engine.

## Commands

The mutating CLI is a small set of generic primitives over nodes; the read views and engine ops sit alongside. Initialise once with `lc init`, then run the parts in separate terminals.

### Node primitives

| Command | What it does |
| --- | --- |
| `lc new <type> "<title>" --description "<...>" [--parent/--workflow/--project/--repo/--backlog/--note/--replace]` (a step: `lc new step "" --parent <item> --step <name>`) | create a node; `<type>` is `item`\|`step` (validated); `--description` is required on an item - it is the brief the entry step reads - and so is a project: `--project` or a registered `--repo` resolving to a shortcode, else the create is refused; `<type> step` also requires `--step <name>`, the workflow step name that determines `role` (resolved against `--workflow`, or `--parent`'s pinned workflow), and `--parent <item>` names its owning item; a step that would leave the item with a fork (a second open main-path step in one phase) is refused, naming the open step and the fix (`lc rm`, `lc done`, or `--replace <step>`), while an off-path step is still allowed; `--replace <step>` removes that open step of `--parent` and files the new one in one transaction, refused on a live-claimed, closed or foreign step |
| `lc set <id> [--state/--title/--description/--workflow/--project/--label/--step/--notes/--needs/--reason/--tried/--backlog/--depends/--unset]` | update a node. The type decides which flags and states are legal, and `lc set` refuses at the boundary rather than silently ignoring one: an **item** takes `title description project workflow label backlog step depends caused-by found-by` and the states `active` (plans it - files its entry step) and `backlogged` (removes its open steps; refused while a worker holds a step or an open run has a branch or PR); a **step** takes `notes needs reason tried label` and the states `ready` and `waiting`, and `waiting` requires `--needs` and `--reason`. An empty string is never a value - it is refused rather than silently applied; `--unset <field>` (repeatable) clears `description`/`project`/`workflow` on an item or `notes` on a step instead; a worker may park (`--state waiting`) only the step it is running and the gate that step watches |
| `lc show <id>` | one node as JSON (artifacts, resume-state); an item also lists its steps |
| `lc done <id> [<outcome>]` | close a node; a **step** done-with-outcome advances the flow; an item force-closes its open steps; a worker may close only the step it is running and the gate that step watches, and no item |
| `lc close <item> [--outcome/--disposition/--note]` | end an **item** outright; `--outcome` is free-form text (default `closed`), `--disposition` defaults to `completed`; refuses a **step** - use `lc done` for one; refuses while a worker holds a step of the item - `lc halt` first |
| `lc rm <id> [--force]` | delete a node; refuses on a step that an open feedback step watches, a live worker, a dirty worktree, or a branch with commits not merged into the base (a run recorded `merged` counts as merged); `--force` overrides the dirty worktree, the unmerged branch and stale claims; removing an item first closes the open held-comment gates on its PRs `reject` |
| `lc reset <item>` | discard everything an activated item's attempt produced and return it to the backlog (`blocked` while an item it depends on is unmet): stops its workers, closes its open PRs with a comment, deletes its remote and local branches and worktrees (uncommitted and unpushed work included), and deletes its steps, passes, runs, step outputs and the item artifacts its steps attached; keeps the title, description, dependencies and hand-attached artifacts, and restores the workflow selector so the next activation takes the origin's current version; refuses a step, a closed item and a never-activated item; prints what it removed and exits 1 naming any GitHub or git action that failed |
| `lc attach <id> <type> <value> [--label/--replace/--file]` | attach an artifact to an **item** (`spec`, `repo`, `brief`, `blueprint`, ...). `pr`, `branch` and `comments-handled` are not artifacts - they route onto the item's current phase run. `reflection` routes to the retro. `lc attach <id> <type> --clear [--label L]` removes the artifact of that type and label, including every step-output version an item shows; a worker may attach, replace or clear only on its own item, never over engine records, and a worker may never attach a type only the engine writes |
| `lc dep <id> --needs <id>` | link one node as a blocker of another |
| `lc advance <step> <outcome>` | route a step's outcome to the next step in its flow and print the new step id; `lc done` does this for you, this is the primitive scripts use |
| `lc peek <id> <stage>` | print the prompt for `<stage>` of that node's workflow, at the origin's currently installed version |
| `lc search "<text>" [--json]` | items whose title, description or notes contain every word, in any state (done included); the duplicate check before filing; `--json` prints an array with id, title, state, project, repo, workflow, created_at and closed_at |
| `lc claim agent` | (agents) atomically claim the next ready agent step, whatever its stage |

### See what's happening / run

| Command | What it does |
| --- | --- |
| `lc init` | create `~/.lightcycle` (store + config) and the guidance repo; run once |
| `lc project <add\|set\|mv\|list\|rm\|scan>` | manage the project registry: `add <owner/name> [--shortcode X] [--path P] [--facets a,b,c]`, `set <identity> --facets a,b,c` or `--path <dir>`, `mv <identity> <new-dir>` (or `mv --prefix <old-dir> <new-dir>`), `list`, `rm <owner/name>`, `scan [dir] [--json]` discovers git repos under `dir` (default cwd) as registration candidates, with suggested facets from the guidance repo's `detected-by` lists - read-only, sets nothing |
| `lc config [--edit \| get\|set\|unset\|add\|remove <key> ...]` | show the lightcycle config, `--edit` it in your editor, or change one key: `get <key>`, `set <key> <value>`, `unset <key>`, `add\|remove <list-key> <value>`; block keys are dotted, e.g. `callout-x.command` |
| `lc start [--once] [--detach]` | the agent pool: sweep, then fill up to `LC_MAX_AGENTS` workers from the ready queue; `--detach` runs it in the background |
| `lc stop [--drain]` | stop a detached pool; `--drain` lets running workers finish first |
| `lc halt <item\|step> --note "<reason>"` | stop one running step's worker now and park the step, keeping its worktree and branch; resume with `lc set <step> --state ready` |
| `lc hold <item\|step> --note "<why>"` | hold a waiting human gate so the PR watchers leave it and its PR alone, recording what they would have done; only `lc release` or `lc close` moves it |
| `lc release <item\|step>` | lift a gate hold and leave the step waiting; the watchers act on the next tick |
| `lc tui [--start]` | the interactive dashboard; `--start` first starts the pool in the background if it is not already running |
| `lc status` | all buckets: inbox / active / queue / blocked |
| `lc inbox [N]` / `lc backlog [N]` | what needs you now (gates + blocked) / todo items to develop later |
| `lc active` / `lc queue [N]` / `lc ps` | steps running now / next N agent steps / running workers |
| `lc logs <step\|stage\|run> [-f]` | tail a worker's or the loop's log |
| `lc trace <item> [--json]` | an item end to end: artifacts + child steps + logs |
| `lc workflow check [--json] [--graph] [--dir <bundle-dir>]` | check the assembled flow (stages, routes, contracts, composition), printing one result line per workflow; `--graph` prints the graph; `--dir` checks an uncommitted bundle without pinning it, script stages included (script exists and is executable, fixture has an entry for every declared outcome) |
| `lc sweep` | release orphaned claims (dead worker -> step reclaimable) |
| `lc ready-roles` | the roles that have a ready step, one per word (what the pool would spawn next) |
| `lc spawn <role>` | spawn one worker of that role by hand; exits 1 when none was spawned |
| `lc worklog [<start> [<end>]]` | items shipped in a period (today by default) with their PRs |
| `lc restore <snapshot> [--force]` / `lc restore --list` | restore the store from a backup snapshot / list the snapshots with their age |
| `lc backfill-usage [--repair]` | reconcile usage cost from worker logs into the ledger for steps that missed live capture; `--repair` reclassifies ledger rows |
| `lc version` | print the engine version |

## Steps and performers

Every file in `steps/` is a reusable step prompt (routing lives in the [workflow](#workflows), not here). Its `model:` frontmatter selects who _performs_ it:

- **`model:` present** - an **ephemeral agent**. `lc` spawns a fresh `claude` (the file body is its system prompt), it does the step and exits. The example pipeline uses `opus` for review-code, `sonnet` for write-code/open-pr/watch-ci.
- **no `model:`** - **you + the Driver**. The step surfaces in `lc inbox`; the file body is a Driver skill for helping you do it (`await-merge`, `review-conflict`). These are never spawned. A step file that names `script:` instead is an engine-owned script stage; the official workflows run `open-pr` and `cleanup` that way.

The Driver is the human's interactive seat and the performer of the human steps. It is **not** a `lc` command - it lives in the lightcycle plugin as the `driver` skill, which you invoke in your Claude Code session; the playbook there composes with the human-step skills above.

## Telemetry / logs

- `logs/workers.json` - role, step (stamped at claim), pid, log path per worker; `lc ps` shows the claimed step's stage. Each `lc sweep` (and so each run-loop tick) prunes dead entries, keeping all live workers plus the most recent `LC_WORKER_HISTORY` dead ones (default 20) so `lc logs` can still reach recently finished workers.
- `logs/worker-agent-<spawnid>.log` - each worker's output (`lc logs` finds it by step id, stage, or spawn).
- `logs/run.log` - the run-loop's activity.
- Node history gives cycle time, rework, throughput.

## Tests

```bash
bash tests/run.sh          # the full suite via uv + pytest (dev tooling only)
```

## Tear down

`lc start` is foreground - Ctrl-C it. Workers are ephemeral and exit on their own. A pool started with `--detach` stops with `lc stop`, or `lc stop --drain` to let running workers finish first.
