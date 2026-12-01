## Why

After a parent PR merges, GitHub can retarget its child while the child's branch remains stale or conflicts with its new base. In wake-up-sooner PRs #514–#516, refreshing the individual PR was insufficient: open descendants needed manual refresh in dependency order.

## What Changes

- Provide an operator-invoked stack reconciliation using an explicit stack manifest, including original parent relationships and task file scopes, so descendants remain identifiable after GitHub retargets a PR.
- Refresh affected open descendants against their current GitHub bases in parent-before-child order, run applicable compile and preflight gates, and report mergeability and checks separately.
- Stop affected downstream work on unsafe or failed refreshes, preserve unrelated work, and leave merge decisions to the operator.

## Capabilities

### New Capabilities

- `stacked-pr-descendant-reconciliation`: Discover and safely refresh an explicitly identified stack of open descendant PRs after a parent merge or base retarget.

### Modified Capabilities

None.

## Impact

Adds a stack reconciliation command and implementation under `src/worktrail/router/`, its console entry point, and focused tests. It uses GitHub and git plus existing compile and preflight gates; it does not change the existing individual PR landing or verification paths.
