# stacked-pr-descendant-reconciliation Specification

## Purpose

Enable an operator to refresh known stacked pull request descendants safely after a parent merges or a base changes.

## Requirements

### Requirement: Identify affected descendants from an explicit stack

The system SHALL provide an operator-invoked reconciliation accepting a repository, triggering parent PR, and manifest of PR identities, original parent edges, and declared task file scopes. It SHALL validate the manifest for unique PR identities, a present trigger, unambiguous acyclic edges, and nonempty scopes before mutation. It SHALL traverse all supplied transitive descendants in dependency order, including through closed or merged nodes, and report that coverage is limited to the supplied manifest. It SHALL use live GitHub PR state, head and actual base, and SHALL refuse inconsistent repository or dependency information rather than guess.

#### Scenario: Retarget has erased an original edge
- **WHEN** a parent merges and GitHub retargets its open child to main while a grandchild still targets the child
- **THEN** reconciliation uses the manifest's original edges to identify both descendants and processes the child before the grandchild using their actual live bases

#### Scenario: Invalid graph
- **WHEN** the manifest contains a cycle, ambiguous parent, missing trigger, duplicate PR, or missing scope
- **THEN** reconciliation reports the error before modifying any branch

### Requirement: Safely refresh each open descendant

For each affected open PR, the system SHALL refresh its branch against its actual current GitHub base, preserve the PR's declared task scope, and run applicable compile and preflight gates before publishing. It SHALL reject conflicts, out-of-scope changes, failed gates, unavailable data, or concurrent head/base drift without overwriting remote work. Publishing SHALL use a lease against the observed head. Reconciliation SHALL NOT merge or enable auto-merge on any PR and SHALL leave existing dirty worktrees untouched.

#### Scenario: Base has advanced cleanly
- **WHEN** an open descendant's base has advanced and its refresh is clean, scoped, and passes applicable gates
- **THEN** reconciliation publishes the refreshed branch with a head lease and verifies its live head and base

#### Scenario: Conflict or out-of-scope result
- **WHEN** refresh conflicts or would leave a PR diff outside its declared task scope
- **THEN** reconciliation reports the failure without publishing that refresh or silently discarding content

#### Scenario: Concurrent update
- **WHEN** the PR head or base changes during reconciliation
- **THEN** reconciliation stops that PR safely and reports drift for a rerun

### Requirement: Report and isolate stack outcomes

The system SHALL report each supplied affected descendant's outcome and distinguish GitHub mergeability from check status. Unknown mergeability and pending checks SHALL be reported as pending rather than as conflicts or successful checks. Failure or uncertainty that prevents safe refresh SHALL block dependent descendants while independent branches may continue. A rerun SHALL safely handle already-current and closed PRs without creating unnecessary updates.

#### Scenario: Failed child and independent sibling
- **WHEN** a child cannot be refreshed and another child has no dependency on it
- **THEN** its descendants are reported blocked and the independent child can still be reconciled

#### Scenario: GitHub has not finished computing
- **WHEN** GitHub reports unknown mergeability and checks are pending after refresh
- **THEN** the report identifies both pending states separately and does not claim the PR is conflicting or checks passed

#### Scenario: Repeat reconciliation
- **WHEN** reconciliation is rerun with an already-current open PR or a closed descendant
- **THEN** it reports the no-op or skip and continues traversing known descendants without an unnecessary push
