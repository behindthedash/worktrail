## Context

`verify_one` retargets and verifies one dependent group when its turn arrives; it does not reconcile an arbitrary open stack after GitHub has retargeted a child. Current GitHub base links alone cannot recover the original edge once a parent branch is deleted or a child retargeted. See the proposal for the observed failure.

## Goals / Non-Goals

**Goals:** An explicit operation can recover original dependency order, refresh current bases safely, and give actionable per-PR outcomes without merging.

**Non-Goals:** Inferring lost edges from branch names or history; automatically resolving arbitrary conflicts; changing existing land/verify merge policies; reconciling PRs outside the supplied stack.

## Decisions

1. Add `worktrail-reconcile-stack`, accepting an explicit repository, triggering parent PR, and JSON manifest containing PR numbers, original parent PR numbers, and each PR's declared task paths. Validate a unique, acyclic graph and scopes before mutations. This survives retargeting; discovering only current GitHub base links would miss the very child whose edge was erased. An operator can construct the manifest from the run plan or other known stack records.
2. Traverse all manifest descendants of the trigger in topological order, querying live PR state, head and base each time. Skip closed/merged PRs but traverse their known children. An open child whose current base is another manifest PR head must wait for that PR's successful refresh. Refuse an inconsistent or ambiguous graph rather than guess. Existing verification waves alone cannot handle an operator's already-retargeted external stack.
3. In isolated temporary worktrees fetch exact head and actual base, merge the base into the head without strategy overrides, and refuse conflicts. Compare the resulting PR diff against its declared scope, allowing inherited base content but no out-of-scope PR changes; do not discard changes to make the gate pass. Run the applicable existing compile and preflight gates before publishing. Push with a lease tied to the observed head, re-read base and head before and after publication, and fail on drift rather than overwrite concurrent work. Do not touch dirty existing worktrees. A no-op is still gated and inspected; repeated runs are safe.
4. Report each PR as refreshed, already current, skipped, blocked, or failed with a reason, plus distinct GitHub mergeability and check states. Unknown mergeability and pending checks remain pending, not conflicts or success. Failures block descendants but not independent branches. No merge or auto-merge is requested. A standalone command avoids changing unattended merge decisions in `land_pr` or `verify`.

## Risks / Trade-offs

- Incorrect or incomplete manifest → validate graph, repository identities, live PRs and scopes; report that only supplied descendants were inspected. Missing historical edges cannot be discovered reliably after retargeting.
- Concurrent pushes or base changes → use observed object IDs and lease, recheck live state, stop and require a rerun on drift.
- Conflict or gate failure → retain diagnostics, do not push that PR, block its descendants, and allow an operator to resolve and rerun.
