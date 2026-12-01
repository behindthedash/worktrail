## Context

See `proposal.md` for the incident and the live evidence. The mechanics a terminal-run
reconciliation has to respect, verified in this checkout:

- `cmd_finish` (`src/worktrail/router/run_record.py:1241`) validates the status, runs the
  Route-A/scope/merge-state/review-thread gates, stamps `status: done` + `completed_at` +
  `final_status`, writes the record atomically (`_save`, `:443`), then releases the run's local
  and remote spec claim and prints its JSON result. Nothing in that path reads
  `handoffs_consumed` (`grep -n handoffs_consumed src/worktrail/router/run_record.py` hits only
  the default/`set-list` documentation).
- `sweep-orphans` and `reconcile` reuse the same implementation (`:2421`, `:1556`), so one hook
  in `cmd_finish` covers every path that writes a terminal state — including records abandoned by
  a crashed dispatch and later swept.
- `COMPLETION_STATES` (`:269`) is a closed set of ten states. Three are PR-owning
  (`IMPLEMENTATION_COMPLETION_STATES`, `:285`), one is planning (`planned_ready_for_implementation`),
  one is investigation (`investigation_complete`), three are `blocked_*`, and two are `failed_*`.
- `work_queue.done` (`work_queue.py:1608`) and `release` (`:1892`) are the only sanctioned
  lifecycle mutations. `done(implementation_complete=True, run=<path>)` verifies the run record
  reached a PR-owning finish state with a PR and a clean worktree
  (`_run_record_implementation_evidence_missing`, `:330`); `done(planning_only=True)` satisfies the
  Route-C gate; `release` moves the brief back to `queue/` and stamps `released-at`, which feeds the
  automatic re-pick grace period.
- `claim_liveness` (`:1261`) returns `dead` only on positive evidence: same-host
  `claimed-by-pid`, no such process. A claim from another host, a pre-stamp brief, or an
  unreadable value is `unknown`. `queue_triage._claim_or_reclaim_stale` (`queue_triage.py:133`)
  already uses exactly this rule to release and re-claim a dead owner's brief, so terminal
  reconciliation is applying an established judgment, not inventing one.
- `handoffs_consumed` is the only durable run→brief link. Its genuinely readable shapes are a
  list of ids and a single bare id; a JSON array or comma-joined string stored as a scalar is data
  corruption (`classifier_coverage._consumed_ids`, `:191`). The field's writer is being made
  reliable by the active `batch-companion-executor-consumption` change; this change consumes it.
- `check_related_brief_claims._resolve_active_match` (`check_related_brief_claims.py:191`) resolves
  an id against `picked/` then `queue/` using `work_queue.resolve`, and treats `status: picked`
  as the only liveness signal (`:211`). `check()` (`:271`) partitions entries into `active` and
  builds the operator decision envelope.

## Goals / Non-Goals

**Goals:**

- Make a terminal run unable to leave a consumed brief silently stranded in `picked/`.
- Close what the terminal state proves, release what it does not, and never release work a
  completion state says landed.
- Reuse `claim_liveness`, `done`, `release`, and the existing consumed-id normalization — one
  implementation of each rule.
- Stop the collision guard from reporting a positively dead claim as a live collision, without
  ever inferring death from absent evidence.

**Non-Goals:**

- Discovering briefs not named in `handoffs_consumed`; there is no other durable link, and
  guessing from `request_summary` or branch names was rejected (exactly the silent mismatch the
  queue tooling avoids).
