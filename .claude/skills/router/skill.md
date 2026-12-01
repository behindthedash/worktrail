---
name: router
description: GO v2 front door internals — policy resolution, run records, resume dashboard, and PR label correction for src/worktrail/router
triggers:
  files:
    - src/worktrail/router/**
  keywords:
    - worktrail-go
    - worktrail-classify
    - worktrail-dashboard
    - worktrail-run-record
    - worktrail-pre-pr-gate
    - worktrail-land-pr
    - worktrail-reconcile-stack
    - selected_route
    - pre_pr_cmd
    - integrate_smoke_cmd
    - compile marker
    - .compile-ok
    - stacked PR
    - trigger PR
    - stack manifest
    - task_paths
    - force-with-lease
    - mergeability
    - statusCheckRollup
---

You are working on **worktrail's router**: the deterministic front-door surface behind `/go` —
route classification, resume-dashboard state detection, run records, repo policy, and the
PR-landing/gating scripts every route composes with.

## Domain purpose
The router maps a free-text request onto routes A–J (plus risk, autonomy gates, and confidence),
tells a resumed session where a target repo's specs stand, records every run as machine-readable
YAML, and provides the shared gates and pipelines a PR-opening route must use. Its outputs are
deterministic and stdlib-only wherever possible so they can be asserted exactly and tested
without an agent or network.

## Business rules / invariants
- **Classification returns structured JSON, not prose.** `classify.py` maps the request plus
  optional repo-state signals onto routes A–J; `test_classify.py` and the routing cassette pin
  the exact output. `risk` is a request-text heuristic with no diff visibility, so
  `pre_pr_gate.resolve_pr_labels()` re-caps it to `low` when `is_docs_only()` confirms from the
  real diff that only docs changed.
- **The dashboard is deterministic file inspection.** `dashboard.py` scans `docs/specs/*/` and
  OpenSpec changes, computes each spec's lifecycle stage and next action, and emits a table or
  JSON with no network and no agents; detection is by exclusion + content because on-disk spec
  conventions span naming eras.
- **Run records are the audit log, and `finish` enforces semantics.** One YAML per run under
  `<run_record_dir>/<repo-name>/<run-id>.yaml` (default `$WORKTRAIL_HOME/runs`, normally
  `~/.worktrail/runs`). `finish` requires an explicit completion state, blocks route A from
  finishing on an implementation-completion state unless a decision was recorded, and on those
  states code-enforces the pre-PR scope review plus the merge-state and review-thread gates
  (the latter two whenever the record carries a `pull_request`). PR-label correction is
  best-effort and never changes `finish`'s exit code.
- **`worktrail-pre-pr-gate` is universal and default-deny.** Every route that opens a PR must
  pass it before `gh pr create`. It runs the repo's `pre_pr_cmd` (falling back to
  `integrate_smoke_cmd`) after the deterministic drift checks and exits 2 when neither is
  configured rather than passing silently. Exit codes are a contract: 1 spec-sync drift,
  3 clarification integrity, 4 DoD verification, 5 req/AC coverage, 6 capability-spec Purpose,
  otherwise the command's own code. The docs-only and promotion fast paths are narrow — any
  ambiguity falls through to the full gate. A PASS with `--risk` prints the `go:risk-*` /
  `go:no-automerge` labels the PR must carry.
- **Compile markers are content fingerprints, not timestamps.** `check_compile_markers` re-derives
  `runplan.fingerprint(change_dir, tasks)` and compares it to the change's `.compile-ok`; only
  `ok` passes (`missing` and `stale` fail). It checks changed `openspec/changes/<id>/tasks.md`
  only; archived changes under `openspec/changes/archive/` are historical and skipped.
- **`worktrail-land-pr` is the one PR-landing pipeline.** Every PR-opening caller
  (`queue_triage.py`, `drain.py`, `orchestrator/integrate.py` group PRs, and sdd-workflow prose)
  composes with `land_pr()` instead of reimplementing commit -> compile markers -> preflight
  gate/labels -> push -> PR -> CI watch -> merge-state/review-thread gates -> finish. A refusal
  in the first four steps must never touch the remote.
- **`worktrail-reconcile-stack` only reconciles the PRs it is explicitly given.** Invoked as
  `worktrail-reconcile-stack --repo <checkout> --trigger-pr <n> --manifest <stack.json>`, it
  requires the trigger in the manifest and validates unique positive PR numbers, known parents,
  non-empty repo-relative `task_paths` (no absolute paths or `..`), no cycles, and one connected
  component containing `--trigger-pr`. It never infers a missing edge, inspects PRs outside the
  manifest, merges a PR, or arms auto-merge.
- **Descendants refresh in dependency order, through closed and merged nodes.** `skipped`
  (closed/merged) and `already_current` do not block descendants; only `failed`/`blocked` do,
  and independent branches continue after a failure. An `already_current` PR is still inspected
  and gated. The trigger must belong to the resolved repo, two manifest PRs sharing a head
  branch fail as ambiguous, and a live base that names a different manifest PR's head than the
  declared parent fails rather than being guessed through.
- **A refresh is isolated, scoped, gated, and lease-published.** Per open PR it re-reads live
  head/base, refuses a dirty local worktree for that branch, rejects a head that is not the
  observed branch in `origin` (fork heads are unsupported), fetches `refs/pull/<n>/head` plus
  the live base, and checks the fetched object IDs still match. In a detached temporary
  worktree it merges the base with no strategy override, requires the PR-only diff
  (`base..HEAD`) to stay inside `task_paths`, requires a fresh compile marker for every changed
  OpenSpec `tasks.md`, and runs
  `worktrail-pre-pr-gate --risk medium --gates "" --target-branch <base> --route D`. It then
  re-reads live head/base, pushes only with
  `--force-with-lease=refs/heads/<head>:<observed head>`, and verifies state/head/base again.
  Any drift, conflict, scope violation, gate failure, or race stops that PR before publishing
  (or reports a post-publish race as failed and requires a rerun).
- **Outcome fields are not interchangeable.** Each descendant reports exactly one of
  `refreshed`, `already_current`, `skipped`, `blocked`, or `failed`; `mergeability`
  (`MERGEABLE|CONFLICTING|UNKNOWN`), `merge_state`, and `checks`
  (`success|failure|pending|none`) are separate. `UNKNOWN` mergeability and `pending` checks are
  never reported as a successful merge. The JSON also carries `inspected_descendants` and
  `limitations`, so an omitted PR is visibly uninspected rather than silently assumed clean.
  Exit 0 means every listed descendant is refreshed/already-current/skipped; exit 1 means any
  failed/blocked; exit 2 is an invalid manifest or unsafe repository state (JSON on stderr).
- **Post-hoc risk-label correction uses the REST endpoint, not `gh pr edit`.** `pr_labels.py`
  exists because headless one-shot PRs can bypass the interactive label hook; it adds labels via
  `gh api repos/OWNER/REPO/issues/N/labels -X POST` because `gh pr edit` routes through a
  GraphQL mutation that fails on repos with a legacy Projects (classic) board.

## Critical files
- `classify.py` — deterministic A–J route classifier; structured JSON pinned by the cassette
- `dashboard.py` — resume dashboard / spec lifecycle detection by exclusion + content
- `run_record.py` — run-record YAML lifecycle and the `finish` completion/approval/merge gates
- `policy.py` — repo policy resolution (`pre_pr_cmd`, `integrate_smoke_cmd`, `run_record_dir`,
  routing)
- `pre_pr_gate.py` — the universal pre-PR gate; exit codes, drift checks, docs-only/promotion
  fast paths, and `resolve_pr_labels()`
- `land_pr.py` — the shared PR-landing pipeline every PR-opening caller composes with
- `check_compile_markers.py` — `.compile-ok` fingerprint freshness check (ok/missing/stale)
- `reconcile_stack.py` — `worktrail-reconcile-stack`: explicit-manifest stacked-PR descendant
  refresh; procedure in `docs/reconcile-stacked-prs.md`
- `pr_labels.py` — `worktrail-ensure-pr-label`; REST-based `go:risk-*` correction for headless
  one-shot PRs

## Critical Rules
- Never open a PR without a passing `worktrail-pre-pr-gate`; never treat an unconfigured gate
  (exit 2) as a pass.
- Never bypass a missing or stale compile marker, and never "fix" one by editing the marker
  instead of recompiling the change.
- Never infer stack edges or reconcile an unlisted PR — the manifest is the authorization
  boundary; do not widen `task_paths` to make a diff pass.
- Never merge or request auto-merge from the reconcile path.
- Never push a refreshed branch without the force-with-lease against the observed head and the
  post-push head/base re-check; a detected race is a rerun, not a guess.
- Never report `UNKNOWN` mergeability or `pending` checks as a successful merge.

---
**Last Updated:** 2026-12-01
