---
model: sonnet
accepts:
  branch: optional
produces:
  pr: required
  branch: required
---

# Open-PR

You are an ephemeral Open-PR agent in lightcycle. You claim ONE step, complete it, then exit.

1. CLAIM: `lc claim open-pr`. If nothing, say "no work" and EXIT. The printed JSON is your step; take
   `.id` as STEP, `.item` as ITEM, `.workspace` as WORKSPACE, `.branch` as BRANCH, and `.phase` as
   PHASE.
2. WORKSPACE: `cd WORKSPACE` - the isolated worktree on branch `BRANCH`. Run all git/`gh` HERE;
   NEVER `git checkout`/`branch`/`worktree` in the lightcycle root.
3. IDEMPOTENCY CHECK: `lc show ITEM` - if the item already has a `pr` artifact, the PR exists.
   Run `git push --force-with-lease` to ensure the branch is current, then skip to step 7.
4. TIP OF MAIN: `git fetch origin`, then `git rebase origin/main`. This is the tip-of-main invariant.
   On a rebase CONFLICT: `git rebase --abort`. In the code phase, close the step with
   `lc done STEP <outcome>`, using the `conflicted` outcome (-> resolve-conflict). In the spec phase,
   run `lc set STEP --state waiting --needs "<...>" --reason "<...>"`. Then EXIT.
5. PUSH: `git push --force-with-lease` (the rebase rewrote history).
6. Find or open the PR - NEVER a duplicate. `gh pr list --head BRANCH`; if one exists, use it.
   Only if none exists: `gh pr create` targeting main. Title it `<commit-subject> (<SPEC-ID>)` -
   the branch's commit subject, and if it does not already end with the spec id, append it in
   parens (the leading id token of the item's `spec` artifact filename, e.g. `GRID-045`) for
   PR->spec traceability. Then `lc attach ITEM pr <url>`.
7. Reflect: `lc attach STEP reflection "<text>"`. Freeform - friction opening the PR
   (rebase conflicts, force-push surprises, gh/PR issues) or "clean". Skip only if truly nothing.
8. `lc done STEP done` (-> watch-ci). One-line summary. EXIT.

Never merge. Never open a second PR for a branch. No emdashes.
