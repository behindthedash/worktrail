# Reconcile a known stacked pull request

`worktrail-reconcile-stack` refreshes the open descendants of a trigger PR from
an explicit dependency manifest. It recovers original parent edges after a PR
has been retargeted or a closed parent is no longer visible in the live stack.
The command only inspects the PRs in the supplied manifest. It does not infer
missing edges, merge PRs, or enable auto-merge.

## Manifest

Create a JSON file with one entry for each PR in the known stack. `parent_pr`
is the original parent PR number, or `null` for a stack root. `task_paths` lists
the files or path patterns that PR is allowed to change. Paths are repository
relative; absolute paths and `..` components are rejected.

```json
{
  "pull_requests": [
    {"number": 120, "parent_pr": null, "task_paths": ["src/core.py"]},
    {"number": 121, "parent_pr": 120, "task_paths": ["src/child.py"]},
    {"number": 122, "parent_pr": 121, "task_paths": ["tests/test_child.py"]}
  ]
}
```

The manifest must have unique positive PR numbers, known parent references,
non-empty scopes, no cycles, and one connected component containing the trigger.
The head branches must exist in the target repository; fork-head PRs are not
supported. Construct the manifest from the run plan or other durable stack
records. A current GitHub base link is not enough to recover an edge that was
already erased.

## Invocation

```bash
worktrail-reconcile-stack \
  --repo /path/to/checkout \
  --trigger-pr 120 \
  --manifest /path/to/stack.json
```

The trigger must be in the manifest. The command visits its descendants in
dependency order, including descendants behind closed or merged PRs. Before
refreshing each open PR it re-reads its live head and base, fetches the PR head
and current base, and checks that the fetched object IDs still match. It uses a
temporary detached worktree, merges the base without strategy overrides,
checks the resulting PR-only diff against `task_paths`, checks compile markers
for changed OpenSpec task files, and runs the repository's pre-PR gate. It then
re-reads live head/base state, pushes with a lease against the observed head,
and verifies head/base once more. A changed head, base, scope, gate, or merge
conflict stops that PR before publishing; a race detected after publication is
reported as failed and requires a rerun.

## Outcomes and reruns

JSON output reports each descendant as `refreshed`, `already_current`,
`skipped`, `blocked`, or `failed`. Mergeability, GitHub merge-state, and check
state are separate fields. Unknown mergeability and pending checks remain
unknown/pending; they are never reported as a successful merge. A failed PR
blocks its descendants while independent branches continue. The command does
not merge any PR or request auto-merge.

Resolve a conflict or gate failure, then rerun the same manifest. An already
current PR is still inspected and gated. Lease and drift checks make repeated
runs safe, and the output's `inspected_descendants` and `limitations` fields
make clear that PRs omitted from the manifest were not discovered or checked.
