# terminal-run-brief-release Specification

## Purpose

Make a terminal GO run unable to leave the work-queue briefs it consumed stranded in `picked/`:
when the run record reaches a terminal state, close the briefs that state proves complete,
release the rest back to the queue, and leave a claim held by another live owner untouched —
reusing the queue's own claim-liveness and `done`/`release` semantics.

## ADDED Requirements

### Requirement: Terminal finish reconciles the record's consumed briefs

When a run record is written with a terminal completion state, the system SHALL read its
`handoffs_consumed` field and reconcile every named brief that is still in the work queue's
`picked/` directory with frontmatter `status: picked`. The reconciliation SHALL run after the
terminal record has been saved, and SHALL apply to every path that writes a terminal state
through the same finish implementation, including a swept orphan record. A brief that no longer
resolves in `picked/`, resolves ambiguously, or carries any status other than `picked` SHALL NOT
be mutated.

#### Scenario: A failed run releases the briefs it consumed

- **WHEN** a record reaches `failed_recoverable` and names brief `A` in `handoffs_consumed`,
  and `A` is still in `picked/` with `status: picked`
- **THEN** the terminal write completes and `A` is returned to `queue/`

#### Scenario: An already-closed brief is not touched

- **WHEN** the record names brief `B`, but `B` is in `picked/` with `status: done`
- **THEN** `B` is neither closed again nor released, and its file is unchanged

#### Scenario: A swept orphan record reconciles the same way

- **WHEN** an abandoned non-terminal record is terminalized through the sweep path and its
  `handoffs_consumed` names a brief still `picked`
- **THEN** that brief is reconciled exactly as a directly finished record's brief would be

### Requirement: The terminal state selects the closure

Reconciliation SHALL choose the outcome from the record's `final_status`: the three PR-owning
completion states (`completed_and_merged`, `completed_pr_open`,
`completed_awaiting_human_approval`) SHALL close the brief as implementation-complete using the
run record as evidence; `planned_ready_for_implementation` SHALL close it planning-only;
`investigation_complete` SHALL close it as done; and the three `blocked_*` states plus
`failed_recoverable` and `failed_terminal` SHALL release it back to `queue/`. A completion
state SHALL NOT be downgraded to a release when closing is refused; the brief SHALL remain
`picked` and the refusal SHALL be reported.

#### Scenario: A merged run closes its consumed brief as implemented

- **WHEN** the record finishes `completed_and_merged` with a `pull_request` and names brief `C`
- **THEN** `C` is closed done through the run-record-evidenced implementation-complete path

#### Scenario: A planning completion closes planning-only

- **WHEN** the record finishes `planned_ready_for_implementation` and names brief `D`
- **THEN** `D` is closed done in planning-only mode

#### Scenario: A blocked run releases its brief

- **WHEN** the record finishes `blocked_product_decision` and names brief `E`
- **THEN** `E` is returned to `queue/` and is not marked done

#### Scenario: A refused completion closure stays picked

- **WHEN** the record finishes `completed_pr_open` but the evidenced closure refuses for `F`
- **THEN** `F` remains in `picked/` with `status: picked`, is not moved to `queue/`, and the
  refusal is reported

### Requirement: Only the finishing run's own claim is reconciled

For each named brief, the system SHALL reconcile it only when the claim is attributable to the
finishing run: its `claimed-by` equals the record's `dispatch_id`, or the queue's
`claim_liveness` rule reports `dead` on positive evidence that the claiming process on this host
no longer exists. When liveness is `live` and `claimed-by` does not match the record's
`dispatch_id`, or is `unknown` with no such match, the brief SHALL be left unchanged and
reported. Missing, foreign-host, or unreadable pid/host evidence SHALL be treated as `unknown`,
never as `dead`.

#### Scenario: A dispatch-id match is reconciled

- **WHEN** the brief's `claimed-by` equals the finishing record's `dispatch_id`
- **THEN** the brief is reconciled according to the terminal state

#### Scenario: A provably dead claim without a dispatch-id match is reconciled

- **WHEN** the record has no `dispatch_id`, but the brief's claim carries this host and a pid
  that no longer exists
- **THEN** the brief is reconciled according to the terminal state

#### Scenario: Another live owner's claim is left alone

- **WHEN** the brief's claim carries this host and a pid that still exists, and `claimed-by`
  does not match the record
- **THEN** the brief remains picked and the skip is reported

#### Scenario: Absent liveness evidence is not death

- **WHEN** the brief's claim carries no pid/host stamp, or was made on another host, and does
  not match the record's `dispatch_id`
- **THEN** the brief remains picked and the skip is reported

### Requirement: Reconciliation reuses the queue lifecycle and reports every outcome

Reconciliation SHALL mutate briefs only through the existing `done` and `release` operations, so
their evidence gates, closure notes, timestamps, and write verification all apply; it SHALL NOT
move or rewrite a brief file directly. It SHALL normalize `handoffs_consumed` with the existing
consumed-id normalization and SHALL NOT parse a shape that cannot be read as ids — a JSON array
or comma-joined string stored as a scalar SHALL be reported as malformed. For every named id the
system SHALL report whether it was closed, released, or skipped and why. A reconciliation error
or refusal SHALL NOT change the terminal write's exit status or stdout JSON. Reconciliation
SHALL be idempotent: a brief already closed or released by a prior invocation SHALL be skipped,
not mutated again.

#### Scenario: Lifecycle ownership stamps apply

- **WHEN** a terminal run releases a consumed brief
- **THEN** the result is the `release` operation's own outcome, including its `queue/` move and
  `released-at` stamp

#### Scenario: A malformed consumed set is reported, not guessed

- **WHEN** `handoffs_consumed` holds a JSON-encoded array or a comma-joined string instead of
  ids
- **THEN** no brief is reconciled from it and the malformed value is reported

#### Scenario: A queue failure does not fail the finish

- **WHEN** reconciling a consumed brief raises or the queue operation returns an error
- **THEN** the terminal state remains written, `finish`'s exit status and stdout JSON are
  unchanged, and the failure is reported

#### Scenario: Reconciliation is idempotent

- **WHEN** the same terminal record is finished again after its consumed briefs were already
  reconciled
- **THEN** no brief is mutated again because none remains in `picked/` with `status: picked`
