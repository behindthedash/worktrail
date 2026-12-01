## 1. Reconcile a known stack

- [ ] 1.1 Implement `worktrail-reconcile-stack` in `src/worktrail/router/reconcile_stack.py` and register it in `pyproject.toml`. Accept repository, trigger PR, and JSON manifest of PR numbers, original parent edges and task paths; validate the graph and scopes before changes. Traverse descendants in dependency order using live PR state and actual base, including through closed nodes. In isolated worktrees refresh without strategy overrides, enforce scope and applicable compile/preflight gates, publish only with a head lease and live head/base drift checks, and never merge or arm auto-merge. Report per-PR outcomes, mergeability and check states separately; block failed descendants while continuing independent branches. Document the manifest, invocation, outcomes, limitations and rerun procedure in `docs/reconcile-stacked-prs.md`. Add focused tests with real git and mocked GitHub for retargeted multi-level stacks, branching, closed nodes, invalid graphs, scope violations, conflicts, gate failures, concurrent drift, pending statuses, dirty worktrees and idempotent reruns. (Requirement: Identify affected descendants from an explicit stack) (Requirement: Safely refresh each open descendant) (Requirement: Report and isolate stack outcomes)
  files: src/worktrail/router/reconcile_stack.py pyproject.toml tests/router/test_reconcile_stack.py docs/reconcile-stacked-prs.md

## 2. Verification

- [ ] 2.1 [e2e] Run the focused tests, full pytest suite, golden orchestrator check, pinned lint and shebang checks; resolve any regressions.