- Changing `claim`, `done`, or `release` semantics, or their ownership block.
- Rewriting the skill procedure that performs per-brief closure (`auto-mode.md:54`, the
  `batch-companion-executor-consumption` change's territory). The code hook makes a skipped
  procedure non-fatal; it does not replace it.
- Recovering briefs stranded before this change ships, or the three briefs in the incident; that
  is an operational cleanup, not code.

## Decisions

- **Reconcile at finish, not in a new command.** The defect is a procedure step that is skipped
  when a run dies early, so another documented step or a standalone `reconcile` subcommand would
  have the same failure mode — nothing calls it. `cmd_finish` is the single seam every terminal
  state passes through, including swept orphans, so the guarantee is code-enforced. A separate
  command was rejected as restating the bug in a new place.

- **Reconcile only after the terminal record is saved.** `done --run` verifies the record's
  `status`, `final_status`, `pull_request`, and worktree cleanliness; running the reconciliation
  before `_save` would make every `done --run` refuse because the record was not yet terminal.
  The save is atomic and complete before any brief is touched.

- **The terminal state, not the brief, decides done vs release.** A PR-owning state proves the
  consumed work is in the run's PR, so the brief is closed with the record as evidence. A
  planning or investigation completion proves its own kind of completion. A `blocked_*` or
  `failed_*` state proves nothing landed, so the brief returns to `queue/`. Release-everything
  was rejected: it would re-queue work a completed run already shipped. Close-everything was
  rejected: a failed run's brief would be stamped done with no landing evidence.

- **A refused closure is reported, never silently downgraded.** `done` can legitimately refuse
  (a dirty worktree, a Route-C brief whose route disagrees with the terminal state, a
  consolidation brief with unevidenced sub-items). In that case the brief stays picked and the
  refusal is printed. Falling back to `release` for a completion state was rejected because
  `queue/` would re-dispatch work the run says landed. The warning is the operator's signal.

- **Ownership is dispatch-id match or positive deadness.** A run claimed its briefs under its
  dispatch id (the incident's `claimed-by` is literally the record's `dispatch_id`), so a match
  is direct evidence. Without a match, only `claim_liveness == "dead"` permits reconciliation;
  `live` and `unknown` do not. This mirrors `_claim_or_reclaim_stale`'s rule and prevents a run
  record naming a brief that another live session is actually working from stealing it. The
  lifecycle calls are then made unqualified (no `by`), which the ownership block already treats
  as "no ownership claimed"; the ownership decision has already been made explicitly.

- **Release behavior is the existing release.** It returns the brief to `queue/`, stamps
  `released-at`, and drops `batch-primary:`; the dashboard's `recently-released` grace period then
  prevents an immediate re-pick of work another terminal run just attempted. No new queue field
  or state is introduced.

- **Malformed `handoffs_consumed` shapes are reported, not guessed.** Reusing
  `classifier_coverage._consumed_ids` keeps one interpretation of the field and inherits its
  refusal to split a JSON array or comma-joined string. Guessing would reconcile briefs the
  record never actually named.

- **Best-effort, reported on stderr.** The terminal state is already durable when reconciliation
  runs. Making `finish` fail would be untruthful (the run did finish) and could make callers
  retry a write that succeeded. The PR-label correction in the same function already establishes
  this posture. Each reconciled or skipped id is named so nothing disappears silently, and a
  later `finish` call re-runs idempotently (a closed/released brief is no longer `picked`).

- **The collision guard adds liveness without changing its conservative default.** `unknown`
  stays active, because absence of pid/host evidence is not evidence of death; only `dead` is
  excluded. The dead entry is surfaced in `check()`'s warning text rather than dropped, so the
  stranded claim remains visible to the operator even though it no longer raises a false
  collision prompt.

## Risks / Trade-offs

- [`done --run` refuses because the completed run's worktree still has uncommitted changes] →
  the brief stays picked and the refusal is printed, which is the honest outcome: the run claims
  completion but left work behind. The operator can release it deliberately after inspecting.
- [A brief legitimately left picked for a human is released by the terminal hook] → only briefs
  named in `handoffs_consumed` are considered, and a live owner is never touched. A run that
  wants a brief to stay claimed must not list it as consumed, or must keep a live claim.
- [Another machine holds the claim] → liveness is `unknown`, so the brief is left alone and
  reported; no cross-machine force-release is attempted.
- [Reconciliation exposes a queue write failure after the terminal state is written] → the run
  still reports its terminal status truthfully and names the failed brief; a subsequent
  `release` or a later `finish` retry can complete it.
- [The dead-claim exclusion hides a real but slow claimant] → a process that exists reads `live`
  (or `unknown` across hosts), so it is still reported; only a provably gone pid is excluded.

## Migration Plan

None. The behavior activates on the next terminal `finish`; no record, queue, or config schema
changes. Rollback is a code revert, and briefs already reconciled remain validly closed or
released.
