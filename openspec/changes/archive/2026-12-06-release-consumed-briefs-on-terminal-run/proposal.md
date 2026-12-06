## Why

A GO run that consumes work-queue briefs can end in a terminal failure without ever returning
those briefs to the queue. The briefs stay in `picked/` with `status: picked`, claimed by a
process that no longer exists, and every later claim or collision check treats them as actively
worked.

Verified live from queue-triage brief `20261201-032057-briefs-stay-stuck-in-picked`:

- Run record `~/.worktrail/runs/wake-up-sooner/go-20261130-203024.yaml` records dispatch
  `go-b1cbdc3c66d24240`, `status: done`, `final_status: failed_recoverable`,
  `handoffs_consumed: [20261129-024627, 20261129-024639, 20261130-025508]`, and
  `pull_request: .../pull/547`.
- All three briefs are still in `~/work-queue/picked/` with `status: picked`,
  `claimed-by: go-b1cbdc3c66d24240`, and `claimed-by-pid: '2695942'`. `kill -0 2695942` fails:
  the claiming process is dead.
- No code releases them on a terminal finish. `src/worktrail/workqueue/work_queue.py:1261` has a
  real `claim_liveness()` helper (dead only on positive evidence), but its only call sites are
  `claim()` and `claim_batch()` (`:1370`, `:1393`); nothing in the finish path consults it.
- Per-brief `done`/`release` is procedure text only — `skills/worktrail-go/references/auto-mode.md:54`
  tells the agent to close each claimed brief, but a run that ends `failed_recoverable` (or any
  other terminal state before that step) never does. `cmd_finish`
  (`src/worktrail/router/run_record.py:1241`) writes the terminal state and releases the run's
  spec claim; it never looks at `handoffs_consumed`.
- The collision guard compounds it. `check_related_brief_claims._resolve_active_match`
  (`src/worktrail/router/check_related_brief_claims.py:191`) treats any brief with
  `status: picked` as an active claim — its only guard is the status check at `:211` — so a
  claim whose owner is provably dead is reported to the operator as a live collision.

The cost is a self-reinforcing queue stall: the brief cannot be re-picked (it is not in
`queue/`), the operator is warned about a collision that does not exist, and the only recovery is
the manual `release` the failed run was supposed to perform. No active change under
`openspec/changes/` covers terminal-run brief reconciliation; `quarantine-recovery-command`
covers orchestrator group quarantines, a different mechanism.

## What Changes

- **Terminal finish reconciles the briefs the record says it consumed.** After `cmd_finish`
  writes the terminal state, it reads `handoffs_consumed` and, for every named brief still in
  `picked/` with `status: picked`, either closes it or releases it according to the terminal
  state. The same hook covers the other paths that call the same finish implementation
  (`run-record reconcile`, `sweep-orphans`).
- **The terminal state selects the outcome.** The three PR-owning completion states close the
  brief as implementation-complete, verified against the run record (`done --run` semantics);
  `planned_ready_for_implementation` closes planning-only; `investigation_complete` closes done;
  every `blocked_*` and `failed_*` state releases the brief back to `queue/`. A refused closure
  leaves the brief picked and is reported — a completion state is never downgraded to a release.
- **Only this run's own claim is reconciled.** A brief is reconciled when its `claimed-by` equals
  the record's `dispatch_id`, or when `claim_liveness` reports `dead` (positive evidence the
  claiming process is gone). A live claim held by a different owner, or an unknown claim with no
  dispatch-id match, is left untouched and reported. The liveness decision reuses the existing
  `claim_liveness` rule; missing pid/host evidence is `unknown`, never `dead`.
- **The collision guard stops calling a dead claim a collision.** `_resolve_active_match` carries
  the claimant's `claim_liveness` and only reports a `picked` brief as active when it is not
  positively dead; a dead-claim skip is surfaced in the check's warning text so the stranded
  brief stays visible.
- **Reuse, not a parallel lifecycle.** Reconciliation mutates briefs only through the existing
  `work_queue.done`/`release` operations (their gates, closure notes, timestamps, and write
  verification all apply) and normalizes `handoffs_consumed` with the existing consumed-id
  normalization (`classifier_coverage._consumed_ids`). Malformed consumed shapes (a JSON array or
  comma-joined string stored as a scalar) are reported, never parsed. Reconciliation is
  best-effort: a queue failure cannot change `finish`'s exit status or stdout JSON, because the
  terminal record has already been written.

Non-goals: finding briefs the record never named (there is no other durable link from a run to a
brief); changing `claim`/`done`/`release` semantics; releasing a claim another live process
holds; rewriting the skill procedure text (the active `batch-companion-executor-consumption`
change owns it, and this change makes a skipped procedure non-fatal); and cleaning up the three
specific briefs named in the incident (operational, not a code deliverable).

## Capabilities

### New Capabilities

- `terminal-run-brief-release`: code-enforced reconciliation of a terminated run's
  `handoffs_consumed` briefs — close what the terminal state proves, release the rest, and never
  leave a dead claim silently holding `picked/`.

### Modified Capabilities

- `related-brief-collision-guard`: active-claim determination consults claimant liveness, so a
  positively dead claim is not reported as a live collision.

## Impact

- `src/worktrail/workqueue/work_queue.py`: the terminal reconciliation helper, its terminal-state
  classification, and the ownership decision (reusing `claim_liveness`, `done`, `release`).
- `src/worktrail/router/run_record.py`: `cmd_finish` invokes the helper and reports every
  outcome on stderr; `handoffs_consumed` normalization reuses
  `classifier_coverage._consumed_ids`.
- `src/worktrail/router/check_related_brief_claims.py`: liveness-aware active-match resolution.
- Tests: `tests/workqueue/test_work_queue.py`, `tests/router/test_run_record.py`,
  `tests/router/test_check_related_brief_claims.py`.
- No new console script, run-record field, journal schema, policy key, or dependency. No
  existing command's stdout/exit contract changes. Skill reference text is untouched (see
  Non-goals).
