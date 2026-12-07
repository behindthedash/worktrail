## Purpose

A data-driven remediation table in `drain.py` that pairs each safe,
unattended-recoverable `detect_stage()` stage with a finder and an action, so
adding a new stall-remediation category is a one-line table entry instead of
a new hand-written function plus two call sites plus a new summary-dict key.
Deliberately excludes `orchestrator-stuck` (`fanout_failed`), which stays
human-recovery-only.
## Requirements
### Requirement: Data-driven remediation table
The system SHALL maintain a `REMEDIATION_TABLE` in `drain.py` that pairs each
safe, unattended-recoverable `detect_stage()` stage with a finder function
(returns findings for that stage across `--repos-root`) and an action
function (applies the remediation to one finding). Adding a new safe
remediation category SHALL require only a new table entry, not a new
top-level sweep function or a new call site inside `drain()`.

#### Scenario: Table drives the sweep, not hand-written per-stage loops
- **WHEN** `drain()`'s unattended sweep runs (pre-loop or post-loop pass)
- **THEN** it iterates `REMEDIATION_TABLE` once via a single generic sweep
  function, rather than calling one hardcoded function per stage

### Requirement: Per-finding failure isolation
The system SHALL catch any exception raised by a remediation action for one
finding and continue processing the remaining findings — in that stage and
in every other table entry — rather than aborting the sweep.

#### Scenario: One finding's remediation fails
- **WHEN** a remediation action raises for one finding (e.g. `gh pr create`
  fails, or the spawned process errors)
- **THEN** the sweep logs the failure with the stage's log label and the
  finding's repo/spec id, and continues to the next finding and the next
  table entry

### Requirement: `orchestrator-stuck` is never auto-remediated
The system SHALL NOT include the `orchestrator-stuck` (`fanout_failed`) stage
in `REMEDIATION_TABLE`.

#### Scenario: A spec is stuck with a fanout_failed sidecar
- **WHEN** `detect_stage()` reports a spec's stage as `orchestrator-stuck`
- **THEN** no table entry matches it and the unattended sweep takes no
  action on that spec — it remains visible on the dashboard for human
  recovery, exactly as before this change

### Requirement: Stale-bookkeeping remediation
The system SHALL detect specs in the `stale-bookkeeping` stage across
`--repos-root` — devkit specs and OpenSpec changes alike — and, for each,
close out the affected stale task(s) using the mechanism native to the
finding's format and open a docs-only pull request, without invoking the
orchestrator. The finder SHALL carry each finding's format (`devkit` when the
dashboard row declares none, otherwise the row's `format`, e.g. `openspec`)
so the action can branch on it. The action SHALL NOT look for devkit
`TASK-*.md` files for an OpenSpec finding.

#### Scenario: A spec has one or more stale-bookkeeping tasks
- **WHEN** `detect_stage()` reports a devkit spec's stage as
  `stale-bookkeeping` with one or more stale task ids
- **THEN** the sweep flips each stale task's `status:` frontmatter field to
  `completed` via the existing devkit task-status-completion mechanism,
  commits the change on a short-lived branch, and opens a pull request
  carrying the `go:risk-low` label

#### Scenario: An OpenSpec change has one or more stale-bookkeeping tasks
- **WHEN** the common dashboard scan reports an OpenSpec change
  (`format == "openspec"`) as `stale-bookkeeping` with one or more stale
  task ids
- **THEN** the sweep, in the same short-lived fix-branch worktree, flips
  each stale task's checkbox in the change's `tasks.md`, runs
  `openspec archive -y <change-id>`, commits the resulting flip and archive
  move, and opens a docs-only pull request carrying the `go:risk-low` label
  whose body states the change was flipped and archived

#### Scenario: OpenSpec flip-and-archive reports an error
- **WHEN** the OpenSpec flip-and-archive step reports an error (e.g.
  `tasks.md` missing, unknown task ids with nothing to flip, or
  `openspec archive` failing)
- **THEN** the action raises and no commit, push, or pull request is
  attempted for that finding, leaving it to the sweep's per-finding failure
  isolation

#### Scenario: No stale-bookkeeping specs found
- **WHEN** no repo under `--repos-root` currently reports the
  `stale-bookkeeping` stage
- **THEN** the sweep performs no git or PR operations for this remediation
  category and the summary's `resumed_stale_bookkeeping` key is an empty list

### Requirement: Backward-compatible summary dict
`drain()`'s returned summary dict SHALL continue to include the
`resumed_quarantines`, `resumed_verify_pending`, `resumed_stale_bookkeeping`,
`resumed_sync_pending`, and `resumed_openspec_archive` keys with their
existing shape, and SHALL additionally include a `stuck_remediations` key
listing every identity flagged by the stuck-remediation detector during that
run.

