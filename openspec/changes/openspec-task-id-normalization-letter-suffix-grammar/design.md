## Context

See `proposal.md` for the defect and its live reproduction. The constraints this design works
within, verified in this checkout:

- `GROUP_RE` and `TASK_RE` (`src/worktrail/taskformats/openspec/schema.py:38-40`) are the single
  canonical grammar. `parse_tasks_md` uses them for grouping, task matching, and
  continuation-line termination; `normalize.py` imports both; `conductor/ac_targets.py:84` uses
  both to end a task's prose block. A grammar change reaches all of them.
- `normalize_untrackable_task_ids` (`normalize.py:18-60`) does two passes: it scans
  `highest[group]` from lines matching `TASK_RE` whose id starts with `<group>.`, then rewrites
  each non-task top-level checkbox under the current group with `<group>.<next>`. Its
  `int(task.group(3)[len(scan_group) + 1 :])` is only safe because the current grammar
  guarantees a numeric minor component.
- `dashboard._safe_detect_openspec` (`router/dashboard.py:1483-1566`) computes
  `untrackable_task_checkboxes` from `parse_tasks_md(...).untrackable` and forces
  `stage: needs-tasks` when it is non-zero.
  `seed_backlog.find_needs_tasks_specs` (`workqueue/seed_backlog.py:126-146`) turns that count
  into a `normalize-tasks` finding and `seed_key <repo>:normalize:<spec>`. Neither has a second
  checkbox grammar.
- `router/overlap_check.py:268` has a separate `_TASK_LINE_RE` for per-task collision extraction.
  It is not part of the normalization/dashboard path and is not changed here.

## Goals / Non-Goals

**Goals:**

- Make `## 3A.` and `3A.1` first-class for every consumer of the canonical OpenSpec grammar.
- Keep numeric-only files byte-identical under normalization and keep normalization idempotent.
- Guarantee the normalizer can never prepend an id to text that already starts with an id-like
  token it does not accept.

**Non-Goals:**

- Changing OpenSpec's authored template, renumbering any existing id, or migrating files.
- Accepting a letter on the minor component (`3.1A`) or multiple letters (`3AB.1`).
- Aligning `router/overlap_check.py`'s separate grammar; that is collision extraction, a
  different capability.
- Deduplicating or expiring normalize briefs already seeded from the false positive; executing
  one against the fixed normalizer is a no-op and exits 0.

## Decisions

- **Extend the canonical regexes in place.** `GROUP_RE` becomes
  `^##\s+(\d+[A-Za-z]?)\.\s*(.*?)\s*$` and `TASK_RE`'s id group becomes
  `(\d+[A-Za-z]?\.\d+)`. A separate letter-suffix grammar was rejected: it would need its own
  parser call sites and would drift from the grammar OpenSpec's template uses. Renumbering
  `3A.1` to `3.1` was rejected outright — it rewrites authored ids, which the canonical spec
  forbids and which is the bug being fixed.

- **The letter suffix is accepted only on the group/major component.** The observed convention
  is phase-level (`## 3A.` + `3A.1`); there is no evidence for `3.1A`. Accepting it would invent
  grammar beyond the requirement. `3.1A` stays untrackable and is covered by the refusal below.

- **The normalizer's group scan needs no structural change, only the wider grammar.** The
  existing `startswith(f"{scan_group}.")` already separates group `3` from `3A`: `3A.1` does not
  start with `3.`, and `3A.1` does start with `3A.`. The numeric slice remains safe because the
  minor component is always `\d+`. Tests pin both directions: `3A.1` advances group `3A` and
  does not advance group `3`.

- **Refusal is raised by the pure function, surfaced by the CLI.** Add
  `AmbiguousTaskIdError(line_number, text)` and raise it in `normalize_untrackable_task_ids`
  before assembling output when a top-level grouped checkbox (one that would otherwise be
  rewritten) has remaining text matching `^\d+[A-Za-z]?\.\d+`. The CLI catches it, prints a
  line-numbered message to stderr, and returns 2 without calling `_atomic_write`. A CLI-only
  pre-scan was rejected because it leaves programmatic callers unprotected; returning unchanged
  text with an out-of-band status was rejected because it changes the function contract and
  invites silent partial normalization. Exit 2 matches the existing operational-failure code;
  `--check`'s "normalization needed" code remains 1.

- **Refusal is scoped to checkboxes the normalizer would rewrite.** An ungrouped id-like
  checkbox is already left unchanged and already makes the command exit non-zero under the
  "unnormalizable" rule; refusing the whole file for it would regress the shipped behavior that
  default mode still writes the ids it can assign.

- **Detection needs no code change in `seed_backlog`.** Its count is the dashboard row's count,
  which is the parser's `untrackable` list. Fixing the parser fixes the dashboard and the
  seeder; tests in both modules pin that a letter-suffixed change reports 0 and is never seeded
  as `normalize-tasks`. Duplicating the grammar in the seeder was rejected as a second source of
  truth.

- **Refusal regex is intentionally broad.** A task text beginning `3.5 million users` also
  refuses. That is a false positive in prose but a safe one: the error names the line and tells
  the author to fix it manually, whereas the alternative is silent text alteration.

## Risks / Trade-offs

- **A file containing `3.1A`-style ids now refuses instead of being "repaired".** → Intended:
  the old "repair" corrupted text. The line-numbered error is actionable, and the grammar can
  be widened later if a real convention appears.
- **Case is part of the group identity (`3a` ≠ `3A`).** → Headings are the source of truth; no
  case-folding is introduced, matching the existing exact-string group behavior.
- **Previously seeded `normalize-tasks` briefs for letter-suffixed files remain in the queue.**
  → Executing one runs the fixed normalizer, which no-ops and exits 0; the brief closes without
  touching the file. No queue surgery is needed.
- **`router/overlap_check.py` still misses letter-suffixed tasks in collision extraction.** →
  A pre-existing under-detection, not a regression from this change; explicitly out of scope.

## Migration Plan

No data migration. The grammar is additive: numeric-only files normalize exactly as before.
Rollback is a plain revert — no persisted state or file rewrite depends on the new grammar.
