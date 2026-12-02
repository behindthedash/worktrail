---
name: worktrail
description: Task orchestration internals — RunPlan safety, AddOn hand-off, task-source abstraction, and frontier scheduling for src/worktrail
triggers:
  files:
    - src/worktrail/conductor/**
    - src/worktrail/orchestrator/**
    - src/worktrail/taskformats/**
    - src/worktrail/addons/**
    - src/worktrail/workqueue/**
    - src/worktrail/router/**
  keywords:
    - RunPlan
    - runnable_frontier
    - TaskSource
    - add_ons
    - AddOn
    - worktree
    - spec_ref
    - merge_method_by_base
    - auto_merge
    - _pipeline_scheduler
    - _slot_refilling_fanout
    - _resolve_max_workers
    - max_parallel_workers
    - FIRST_COMPLETED
    - QUARANTINED
    - _salvage_uncommitted
    - pre_commit_cmd
    - missing_context
    - SKIPPED-SMALL-DIFF
    - build_worker_prompt
    - _unrelated_test_failure
    - _rerun_failed_checks
    - rerun_attempted
    - worktree_guard_hook
    - worker_guard_settings_json
    - PreToolUse
    - dependency_start_ref
    - _branch_content_in_base
    - merge-tree
    - SESSION_LIMIT_REPROBE_MAX_S
    - SESSION_LIMIT_TOTAL_WAIT_MAX_S
    - session limit
    - import_dep_edges
    - spec_from_file_location
    - import_module
    - env_profiles
    - auth.profile
    - build_child_env
    - _apply_env_profile
    - _PROVIDER_REDIRECT_VARS
    - explicit_cell_override
    - untrackable
    - UntrackableCheckbox
    - normalize_untrackable_task_ids
    - untrackable_task_checkboxes
---

You are working on **worktrail's task-orchestration core**: compiling specs/changes into a
schedulable plan, fanning work out across git worktrees, and handing finished work off to a PR.

## Business rules / invariants

- **RunPlan edge-dropping invariant** (`conductor/runplan.py` `apply_to_tasks`): a dependency
  edge may only be dropped if BOTH endpoints carry a non-empty `files` scope. This falls
  directly out of `runnable_frontier` (`orchestrator/coordinator.py`), which treats an empty
  file set as "collides with nothing" — decoupling a scope-less task from its predecessor would
  let it race with unbounded blast radius. Never relax this to "drop if either side has scope."
- **File collision detection normalizes paths** (`coordinator._norm_files`) via
  `os.path.normpath` — `./src/a.ts` and `src/a.ts` must compare equal or two tasks that declare
  the same file run in parallel and collide at integration.
- **Python import inference follows dynamic `importlib` loads, conservatively**
  (`conductor/import_deps.py` `_dynamic_imported_paths`): beyond `ast`-visible `import`/`from`
  statements, a task's inferred dependency edges also pick up
  `importlib.util.spec_from_file_location(name, path)` — where `path` is a repo-relative string
  literal, an inline `Path(__file__)<.resolve()><.parent>* / "file.py"` expression, or a `Name`
  bound to that same expression shape by an earlier assignment — and
  `importlib.import_module("dotted.name")`. Any other path expression (a function call, a
  runtime-computed string) is left unresolved rather than guessed at, consistent with the
  module's "inference is additive and never fails a compile" contract: an edge only gets added
  when the source can be resolved with certainty, never inferred speculatively.
- **Task status vocab is not symmetric**: `"done"` = worker completed in the *current* run
  (branch exists, deliverable); `"completed"` = already integrated in a *prior* run (never
  re-merge). Conflating them re-merges dead branches.
- **`TAIL_KINDS = {"e2e", "cleanup"}`** are always held out of the parallel fan-out and run
  serialized last — a RunPlan can add fields but can never "un-hold-out" a tail task (`kind` is
  sticky in the safe direction).
- **Both fan-outs refill a freed slot immediately, never per tick**, through the one shared
  helper `live._slot_refilling_fanout` (called by `live_run_real` and `_pipeline_scheduler`):
  tasks run in one long-lived `ThreadPoolExecutor(max_workers)`
  and the loop `wait(..., return_when=FIRST_COMPLETED)`s, re-running `runnable_frontier` after
  every completion. The old loop blocked on the whole tick's futures, so a fast task's slot
  idled behind the slowest task's review/fix strikes (2 of 3 slots idle 35+ min with 4 ready
  tasks, run orchestrator-throughput, 2026-09-02). Re-running the frontier while tasks are in
  flight is only safe because a dispatched task is flipped `pending -> "claimed"` under
  `state_lock` *before* the next frontier pass — `coordinator.IN_FLIGHT` includes `claimed`, so
  the frontier neither re-dispatches it nor hands out its files. Never submit a task to the
  pool without that transition, and never compute the frontier outside the lock. Do not
  reintroduce a private fan-out loop in either engine; extend the helper instead.
- **Journal-replayed mid-flight tasks resume inside the pool, concurrently** — passed to the
  helper as `initial_in_flight` and submitted before the first frontier pass, alongside
  newly-runnable pending tasks. They used to be driven one at a time before fan-out began.
- **A run-budget break does not abandon mid-flight tasks**: the budget check is the helper's
  `should_stop(tick)` callback (`_budget_stop` in each engine) — True only stops *new* dispatch;
  the fan-out pool is shut down with
  `wait=True` in a `finally`, so running tasks reach a terminal state (journaled as they go)
  before `_dispatch_terminal_groups()` runs a final time and integrate/verify proceeds.
  `tests/orchestrator/test_slot_refill_scheduler.py` pins both the refill and the
  `max_workers` cap / dependency ordering, plus the concurrent in-flight resume and the
  legacy-engine refill.
- **Fan-out width is resolved in code, not fixed at 3** (`live._resolve_max_workers`, applied in
  `_pipeline_scheduler` right after `apply_run_plan`): an explicit `--max-workers` wins; else the
  repo policy's `max_workers`; else the plan's own width (`conductor.parallelism.profile`) capped
  by policy `max_parallel_workers` (default 6). `--max-workers` therefore defaults to `None` and
  `full_real`/`_full_real_inner`/`_pipeline_scheduler` accept `int | None`. The fixed default of
  3 silently ran a width-7 plan as three serial ticks (2026-09-02); the effective value is printed
  next to the plan so the cap is visible.
- **A retained dependency branch whose content is already in base is never a stacking point**
  (`live._branch_content_in_base`, used by `dependency_start_ref`): a squash-merged dependency
  is not an ancestor of base, so `_is_ancestor` alone reports it unmerged. The check falls back
  to `git merge-tree --write-tree base branch`: a clean merge yielding exactly base's tree means
  "in base", and a CONFLICTED merge-tree (exit 1) ALSO means "in base" — when a group PR
  squash-merges with review fixups layered on a task's commits, the retained branch's verbatim
  diff never lands and the three-way merge conflicts on exactly those hunks (seen on every
  retained shared-pr-landing-pipeline branch 2.1/5.1/14.1/17.1, 2026-09-05). Stacking on such a
  branch always fails the base carry with `WorktreeMissingDependencyFileError`, so the dependent
  forks from base instead and `dependency_start_ref` prints a `!! ... Safe to prune: git branch
  -D <branch>` line per stale branch. Only a merge-tree that FAILED to run (exit >1, e.g. an
  unresolvable ref) stays "not in base" (fail-open to ancestry stacking). Do not narrow the
  exit-1 case back to "not in base".
  `tests/orchestrator/test_stacked_worktree_squash_merged_dependency_branch.py` pins both the
  clean-squash and reviewed-squash-conflict shapes.
- **`live._require_spec_at_fanout_refs` stays silent for an OpenSpec change spec.** Its
  `<remote>/<base>` warning exists because a spec committed locally but not yet pushed is
  legitimate and common, and it names the consequence (a task whose dependency branches are all
  already in base forks from `<remote>/<base>` itself and would start without its task file) —
  but that is wrong for `--spec openspec/changes/<id>` (the Route F/G modify pipeline): the
  change's commit deliberately lives on its own `chg/<change-id>` branch and must NOT be on
  `<remote>/<base>` before the orchestrator runs, so "push the spec commit to `<remote>/<base>`"
  is the one action a reader must not take. The warning fired on every such run (brief
  20261003-221246, run go-20261003-211918) about a worktree that was in fact based on that change
  commit and carried the change directory. `_require_task_file` still catches a task worktree that
  really does start without its task file at dispatch time, so skipping the warning loses no
  guard. The `HEAD` half of the check is unchanged and still fatal — an OpenSpec change must be
  present at the `--repo` checkout's tip, only the base-ref warning is exempt.
- **A group entering QUARANTINED prints `!! QUARANTINED [<name>] <reason>` the moment it
  happens** (`_pipeline_scheduler`'s group-state recorder). Three groups sat quarantined for over
  an hour while the log showed only ticks and CI polls (2026-09-02); do not rely on the journal
  alone to surface it.
- **`precheck` treats "every listed file already exists" as INFO, not WARN, for OpenSpec tasks**
  (task `path` ends in `tasks.md`): an OpenSpec `files:` line is a shared-checklist scope with no
  per-task create/modify split, so all files existing is the normal state of a task editing
  existing modules. Devkit `TASK-NNN.md` tasks keep the "possibly already implemented" WARN. The
  WARN false-fired (exit 1) on every unattended launch touching existing files on 2026-09-02.
- **Untrackable OpenSpec checkboxes are recorded, never just warned about**
  (`taskformats/openspec/schema.py` `parse_tasks_md`): a task id is `<group>.<digits>`, where
  the group component is digits with an optional single trailing letter (`3A.1`, `3A.10`) and
  the minor component stays numeric (`3.1A` is not trackable). A **top-level** `- [ ]`/`- [x]`
  line with no such id is appended to `ParsedTasks.untrackable` as
  `UntrackableCheckbox(line_number, text)` (1-based line number) and still produces the existing
  "not trackable" warning. Indented checkboxes are tolerated sub-items — not tasks, not
  warnings, not untrackable. OpenSpec's own tracker silently drops id-less lines, so this list
  is how the dashboard and backlog seeder see work that would otherwise never run.
- **A change with any untrackable top-level checkbox is `needs-tasks`, even when every trackable
  task is complete** (`router/dashboard.py` `_safe_detect_openspec`): the untrackable check runs
  before the empty/pending/complete branch, so the row reports `stage: "needs-tasks"`,
  `next_action: "normalize task ids (N untrackable checkbox(es))"`, and the count in
  `untrackable_task_checkboxes`. A clean change keeps its existing stage and reports `0`.
- **`worktrail-normalize-openspec-task-ids` assigns group-scoped ids without renumbering**
  (`taskformats/openspec/normalize.py` `normalize_untrackable_task_ids`): each unmatched
  top-level checkbox whose text does not begin with an id-like shape takes the next suffix
  above the highest existing `<group>.<digits>` id in its enclosing `## <group>.` group — the
  group is the exact id before the heading's dot, digits with an optional single trailing
  letter — so `1.4` stays `1.4`, a missing id becomes `1.5`, and `3A.1` advances group `3A`
  only, never numeric group `3`; checkbox state (`[ ]`/`[x]`), indented `files:`/`depends:`
  continuation lines, and CRLF endings are preserved. An unmatched grouped top-level checkbox
  whose text starts with an id-like shape (`^\d+[A-Za-z]?\.\d+`, e.g. `3.1A` or `3.1.2`) is
  refused, not rewritten: `normalize_untrackable_task_ids` raises `AmbiguousTaskIdError` before
  producing output, and the CLI prints a line-numbered error to stderr and exits 2 without
  writing, in both default and `--check` modes. Checkboxes that appear before any group heading
  are left untouched (there is no group to scope an id to) and a second run is a no-op. The CLI
  accepts a change directory or `tasks.md`, rewrites atomically (temp file + `os.replace`,
  original mode preserved, fsync), `--check` is read-only and exits 1 when normalization is
  needed, and read/write failures exit 2.
- **A timed-out review/ci-fix worker's uncommitted work is salvaged, not discarded**
  (`verify.Verifier._salvage_uncommitted`): tracked modifications only (`git add -u`), committed
  and pushed to the group branch before the strike is counted; a salvage failure never masks the
  strike. And in `wait_and_fix_ci`, a failed or timed-out ci-fix attempt is *one strike*, not the
  end of the loop — it re-polls CI (a salvaged commit may already be green) and spends the
  remaining strikes before returning "CI fix loop exhausted".
- **A red check tries one free `gh run rerun --failed` before any ci-fix worker spawns**
  (`verify.Verifier._unrelated_test_failure` / `_rerun_failed_checks`, gated by a per-call
  `rerun_attempted` flag in `wait_and_fix_ci`): a failing test whose path never appears in
  `gh pr diff --name-only` cannot be fixed by a ci-fix worker editing this PR's own diff no
  matter how many strikes are spent on it. `_unrelated_test_failure` regex-matches `tests/...py`
  paths out of the failed run's log and checks them against the diff's changed files
  (disjoint-and-nonempty → True); a positive match issues `gh run rerun --failed` for every
  failed workflow run at the branch's current head SHA (`_rerun_failed_checks`) and
  `wait_and_fix_ci` re-polls once. The probe fires before the strike loop's first spawn and
  costs it nothing — `rerun_attempted` ensures it tries at most once per `wait_and_fix_ci` call,
  so a still-red rerun falls through to the unchanged spawn-and-strike path with the full
  strike budget intact. Conservative by construction: no recognizable test path in the log, no
  diff to compare, or any overlap between failing paths and changed files → False, leaving the
  existing loop as the only path for a failure this heuristic cannot confidently classify.
- **`review_status: SKIPPED-SMALL-DIFF` is a passed review** (`dispatch.transition`): it routes
  to `cleaning` like `PASSED` but leaves `retry_count` untouched. Any other value outside
  `PASSED|FAILED|SKIPPED-SMALL-DIFF` on a successful review report still raises `ValueError`
  (malformed, re-dispatch review). This is the report shape `live.drive()` synthesizes when
  policy `review_skip_max_diff_lines` > 0 skips a small verified implement diff's first review.
- **Out-of-scope review findings travel in `missing_context`, never only in `notes`**
  (`dispatch._ROLE_ACTION` review and fix text): a reviewer lists untouchable files as
  repo-relative paths in the report-back's `missing_context` field; a fix worker declines such a
  finding with `status: failed` plus the paths. Keep both action strings in sync — the
  `_UNCHANGED_ROLE_FIX` pin in `tests/orchestrator/test_dispatch.py` fails on drift.
- **`pre_commit_cmd` reaches workers as a hard rule, gated by role** (`WorkerPromptCtx.pre_commit_cmd`,
  `build_worker_prompt`): only implement and fix prompts (and `build_group_prompt`'s ci-fix
  prompt, via `ctx["pre_commit_cmd"]`) get `Run \`<cmd>\` before every commit.`; review and
  cleanup prompts never carry it, and an unset/`None` command emits no line at all.
- **`LiveSpawn.pre_commit_cmd` is a lazy property, not resolved in `__init__`**: the policy
  file is read via `router/policy.load_policy(self.repo)` only on first access (first spawn),
  and the setter marks it loaded so tests can inject a value without touching a policy file. A
  fan-out that never spawns, or a test driving `live_run_real` with a stub repo, must never read
  the policy — do not move the load back into the constructor.
- **Every `claude` worker carries a PreToolUse worktree guard, injected via `--settings`**
  (`spawnlib._with_default_setting_sources` → `worker_guard_settings_json`, hook module
  `orchestrator/worktree_guard_hook.py`). The brief's `Worktree (operate ONLY here)` line is
  advisory: on 2026-09-05 (run full-1788634519, task 2.1) an implement worker wrote into the
  canonical `~/projects/worktrail` checkout, and the operator's own user-level guard hook never
  fired because workers run with `--setting-sources project,local` (which drops user settings).
  `--settings` is an additional source that survives that flag, so the guard travels with the
  package. Rules: `Write`/`Edit`/`NotebookEdit` targets must resolve inside the worker's `cwd`
  (sibling-prefix paths like `<wt>-other/` are outside); `Bash` is denied only when the command
  spells out the canonical checkout path (`git rev-parse --git-common-dir` parent) and that
  differs from `cwd`. The hook runs as `sys.executable -m worktrail.orchestrator.worktree_guard_hook`
  (no PATH dependency), fails open on any exception (a broken guard must never stall a run), and
  its `deny` is honored under `--permission-mode bypassPermissions` (live-verified 2026-09-05).
  An explicit `--settings` in `extra_args` is respected and not overridden; non-`claude` agents
  get no guard. `tests/orchestrator/test_worktree_guard_hook.py` pins the decisions and the
  injection. `--bare` skips every settings-injected hook, so a claude `api` cell without a
  profile — which still takes `--bare` — has never carried this guard; a profile-backed `api`
  cell now omits `--bare` (see below) and keeps it.
- **A target's `auth.profile` is merged into the child env *before* the harness/pool branch**
  (`spawnlib._apply_env_profile`, the first statement of `build_child_env`): the profile table is
  threaded in as the `env_profiles=` keyword from `_prepare_child_env`, out of the *same*
  resolved routing dict `select_cell` served from — never re-loaded, because a second read could
  diverge from the table that chose the cell and would repeat the I/O on every
  session-limit/infra hop. The ordering is load-bearing: applying *after* the branch would let a
  profile re-add `ANTHROPIC_API_KEY` on a `subscription` cell after that lane pops it, silently
  defeating the guarantee below. A target declaring both `auth.env` and `auth.profile` raises
  `OperatorConfigError` (two sources for one auth lane), and a profile on a non-claude harness
  still applies. The *table* is threaded, but the profile file itself is re-read on each spawn —
  a profile file broken mid-run raises rather than hopping.
- **The claude `subscription` lane strips every provider-redirect variable, not just
  `ANTHROPIC_API_KEY`** (`_PROVIDER_REDIRECT_VARS`: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`,
  `ANTHROPIC_MODEL`, the `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL` aliases, and
  `CLAUDE_CODE_SUBAGENT_MODEL`). `spawn_agent` builds every child env from `{**os.environ, ...}`
  and an interactive session carries the operator's whole provider redirect, so removing only the
  key left a subscription worker — selected *because* the tier wanted Anthropic — pointed at
  whatever endpoint happened to be ambient.
- **A profile-backed claude `api` cell omits `--bare`** (`build_cmd`): `--bare` is what forces
  that lane off an ambient subscription login, but it also skips every settings-injected hook,
  including the `--settings` worktree guard. Injected credentials already pin the endpoint and
  auth — all `--bare` was doing for that lane — so omitting it costs nothing and restores the
  guard; an `api` cell *without* a profile still gets `--bare`. (`--bare` does not disable
  project `AGENTS.md`/`AGENTS.md`; it trims plugin/skill context only.)
- **`explicit_cell_override`'s throwaway routing file reproduces the target's whole definition** —
  harness, pool, `api_opt_in`, the full `auth` mapping, and the one `env_profiles` entry
  `auth.profile` names — written with `yaml.safe_dump`. That file *replaces* the operator's
  routing file for the override's duration rather than layering over it, so anything it omits is
  genuinely absent downstream: carrying only harness/pool made an api target unreachable
  (`select_cell` skipped it for missing `api_opt_in`, and an api cell raised for a missing
  `auth.env`). `safe_dump`, not string interpolation, because a model id like
  `deepseek-flash[1m]` is not safe as a plain scalar (`[` opens a flow sequence). Only paths and
  key names are written — never a value, so the 0600 mkstemp file stays secret-free.
- **A caller that names a harness + model pins them through `explicit_cell_override` +
  `tier="explicit"`, never through `spawn_agent` kwargs.** `spawn_agent` takes no
  `agent=`/`model=`/`effort=` — a spawn resolves its cell from routing via `tier` plus an
  optional `prefer` naming a *target*, so a harness name has to be translated first.
  `live._target_for_harness(routing, harness)` returns the first `routing.targets` entry whose
  `harness` matches, or `None` (the same lookup `LiveSpawn.__call__` uses for its role/agent
  `prefer` fallback, where `None` preserves the pre-spec "every role defaults to the run agent"
  parity); `live._machine_wide_target_for_harness(harness)` resolves it against the operator's
  machine-wide routing file — deliberately the file `spawnlib.explicit_cell_override()` reads,
  so the target it returns is always one the override can pin — and raises `OperatorConfigError`
  for an undeclared harness rather than falling through to whatever a tier row would otherwise
  serve. `run_research_session` (the `--fork-research` pre-load, which must run on the harness
  its workers will fork from) and `smoke()` (a probe that would otherwise report OK for a
  combination the operator never asked about) both use the pinned form; their old kwarg form
  raised `TypeError` on every real invocation (handoff 20261001-190740).
- **A "session limit" park is bounded by a re-probe cadence and a total budget, never by the
  notice's stated reset alone** (`spawnlib.spawn_agent`): each park is
  `min(until_reset + 5s, SESSION_LIMIT_REPROBE_MAX_S, budget_left)` where the cadence defaults to
  900s (`ORCH_SESSION_LIMIT_REPROBE_MAX_S`) and the total wall-clock across every park is capped at
  `SESSION_LIMIT_TOTAL_WAIT_MAX_S`, default 14400s (`ORCH_SESSION_LIMIT_TOTAL_WAIT_MAX_S`). The
  park used to be `until_reset + 5s` verbatim, so a reset clock already past today rolled to
  tomorrow and parked a spawn ~24h on a notice that was wrong, stale, or lifted early.
  `SESSION_LIMIT_WAITS_DEFAULT` (`ORCH_SESSION_LIMIT_WAITS`) is DERIVED as
  `ceil(total / cadence)` so the probe count always covers the budget — a hardcoded low count
  would turn "probe more often" into "give up sooner"
  (`test_default_probe_count_covers_the_total_park_budget` pins this). The `agent_capacity`
  `rate_limit` gate's `retry_after` is clamped to the same cadence: rate_limit is the one failure
  class whose `retry_after` comes from vendor text, and an unclamped value would gate every later
  spawn (and every concurrent worker) until the stated reset, so this spawn would wake early from
  its capped park only to be refused by its own cache entry. The park log line now reads
  `sleeping Ns (reset stated HH:MM) then re-probing (N probe(s) left)`.
- **AddOns run after a task's own work, before commit** (`addons/runner.run_addons`,
  called from `orchestrator/integrate.py` and `router/preflight.py`). `install`/`configure`
  failures are swallowed (best-effort priming); `run()` failures propagate. An add-on config'd
  `required: true` turns a `run()` failure into `AddOnFailure`, which blocks/quarantines the PR
  the same way a failed drift/smoke gate does; a non-required failure is logged `WARN` and
  skipped. Never call an `AddOn`'s methods directly outside `addons/runner.py`.
- **An add-on's self-reported `changed` is not trusted for committing** — `_stage_and_commit`
  always re-checks `git diff --cached --quiet` after staging, so an add-on claiming a change
  that turns out identical to HEAD produces no empty commit.
- **`policy["add_ons"]` needs real YAML, not `parse_policy_yaml`'s one-level-nesting subset**
  (`router/policy._resolve_add_ons`) — per-add-on config is itself a nested dict
  (`add_ons: {aspens: {enabled, target, required}}`), and the one-level parser flattens those
  keys up as siblings of the add-on name instead of nesting them. A malformed top-level shape
  falls back to `{}`, never widening the zero-add-ons default.
- **`AspensAddOn.install` never overwrites an `aspens` CLI already on PATH** (`addons/aspens.py`):
  it only runs `npm install -g aspens` when `shutil.which("aspens")` is empty, and still refreshes
  the machine-local freshness marker when the CLI is present. An unconditional install replaced an
  operator's `npm link`ed fork with the registry build (2026-09-01) and reintroduced a destructive
  doc-sync rewrite — keep the PATH check.
- **`AspensAddOn.configure` always passes `--mode all --strategy improve --yes`** to
  `aspens doc init` (`addons/aspens.py`): without them, the CLI falls back to interactive
  prompts (generation mode, existing-docs strategy, hook-install confirmation) that fail
  immediately under this add-on's non-interactive `subprocess.run`, leaving `.aspens.json`
  never created.
- **Policy-sourced defaults for `full-real` flags live in code, not in agent prose.**
  `live._default_merge_method` (sibling of `_default_post_merge_smoke_cmd`) resolves
  `merge_method_by_base[--base]` via `router/policy.merge_method_for_branch` whenever
  `--merge-method` is omitted; an explicit flag always wins, and a branch with no override
  resolves `None` so `verify._detect_merge_method`'s repo-wide GitHub-settings query still
  applies. Before this default existed the flag was only ever sourced from policy by the calling
  agent, and a launch that forgot it merged datalena group PRs with `--merge` against a
  squash-only `dev` and quarantined each on a green tree (2026-09-01). Never add a new
  policy-backed `full-real` flag that relies on the agent remembering to pass it.
  `_resolve_max_workers` is the same pattern for `--max-workers`.
- **Smoke-gate flaky retry is policy-driven, and a flake is a signal, not a knob.**
  `integrate_smoke_retries` (default `0`, recommend `1`) re-runs the smoke command on a non-zero
  exit before quarantining the group. A pass-after-retry is logged as `FLAKY` and recorded under
  the run journal's `smoke_flakes` map, so a repeated entry for the same suite is a signal to fix
  the flake, not to raise the count.
- **`auto_merge()` treats a GitHub METHOD rejection as retryable, not a quarantine.** When the
  direct `gh pr merge` fails with an `_AUTO_MERGE_METHOD_SIGNALS` match (e.g. "Merge commits are
  not allowed on this repository"), `_retry_auto_merge_methods(..., auto=False)` retries the
  direct merge with each remaining method (squash, rebase, merge) before anything else and caches
  the working method on `self._merge_method` for later groups. A direct retry that hits a
  `_BRANCH_PROTECTION_SIGNALS` block returns `(False, method, err)` immediately so the existing
  `--auto` arming fallback arms with the method GitHub accepted, not the rejected one — do not
  keep iterating methods past a protection block or you overwrite that signal.

## Critical files
- `conductor/runplan.py` — RunPlan safety rule and `unordered_file_collisions()` assertion
- `conductor/import_deps.py` — infers RunPlan dependency edges from Python `ast` imports plus
  dynamic `importlib.util.spec_from_file_location`/`importlib.import_module` calls, and from a
  regex scan of TS/JS relative specifiers; unresolvable expressions are skipped, never guessed
- `orchestrator/coordinator.py` — `runnable_frontier`/`plan_groups`, pure/side-effect-free;
  `IN_FLIGHT` is the status set the slot-refilling scheduler relies on
- `taskformats/base.py` — `TaskSource` protocol; `orchestrator/` must never construct a
  format-specific task path itself, always go through the active `TaskSource`
- `taskformats/openspec/schema.py` — `parse_tasks_md`/`ParsedTasks` (`.tasks`, `.warnings`,
  `.untrackable`): group and task regexes, the indented `files:`/`review:`/`depends:`
  continuation lines, and the top-level-only untrackable-checkbox rule
- `taskformats/openspec/normalize.py` — `normalize_untrackable_task_ids()` and the
  `worktrail-normalize-openspec-task-ids` CLI: group-scoped id assignment above the highest
  existing suffix, atomic mode-preserving write, read-only `--check`
- `addons/runner.py` — the only caller of `AddOn.install`/`configure`/`run`
- `orchestrator/dispatch.py` — `_ROLE_ACTION` per-role action text (review/fix `missing_context`
  rule), `build_worker_prompt`/`build_group_prompt` hard rules (`pre_commit_cmd`), and
  `transition`'s review-status routing (`PASSED|FAILED|SKIPPED-SMALL-DIFF`)
- `orchestrator/live.py` — `_default_merge_method`/`_default_post_merge_smoke_cmd`/
  `_resolve_max_workers`: the code-level policy defaults `main()` applies to `full-real` when a
  flag is omitted; `_slot_refilling_fanout`: the one slot-refilling fan-out loop both
  `live_run_real` and `_pipeline_scheduler` drive, with its `on_completion` hand-off to
  `_dispatch_terminal_groups` and the integrate+verify pool; `precheck`: the OpenSpec-vs-devkit
  "all files exist" INFO/WARN split; `LiveSpawn.pre_commit_cmd`: the lazy policy-backed
  property threaded into the worker ctx; `_branch_content_in_base`/`dependency_start_ref`:
  ancestry + merge-tree (clean OR conflicted = in base) decision on whether a retained
  dependency branch is a stacking point or already squash-merged;
  `_require_spec_at_fanout_refs`: the launch-time spec-presence check (fatal at `HEAD`; a warning
  only when `<remote>/<base>` lacks it) whose base-ref warning is deliberately skipped for an
  `openspec/changes/<id>` spec, whose commit belongs on its own `chg/` branch rather than base;
  `_target_for_harness`/`_machine_wide_target_for_harness`: the harness→routing-target
  translation a spawn call site needs before it can pin a named harness+model through
  `explicit_cell_override` + `tier="explicit"` (`run_research_session`'s `--fork-research`
  pre-load and `smoke()`'s connectivity probe; the machine-wide resolver raises
  `OperatorConfigError` for an undeclared harness)
- `orchestrator/spawnlib.py` — `_with_default_setting_sources`/`worker_guard_settings_json`:
  the per-`claude`-spawn defaults (`--setting-sources project,local` plus the `--settings`
  guard-hook JSON) that `build_cmd` applies unless the caller passed them explicitly;
  `build_child_env`'s `env_profiles=` keyword (`_apply_env_profile`, `_profile_name`,
  `_PROVIDER_REDIRECT_VARS`) that injects a target's `auth.profile` before the harness/pool
  branch, and `explicit_cell_override`'s whole-definition throwaway routing file;
  `SESSION_LIMIT_REPROBE_MAX_S`/`SESSION_LIMIT_TOTAL_WAIT_MAX_S`/`SESSION_LIMIT_WAITS_DEFAULT`
  and the bounded session-limit park + clamped `rate_limit` capacity gate inside `spawn_agent`
  (pinned by `SessionLimitRetry` in `tests/orchestrator/test_spawnlib.py`)
- `orchestrator/worktree_guard_hook.py` — the PreToolUse guard itself (`decide`,
  `_canonical_root`, `HOOK_MATCHER`); runnable as `python -m`, reads the hook payload on stdin,
  prints a `deny` decision or nothing, always exits 0
- `orchestrator/verify.py` — `auto_merge()` and `_retry_auto_merge_methods`; the only place a
  merge-method rejection is turned into a method retry; `_salvage_uncommitted` and the
  per-strike `continue` in `wait_and_fix_ci`; `_unrelated_test_failure`/`_rerun_failed_checks`,
  the free-rerun probe `wait_and_fix_ci` tries once before spawning a ci-fix worker

---
**Last Updated:** 2026-11-25
