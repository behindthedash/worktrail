## Why

OpenSpec authors write letter-suffixed task groups such as `## 3A. Follow-up` with tasks
`3A.1`, `3A.2`, but the parser's grammar only accepts numeric groups
(`src/worktrail/taskformats/openspec/schema.py:38-40`: `GROUP_RE = ^##\s+(\d+)\.`, `TASK_RE` id
`\d+\.\d+`). Those ids are therefore reported as untrackable, and the normalizer rewrites their
text — violating the shipped
[`openspec-task-id-normalization`](../../specs/openspec-task-id-normalization/spec.md)
contract that existing ids SHALL NOT be rewritten and task text SHALL be preserved.

Reproduced on 2026-12-02 on main @ `7b4ae300` with `PYTHONPATH=src python3.14`:

- Input: `## 3. Implementation` with `- [ ] 3.1 alpha`, `- [ ] 3.2 beta`, then
  `## 3A. Follow-up` with `- [ ] 3A.1 gamma`, `- [ ] 3A.2 delta`.
- `parse_tasks_md` parses only `3.1`/`3.2` and records both `3A.*` lines as `untrackable`.
- `normalize_untrackable_task_ids` rewrites the file to `- [ ] 3.3 3A.1 gamma` and
  `- [ ] 3.4 3A.2 delta` — a new id prepended under the *preceding numeric* group, with the
  authored id left stranded in the task text.
- `dashboard._safe_detect_openspec` consequently reports `stage: needs-tasks`,
  `untrackable_task_checkboxes: 1`, `next_action: normalize task ids`; and
  `seed_backlog.find_needs_tasks_specs` returns a `normalize-tasks` finding with
  `seed_key: repo-a:normalize:letter-suffix`.

The seeder therefore keeps minting normalize briefs for files that need no normalization, and
following the brief's instruction against the current normalizer corrupts the task list.

## What Changes

- **Grammar.** Extend `GROUP_RE` and `TASK_RE` to accept an optional single letter suffix on the
  group/major component: group `## 3A.` and task id `3A.1` become first-class trackable ids.
  The minor component stays numeric (`3A.1`), matching the observed convention; a letter on the
  minor (`3.1A`) remains outside the grammar and is handled by the refusal below.
- **Normalizer scoping.** `normalize_untrackable_task_ids` must count an existing `3A.1` under
  group `3A` (and must not count it under numeric group `3`), so ids assigned under a
  letter-suffixed group are `3A.N`. A file whose checkboxes already carry letter-suffixed ids
  normalizes to itself.
- **Defensive refusal.** When a top-level checkbox under a group would otherwise be rewritten
  but its remaining text already begins with a task-id-like token (`\d+[A-Za-z]?\.\d+`, e.g.
  `3.1A` or `3.1.2`), the normalizer SHALL refuse the whole file: non-zero exit, no write, and a
  line-numbered error, rather than prepending another id.
- **Detection follows the shared grammar.** The dashboard and `seed_backlog` already derive
  `untrackable_task_checkboxes` from `parse_tasks_md`; regression coverage pins that a
  letter-suffixed tasks.md reports zero untrackable checkboxes and is never seeded as a
  `normalize-tasks` brief. Numeric-only inputs keep their existing behavior and normalization
  stays idempotent.
- **Docs.** Update the skill notes that state the exact `N.M` / `## N.` grammar to mention the
  optional letter suffix and the refusal.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `openspec-task-id-normalization`: the trackable-id grammar accepts an optional letter suffix
  on the group/major component; normalization assigns ids under letter-suffixed groups without
  touching existing letter-suffixed ids; a new requirement makes ambiguous id-like task text a
  refusal (non-zero exit, no write); the CLI and dashboard requirements are restated against the
  extended grammar.

## Impact

- **Code**: `src/worktrail/taskformats/openspec/schema.py` (`GROUP_RE`, `TASK_RE`);
  `src/worktrail/taskformats/openspec/normalize.py` (group-scoping scan, ambiguity refusal,
  CLI error path). No change is expected in `src/worktrail/workqueue/seed_backlog.py`: its
  finding already keys off the dashboard row computed by the shared parser.
- **Tests**: `tests/taskformats/openspec/test_openspec_source.py` (letter-suffixed parse,
  mixed numeric/letter, continuation attachment),
  `tests/taskformats/openspec/test_openspec_normalize.py` (no-op on letter ids, group scoping,
  refusal without a write, idempotence), `tests/router/test_dashboard.py` (zero untrackable for
  letter ids), `tests/workqueue/test_seed_backlog.py` (no `normalize-tasks` brief).
- **Docs**: `.claude/skills/worktrail/skill.md`, `.claude/skills/workqueue/skill.md` — grammar
  wording only.
- **Non-goals**: changing OpenSpec's own template or requiring authors to renumber; accepting a
  letter on the minor component or multiple letters; `router/overlap_check.py`'s separate
  `_TASK_LINE_RE` (same limitation, but a different capability — collision extraction — and not
  the normalization defect); rewriting or migrating any existing `tasks.md`.
