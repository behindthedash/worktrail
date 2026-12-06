## 1. Terminal-run brief reconciliation

- [x] 1.1 In `src/worktrail/workqueue/work_queue.py`, add the terminal-run reconciliation helper
      and its terminal-state classification. Given the consumed brief ids, the final status, the
      run path, the run id, and the optional dispatch id, it must: resolve each id against
      `picked_dir()`; skip (and report) anything that does not resolve uniquely or whose
      frontmatter `status` is not `picked`; skip a brief whose claim is neither attributable to
      this run (`claimed-by` equals the dispatch id) nor provably dead (`claim_liveness` returns
      `dead`, never inferring death from missing pid/host or a foreign host); then close or
      release through the existing lifecycle functions only. Map the terminal state: the three
      PR-owning states to `done(..., implementation_complete=True, run=<run path>)`,
      `planned_ready_for_implementation` to `done(..., planning_only=True)`,
      `investigation_complete` to plain `done`, and every `blocked_*`/`failed_*` state to
      `release`. A refused closure leaves the brief picked and is reported, never downgraded to a
      release. Invoke `done`/`release` unqualified (no `by`) because the ownership decision was
      already made explicitly; catch per-brief failures so one brief cannot abort the rest.
      Return a report partitioning ids into closed, released, skipped (with a reason), and
      failed, for the caller to print.
      (Requirements: Terminal finish reconciles the record's consumed briefs; The terminal state
      selects the closure; Only the finishing run's own claim is reconciled; Reconciliation
      reuses the queue lifecycle and reports every outcome)
      In `tests/workqueue/test_work_queue.py`, cover with a temporary `picked/`: each terminal
      class choosing its outcome (a completed state closing through the run-evidenced path, a
      planning state closing planning-only, a failed state releasing with `released-at`); a
      dispatch-id match reconciled while a live foreign claim and an unknown foreign claim are
      skipped and reported; a dead same-host claim reconciled without a dispatch id; a
      non-`picked` brief and an unresolvable id skipped; a refused `done` leaving the brief
      picked and reported; and a repeat invocation mutating nothing (idempotence).
      files: src/worktrail/workqueue/work_queue.py tests/workqueue/test_work_queue.py

- [x] 1.2 In `src/worktrail/router/run_record.py`, call the reconciliation helper from
      `cmd_finish` after `_save` has written the terminal state, so the run-evidenced closure
      verifies a record that is already `status: done` with its `final_status` and
      `pull_request`. Normalize `handoffs_consumed` through the existing
      `classifier_coverage._consumed_ids`, reporting any malformed shape (a JSON array or
      comma-joined string stored as a scalar) instead of parsing it. Import both modules locally
      inside the helper the way the PR-label correction is imported, to keep the import graph
      acyclic. Print every closed, released, skipped, and failed outcome to stderr; leave
      `finish`'s exit code and stdout JSON unchanged when reconciliation fails or a closure
      refuses, since the terminal record is already durable. Document the new behavior in the
      module docstring's `finish` entry.
      (Requirements: Terminal finish reconciles the record's consumed briefs; Reconciliation
      reuses the queue lifecycle and reports every outcome)
      In `tests/router/test_run_record.py`, add CLI-level coverage with a temporary
      `$WORK_QUEUE_DIR`: a `failed_recoverable` finish releases a `picked` consumed brief; a
      `completed_and_merged` finish closes one through the run-evidenced path; a brief no longer
      `picked` is untouched; a live foreign claim is skipped and reported; a malformed
      `handoffs_consumed` scalar reconciles nothing and is reported; a queue-path failure leaves
      the record terminal and `finish` returning zero; and an unchanged record (no consumed
      briefs) keeps the exact existing stdout JSON.
      files: src/worktrail/router/run_record.py tests/router/test_run_record.py
      depends: 1.1

## 2. Dead-claim collision determination

- [x] 2.1 In `src/worktrail/router/check_related_brief_claims.py`, make active-match resolution
      liveness-aware. `_resolve_active_match` must keep returning a `picked` brief's entry but
      carry its `owner_liveness` from `work_queue.claim_liveness`, and `check()` must partition
      entries: `dead` claimants are excluded from `active` and named in the result's warning
      text; `live` and `unknown` claimants stay active (never infer death from a missing stamp
      or a foreign host). Do not change the run-record enrichment path or the fail-open
      behavior.
      (Requirement: Active-Claim Determination)
      In `tests/router/test_check_related_brief_claims.py`, cover a picked brief with a live
      same-host pid reported active with `owner_liveness: live`; a picked brief with a reaped pid
      excluded from `active` and named in the warning; a foreign-host claim and a pre-stamp claim
      still active as `unknown`; and the existing done/queued exclusions unchanged.
      files: src/worktrail/router/check_related_brief_claims.py tests/router/test_check_related_brief_claims.py

## 3. Verification

- [x] 3.1 [e2e] Run `PYTHONPATH=src python3.14 -m pytest -q
      tests/workqueue/test_work_queue.py tests/router/test_run_record.py
      tests/router/test_check_related_brief_claims.py`, then `PYTHONPATH=src python3.14 -m pytest
      -q` and `PYTHONPATH=src python3.14 -m worktrail.orchestrator.orchestrate check`, then
      `python3.14 scripts/ci/ruff_pinned.py check .`, `python3.14 scripts/ci/ruff_pinned.py
      format --check .`, and `python3.14 scripts/ci/check_shebang_exec_bits.py`. In a scratch
      queue and run-record directory, reproduce the incident shape: claim a brief under a
      dispatch id, start a record with that brief in `handoffs_consumed`, and finish it
      `failed_recoverable` with the claim's pid changed to a reaped pid; confirm the brief
      returns to `queue/` with `released-at` and that a subsequent related-brief check does not
      report it as a collision.
      Repeat with `completed_and_merged` plus a `pull_request` and confirm the brief is closed
      done. Run `openspec validate release-consumed-briefs-on-terminal-run --strict` and
      `worktrail-compile openspec/changes/release-consumed-briefs-on-terminal-run`.
      depends: 1.1, 1.2, 2.1