#### Scenario: Summary dict after a sweep with all three categories present
- **WHEN** `drain()` completes a run in which findings existed for all three
  remediation categories
- **THEN** the returned summary dict contains non-empty
  `resumed_quarantines`, `resumed_verify_pending`, and
  `resumed_stale_bookkeeping` lists, each shaped like the existing two keys'
  result dicts

#### Scenario: Summary dict after a sweep with all four categories present
- **WHEN** `drain()` completes a run in which findings existed for all four
  prior remediation categories
- **THEN** the returned summary dict contains non-empty
  `resumed_quarantines`, `resumed_verify_pending`,
  `resumed_stale_bookkeeping`, and `resumed_sync_pending` lists, each
  shaped like the existing three keys' result dicts

#### Scenario: Summary dict after a sweep with all five categories present
- **WHEN** `drain()` completes a run in which findings existed for all five
  remediation categories
- **THEN** the returned summary dict contains non-empty
  `resumed_quarantines`, `resumed_verify_pending`,
  `resumed_stale_bookkeeping`, `resumed_sync_pending`, and
  `resumed_openspec_archive` lists, each shaped like the existing keys'
  result dicts

#### Scenario: Summary dict when no identity is stuck
- **WHEN** `drain()` completes a run in which no identity crossed the
  stuck-detection threshold
- **THEN** the returned summary dict's `stuck_remediations` key is an empty
  list

#### Scenario: Summary dict when an identity is stuck
- **WHEN** `drain()` completes a run in which one or more identities crossed
  the stuck-detection threshold
- **THEN** the returned summary dict's `stuck_remediations` key lists each
  flagged identity's remediation key, repo name, spec id, and the streak
  length that triggered the flag

### Requirement: Sync-pending remediation

The system SHALL detect devkit specs and active OpenSpec changes in the `sync-pending` stage across `--repos-root` and retain each finding's format, defaulting a dashboard row with no format to `devkit`. For each finding, it SHALL spawn a headless one-shot agent run of the format-native sync operation in an isolated remediation worktree: `/opsx:sync <change-id>` for an OpenSpec change, and developerkit spec-sync for a devkit spec. Before creating a new remediation worktree, the system SHALL fetch the configured base branch from `origin` and create the worktree from the resulting `origin/<base>` ref, not from the canonical checkout's local base branch. The developerkit sync SHALL reconcile the spec against merged code and write a `spec-sync` agent entry under `knowledge-graph.json`'s `metadata.analysis_sources`.

When a format-native sync exits successfully but produces no worktree diff, the system SHALL re-check the finding's stage. If it is still `sync-pending`, the action SHALL fail the finding rather than report a successful no-op or open a pull request. A finding that is no longer sync-pending at re-check may complete as a no-op. The generic remediation sweep SHALL retain its existing per-finding failure isolation.

#### Scenario: A spec is in the sync-pending stage

- **WHEN** `detect_stage()` reports a format-less devkit row as `sync-pending`
- **THEN** the finder records `format: devkit` and the sweep dispatches the developerkit spec-sync agent for that spec rather than `/opsx:sync`
- **AND** a successful sync records the `spec-sync` analysis source in the spec's knowledge graph before its resulting documentation diff is committed and proposed

#### Scenario: New remediation worktree uses refreshed remote base

- **WHEN** `origin/<base>` contains a commit that is absent from the canonical checkout's local `<base>` branch and the sweep starts a new sync-pending remediation
- **THEN** it fetches `origin <base>` before `git worktree add`, creates the remediation worktree from `origin/<base>`, and the sync branch includes the remote-only commit

#### Scenario: Existing sync remediation PR needs no new base refresh

- **WHEN** the finding's sync remediation branch already has an open pull request
- **THEN** the action returns that pull request without fetching or creating a remediation worktree

#### Scenario: OpenSpec sync-pending finding

- **WHEN** the common dashboard scan reports an active OpenSpec change as `sync-pending`
- **THEN** the finder records `format: openspec` and the sweep dispatches `/opsx:sync <change-id>` for that change

#### Scenario: A draft adds a title line to an existing canonical spec

- **WHEN** a sync exits zero and its draft adds a top-level
  `# <capability> Specification` line to an `openspec/specs/<capability>/spec.md`
  that already existed at base
- **THEN** the action rejects the draft by raising an error naming the spec
  path, and no commit, push, or pull request is attempted for that finding
- **AND** the sweep continues to other findings

#### Scenario: A draft that adds a newly created canonical spec lands

- **WHEN** a sync exits zero and its draft creates a new
  `openspec/specs/<capability>/spec.md` that did not exist at base
