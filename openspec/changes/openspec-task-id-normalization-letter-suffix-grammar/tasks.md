## 1. Canonical grammar and normalizer

- [ ] 1.1 In `src/worktrail/taskformats/openspec/schema.py`, extend the OpenSpec task model:
      define one local group-component fragment (`\d+[A-Za-z]?`) and use it in both `GROUP_RE`
      (heading `## <group>. <title>`) and `TASK_RE`'s id group (`<group>.<digits>`), so
      `## 3A.` and `3A.1` are trackable and `3A.10` is not truncated. Keep the minor component
      numeric (`3.1A` stays untrackable) and leave continuation-line termination,
      `files:`/`review:`/`depends:` parsing, and `set_task_checked` untouched — they inherit the
      grammar.
      (Requirement: Untrackable top-level checkboxes are detected structurally)
      In `tests/taskformats/openspec/test_openspec_source.py`, add: a letter-suffixed group and
      tasks parse with group `3A`, ids `3A.1`/`3A.2`, and no untrackable entries; numeric and
      letter groups coexist in one file; `3A.10` keeps its full id; `3.1A` is recorded as
      untrackable; an indented `files:` continuation still attaches to a `3A.1` task;
      `OpenSpecTaskSource.load()` chains `3A.2` on `3A.1` while group `3` stays independent; and
      `mark_status("3A.1", "completed")` ticks exactly that line.
      files: src/worktrail/taskformats/openspec/schema.py tests/taskformats/openspec/test_openspec_source.py

- [ ] 1.2 In `src/worktrail/taskformats/openspec/normalize.py`, make the highest-suffix scan
      split each matching id at its dot and compare the major component to the enclosing group,
      replacing the prefix-slice check, so `3A.1` advances group `3A` and does not advance group
      `3`. Assigned ids must preserve the heading's exact group text (`3A.3` under `## 3A.`)
      and numeric-only behavior must be unchanged.
      (Requirement: Normalization assigns N.M ids under the enclosing group)
      In `tests/taskformats/openspec/test_openspec_normalize.py`, add: a letter-suffixed group
      with no existing ids starts at `3A.1`; one with existing ids gets the next `3A.N` without
      renumbering; a fully letter-suffixed file normalizes to itself; groups `1` and `1A` keep
      separate suffix sequences and `1A.1` does not advance group `1`; the existing numeric and
      idempotence tests remain green.
      files: src/worktrail/taskformats/openspec/normalize.py tests/taskformats/openspec/test_openspec_normalize.py

- [ ] 1.3 In `src/worktrail/taskformats/openspec/normalize.py`, add `AmbiguousTaskIdError` and an
      id-like check (`^\d+[A-Za-z]?\.\d+`) for top-level grouped checkboxes the normalizer would
      otherwise rewrite; raise before producing any output. In `main()`, catch it, print a
      line-numbered error to stderr, and return 2 without calling `_atomic_write`, in both
      default and `--check` modes. Do not change the existing ungrouped-unnormalizable behavior.
      (Requirements: Ambiguous id-like task text is refused, not rewritten; A CLI applies and
      checks normalization)
      In `tests/taskformats/openspec/test_openspec_normalize.py`, add: `3.1A` and `3.1.2`
      each refuse with exit 2 and a byte-identical file; a fixable id-less sibling is not
      written when an ambiguous line is present; `3A.1` does not trigger refusal; and an
      ungrouped id-like checkbox keeps the existing report-and-still-write-fixable behavior.
      files: src/worktrail/taskformats/openspec/normalize.py tests/taskformats/openspec/test_openspec_normalize.py

## 2. Detection path (dashboard and backlog seeder)

- [ ] 2.1 Pin the shared detection grammar with regression tests. In `tests/router/test_dashboard.py`,
      assert `_safe_detect_openspec` reports `untrackable_task_checkboxes == 0` and keeps its
      normal stage for a letter-suffixed change with pending tasks. In
      `tests/workqueue/test_seed_backlog.py`, assert `find_needs_tasks_specs` classifies the same
      change as `kind: needs-tasks` with `seed_key <repo>:spec:<id>` (never `normalize-tasks`)
      and that `seed_backlog` emits no normalize brief. No production code change is expected;
      if either test fails, fix the detection in the module that owns it rather than duplicating
      the grammar.
      (Requirement: Changes with untrackable ids are not reported ready or complete)
      files: tests/router/test_dashboard.py tests/workqueue/test_seed_backlog.py

## 3. Documentation

- [ ] 3.1 Update the grammar claims the change invalidates: `.claude/skills/worktrail/skill.md`
      (the "no `N.M` id" untrackable rule, the "highest existing `N.M`" normalizer rule, and the
      `## N.` group wording) and `.claude/skills/workqueue/skill.md` (the normalize-tasks
      classification) to state the optional single letter suffix on the group component and the
      ambiguity refusal. Touch only those claims.
      files: .claude/skills/worktrail/skill.md .claude/skills/workqueue/skill.md

## 4. Verification

- [ ] 4.1 [e2e] Run `PYTHONPATH=src python3.14 -m pytest -q
      tests/taskformats/openspec/test_openspec_source.py
      tests/taskformats/openspec/test_openspec_normalize.py tests/router/test_dashboard.py
      tests/workqueue/test_seed_backlog.py`, then `PYTHONPATH=src python3.14 -m pytest -q` and
      `PYTHONPATH=src python3.14 -m worktrail.orchestrator.orchestrate check`, then
      `python3.14 scripts/ci/ruff_pinned.py check .`, `python3.14 scripts/ci/ruff_pinned.py
      format --check .`, and `python3.14 scripts/ci/check_shebang_exec_bits.py`. In a scratch
      directory, reproduce the original shape (`## 3.` with `3.1`/`3.2`, `## 3A.` with
      `3A.1`/`3A.2`) and confirm the parser reports no untrackable entries, the normalizer is a
      byte-for-byte no-op, and the dashboard reports zero untrackable checkboxes; then confirm a
      `- [ ] 3.1A gamma` file makes the CLI exit non-zero without writing. Run `openspec
      validate openspec-task-id-normalization-letter-suffix-grammar --strict` and
      `worktrail-compile openspec/changes/openspec-task-id-normalization-letter-suffix-grammar`.
      depends: 1.1, 1.2, 1.3, 2.1, 3.1
