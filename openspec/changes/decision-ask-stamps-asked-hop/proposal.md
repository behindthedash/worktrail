## Why

`worktrail-decision ask` never records the `asked` hop on the originating run record.
`ask()` (`src/worktrail/workqueue/decisions.py:315-517`) persists `--run-record` only into the
decision's frontmatter (`:419`) and stamps the brief `awaiting-decision`, but
`grep -n "record_decision_event" src/worktrail/workqueue/decisions.py` returns no matches. The
lifecycle therefore depends on every caller remembering a second command, and the procedure docs
still teach exactly that:
`skills/worktrail-go/references/decision-queue.md:105` and `:144`,
`spec-collision-check.md:161` and `:244`, and
`related-brief-collision-check.md:114` and `:165-166` all say to run
`worktrail-run-record decision "$RUN" --event asked --decision-id "$DECISION"` by hand after
filing.

That second step is easy to omit and its omission is silent. `poll_run.unresolved_decision_ids()`
(`src/worktrail/router/poll_run.py:118`) discovers a pending decision only from unresolved
`pending_decisions` entries, and the finish branch (`:177`) is what prints it; a run that files a
real decision but skips the manual stamp finishes
`blocked_product_decision` with an audit trail that never shows a human was asked, so poll-based
resume never surfaces it as `pending_user_decision`. The drain reads the same audit list. The
filing path already has the run-record path in hand — `ask()` accepts `--run-record` — so the hop
can be stamped where the decision is created rather than in four documentation procedures that
each have to reproduce it.

The brief is fresh and the repo is active (`gh repo view --json isArchived,name` →
`{"isArchived":false,"name":"worktrail"}`). No active change or PR covers it: `grep -rn
"pending_decisions\|event asked\|\[asked\]" openspec/changes/*/proposal.md
openspec/changes/*/tasks.md` found no hits, and the nearest prior work (the versioned
pending-decision envelope) shipped the audit list and the manual call sites, not automatic
stamping.

## What Changes

- **`ask()` stamps the `asked` hop itself when it is given a run record.** After the decision
  record and brief stamp/release are written, `ask()` calls `run_record.record_decision_event()`
  with the run-record path the caller already supplies and the new decision id. The existing
  helper is already idempotent per `(event, decision_id)`, so a re-run that converges on an
  existing decision adds no duplicate hop. An ask with no `--run-record` behaves exactly as
  today.
- **The CLI reports the hop.** `ask --run-record ... --json` gains a `run_record_event` field
  (`recorded` or `already-recorded`) so the caller can tell whether the audit list was written,
  and `--run-record`'s help text documents that the hop is automatic.
- **The procedures stop teaching the manual step.** Every auto-mode filing block adds
  `--run-record "$RUN"` to its `worktrail-decision ask` invocation and drops the now-redundant
  `worktrail-run-record decision ... --event asked` line; the audit-trail section says filing
  stamps `asked` and later hops are stamped by their own actors.
- **The docs contract test follows the new shape.** `test_auto_mode_filing_blocks_stamp_the_asked_audit_hop`
  currently requires the manual `--event asked` line in every block; it becomes the check that
  each block delegates the hop by passing `--run-record "$RUN"` to `ask` before `run-record
  finish`.

## Capabilities

### Modified Capabilities

- `pending-user-decision-dispatch`: "Decision lifecycle is auditable across dispatch modes" now
  requires the filing operation itself to stamp `asked` when a run record is supplied, rather
  than leaving that hop to caller discipline.

## Impact

- **Code**: `src/worktrail/workqueue/decisions.py` (`ask()`: one lazily-imported
  `record_decision_event` call plus a result key; the `--run-record` CLI help string).
- **Tests**: `tests/workqueue/test_decisions.py` (automatic hop, idempotent replay, no-run-record
  no-op, CLI round-trip), `tests/test_plugin_surface.py` (the auto-mode filing-block contract
  test).
- **Docs**: `skills/worktrail-go/references/decision-queue.md`,
  `skills/worktrail-go/references/spec-collision-check.md`,
  `skills/worktrail-go/references/related-brief-collision-check.md`.
- **Non-goals**: changing the `DECISION_EVENTS` vocabulary or the run-record line format; making
  `answer()`/`consume_answer()` stamp their own hops (those are human/resumer actions outside
  this filing defect); adding run-record provenance to the two programmatic `ask()` callers in
  `queue_triage.py`/`live.py` that do not currently pass one.