- **THEN** the action commits, pushes, and opens the pull request as before,
  regardless of whether the new file carries a title line

#### Scenario: A draft that edits only existing spec content lands

- **WHEN** a sync exits zero and its draft changes only requirement or
  scenario content beneath a pre-existing canonical spec's heading
- **THEN** the action commits, pushes, and opens the pull request as before

#### Scenario: A successful sync makes no diff but remains pending

- **WHEN** a format-native sync exits zero, leaves the remediation worktree unchanged, and the finding still evaluates to `sync-pending`
- **THEN** the action reports a remediation failure for that finding
- **AND** it does not open a pull request
- **AND** the sweep continues to other findings

#### Scenario: A no-diff finding was reconciled concurrently

- **WHEN** a format-native sync exits zero and leaves the remediation worktree unchanged, but the re-check no longer finds the spec `sync-pending`
- **THEN** the action completes as a no-op without opening a pull request

#### Scenario: No sync-pending specs found

- **WHEN** no repo under `--repos-root` currently reports the `sync-pending` stage
- **THEN** the sweep performs no spawn for this remediation category and the summary's `resumed_sync_pending` key is an empty list

#### Scenario: Reconciled OpenSpec change is not repeated

- **WHEN** a prior sync has made every declared structural delta visible in the canonical capability specs
- **THEN** the next drain sweep does not return that change as a sync-pending finding

### Requirement: OpenSpec change archive remediation

The system SHALL detect OpenSpec changes reported at the `complete` stage by
the common dashboard scan (`format == "openspec"`, `stage == "complete"` —
already the signal for "all tasks completed, code merged, delta reconciled
into `openspec/specs/`") across `--repos-root` and, for each, run
`openspec archive -y <change-id>` in a short-lived worktree, commit the
resulting archive move, and open a docs-only pull request carrying the
`go:risk-low` label.

The finder SHALL restrict matches to `format == "openspec"`. A devkit-format
spec reported at `stage == "complete"` carries a different meaning ("open PR
/ sync — verify merge state", not "ready to archive") and SHALL NOT be
selected by this remediation.

Before invoking `openspec archive` for a finding, the system SHALL parse the
change's `tasks.md` and refuse — raising, with no `openspec archive`,
commit, push, or pull-request attempted — if any task's status is not
completed. This check is independent of the dashboard scan's `complete`
stage determination: the `openspec` CLI itself only downgrades an
incomplete-tasks failure to a stdout warning and proceeds when `-y` is
passed, so the sweep SHALL NOT rely solely on upstream stage detection
before archiving.

After the unchecked-task check passes and still before invoking
`openspec archive`, the system SHALL run the delta pre-check specified by
`close-stale-archive-delta-precheck` (`close_stale_openspec._delta_precheck`)
against the sweep's worktree and change id, with archived-sibling drift never
allowed. When the pre-check reports an error — `openspec validate
<change-id> --strict` failing, a `MODIFIED`/`REMOVED`/`RENAMED FROM` target
absent from the canonical `openspec/specs/<capability>/spec.md`, or an
archived sibling having overtaken the change's delta — the sweep SHALL refuse
by raising an error that carries the pre-check's message, with no
`openspec archive`, commit, push, or pull-request attempted. The sweep SHALL
NOT offer a drift override.

#### Scenario: An OpenSpec change is at the complete stage
- **WHEN** the common dashboard scan reports an OpenSpec change as
  `stage == "complete"`
- **THEN** the sweep runs `openspec archive -y <change-id>` in a short-lived
  worktree off the repo's base branch, commits the archive move, pushes the
  branch, and opens a docs-only pull request labeled `go:risk-low`

#### Scenario: No complete OpenSpec changes found
- **WHEN** no repo under `--repos-root` currently reports an OpenSpec change
  at `stage == "complete"`
- **THEN** the sweep performs no archive operation and the summary's
  `resumed_openspec_archive` key is an empty list

#### Scenario: A devkit spec at the complete stage is not archived
- **WHEN** the common dashboard scan reports a devkit-format spec as
  `stage == "complete"`
- **THEN** the archive remediation's finder does not select that spec

#### Scenario: Already-open archive PR is not re-attempted
- **WHEN** a prior sweep already opened an archive pull request for a
  change's archive branch and it has not yet merged
- **THEN** the next sweep detects the existing open PR and returns it as-is
  rather than re-running `openspec archive`

#### Scenario: A finding's tasks.md still has an unchecked task despite complete-stage detection
- **WHEN** a finding selected for archive has a `tasks.md` in which at least
  one task's status is not completed, even though the dashboard scan
  reported the change as `stage == "complete"`
- **THEN** the sweep refuses and raises before invoking `openspec archive`,
  and no commit, push, or pull request is attempted for that finding

#### Scenario: openspec validate fails for a finding
- **WHEN** a finding's `tasks.md` is fully checked but
  `openspec validate <change-id> --strict` exits non-zero in the sweep's
  worktree
- **THEN** the sweep raises an error carrying the validate output before
  invoking `openspec archive`, and no commit, push, or pull request is
  attempted for that finding

#### Scenario: A finding's delta targets a requirement absent from the canonical spec
- **WHEN** a finding's delta declares a `MODIFIED` or `REMOVED` requirement,
  or a `RENAMED ... FROM:` name, that is not a `### Requirement:` heading in
  `openspec/specs/<capability>/spec.md`
- **THEN** the sweep raises an error naming the capability and requirement
  before invoking `openspec archive`, and no commit, push, or pull request is
  attempted for that finding

#### Scenario: An archived sibling overtook a finding's delta
- **WHEN** the delta drift check reports that an archived sibling postdates
  the finding's delta for a requirement it also touches
- **THEN** the sweep raises an error naming the requirement and the archived
  change id before invoking `openspec archive`, with no override available,
  and no commit, push, or pull request is attempted for that finding

#### Scenario: Pre-check passes
- **WHEN** a finding's `tasks.md` is fully checked, validate succeeds, every
  delta target exists canonically, and no drift is reported
- **THEN** the sweep proceeds to `openspec archive -y <change-id>`, commit,
  push, and pull request exactly as before

### Requirement: Stuck-remediation detection
The system SHALL persist, across nightly sweeps, a history of every
`REMEDIATION_TABLE` finding for which the row's action completed without
raising an exception, keyed by `(remediation_key, repo_name, spec_id)`. After
each sweep, the system SHALL compare this sweep's apparently-successful
findings against the persisted history and flag any identity that recurred
for at least `stuck_threshold` (default 3) consecutive sweeps despite each of
those sweeps' action reporting apparent success.

A finding whose action raised an exception on a given sweep SHALL NOT count
toward that identity's consecutive-success streak for that sweep — an
exception is already visible via the sweep's existing per-finding error log
line, so the detector's scope is limited to the case an operator cannot
already see: apparent success that never actually resolves the underlying
finding.

#### Scenario: Same finding recurs with apparent success across the threshold
- **WHEN** a `(remediation_key, repo_name, spec_id)` identity's finder
  returns that finding, and the row's action completes without raising, on
  `stuck_threshold` consecutive sweeps
- **THEN** the sweep flags that identity as a stuck remediation on the
  `stuck_threshold`-th sweep

#### Scenario: Finding clears before reaching the threshold
- **WHEN** a `(remediation_key, repo_name, spec_id)` identity's finder stops
  returning that finding after fewer than `stuck_threshold` consecutive
  apparently-successful sweeps
- **THEN** the identity is never flagged, and its recorded streak resets once
  the finder stops returning it

#### Scenario: Action failure does not count toward the streak
- **WHEN** a `(remediation_key, repo_name, spec_id)` identity's action raises
  an exception on one of the sweeps in an otherwise-consecutive run
- **THEN** that sweep does not extend the identity's consecutive-success
  streak, and the streak count used for `stuck_threshold` comparison resets
  to zero for that identity as of that sweep

#### Scenario: Detection applies uniformly to every table row
- **WHEN** any `REMEDIATION_TABLE` row's finder returns the same finding with
  an apparently-successful action for `stuck_threshold` consecutive sweeps
- **THEN** the identity is flagged regardless of which row's `key` it belongs
  to, with no per-row detection code required

### Requirement: Stuck-remediation history retention
The system SHALL bound the persisted stuck-remediation history so it does not
grow without limit across an unbounded number of nightly runs: history
records for an identity not observed within a fixed retention window SHALL
be pruned from the persisted file.

#### Scenario: Stale identity is pruned
- **WHEN** a `(remediation_key, repo_name, spec_id)` identity has not
  appeared in any sweep's findings for longer than the retention window
- **THEN** the next sweep that writes the history file removes that
  identity's records from the persisted state

### Requirement: Stuck-remediation CLI configuration
The system SHALL expose the consecutive-sweep threshold used for stuck
detection as a `worktrail-drain` CLI flag, defaulting to 3 consecutive
sweeps when not specified.

#### Scenario: Operator overrides the threshold
- **WHEN** `worktrail-drain` is invoked with an explicit stuck-detection
  threshold flag
- **THEN** the sweep uses that threshold instead of the default of 3 when
  deciding whether to flag a recurring identity

