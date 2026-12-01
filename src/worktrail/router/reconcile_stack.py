"""Safely refresh the known descendants of a stacked pull request."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Runner = Callable[..., subprocess.CompletedProcess]


class ReconcileError(ValueError):
    """Invalid manifest or unsafe repository state."""


@dataclass(frozen=True)
class StackPR:
    number: int
    parent: int | None
    task_paths: tuple[str, ...]


def _call(
    runner: Runner, command: list[str], **kwargs: Any
) -> subprocess.CompletedProcess:
    try:
        return runner(command, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReconcileError(f"could not run {command[0]}: {exc}") from exc


def load_manifest(path: str | Path) -> tuple[dict[int, StackPR], list[int]]:
    """Load and validate an explicit PR dependency graph."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReconcileError(f"cannot read manifest: {exc}") from exc
    entries = raw.get("pull_requests") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ReconcileError("manifest must contain a non-empty pull_requests array")
    nodes: dict[int, StackPR] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ReconcileError("each pull_requests entry must be an object")
        number, parent, paths = (
            entry.get("number"),
            entry.get("parent_pr"),
            entry.get("task_paths"),
        )
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise ReconcileError("each PR number must be a positive integer")
        if parent is not None and (
            not isinstance(parent, int)
            or isinstance(parent, bool)
            or parent <= 0
            or parent == number
        ):
            raise ReconcileError(f"PR #{number} has an invalid parent_pr")
        if number in nodes:
            raise ReconcileError(f"duplicate PR #{number}")
        if (
            not isinstance(paths, list)
            or not paths
            or any(
                not isinstance(item, str)
                or not item
                or item.startswith("/")
                or ".." in Path(item).parts
                for item in paths
            )
        ):
            raise ReconcileError(
                f"PR #{number} must declare safe, non-empty task_paths"
            )
        nodes[number] = StackPR(number, parent, tuple(paths))
    for node in nodes.values():
        if node.parent is not None and node.parent not in nodes:
            raise ReconcileError(
                f"PR #{node.number} references missing parent #{node.parent}"
            )
    children: dict[int, list[int]] = defaultdict(list)
    indegree = {number: 0 for number in nodes}
    for node in nodes.values():
        if node.parent is not None:
            children[node.parent].append(node.number)
            indegree[node.number] += 1
    ready = deque(sorted(n for n, degree in indegree.items() if degree == 0))
    order: list[int] = []
    while ready:
        number = ready.popleft()
        order.append(number)
        for child in sorted(children[number]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(order) != len(nodes):
        raise ReconcileError("manifest graph contains a cycle")
    return nodes, order


def _run(runner: Runner, command: list[str], *, cwd: Path | None = None) -> str:
    result = _call(
        runner,
        command,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ReconcileError(
            (result.stderr or result.stdout or "command failed").strip()
        )
    return result.stdout.strip()


def _gh_json(runner: Runner, *args: str) -> dict[str, Any]:
    output = _run(runner, ["gh", *args])
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise ReconcileError(f"GitHub returned invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ReconcileError("GitHub response must be an object")
    return value


def _pr(runner: Runner, number: int, slug: str) -> dict[str, Any]:
    return _gh_json(
        runner,
        "pr",
        "view",
        str(number),
        "-R",
        slug,
        "--json",
        "number,state,url,headRefName,headRefOid,baseRefName,baseRefOid,mergeable,mergeStateStatus,statusCheckRollup",
    )


def _repo_slug(runner: Runner, repo: Path) -> str:
    result = _call(
        runner,
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ReconcileError(
            (result.stderr or result.stdout or "gh repo view failed").strip()
        )
    return result.stdout.strip()


def _stack_order(
    nodes: dict[int, StackPR], order: list[int], trigger: int
) -> list[int]:
    if trigger not in nodes:
        raise ReconcileError(f"trigger PR #{trigger} is not in the manifest")
    children: dict[int, list[int]] = defaultdict(list)
    for node in nodes.values():
        if node.parent is not None:
            children[node.parent].append(node.number)
    descendants: set[int] = set()
    todo = list(children[trigger])
    while todo:
        number = todo.pop()
        if number in descendants:
            continue
        descendants.add(number)
        todo.extend(children[number])
    connected = {trigger, *descendants}
    parents = {node.number: node.parent for node in nodes.values()}
    cursor = trigger
    while parents[cursor] is not None:
        cursor = parents[cursor]  # type: ignore[assignment]
        connected.add(cursor)
    if connected != set(nodes):
        raise ReconcileError(
            "manifest contains PRs disconnected from the trigger stack"
        )
    rank = {number: index for index, number in enumerate(order)}
    return sorted(descendants, key=rank.__getitem__)


def _dirty_worktree_for_branch(repo: Path, branch: str, runner: Runner) -> bool:
    listing = _run(runner, ["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    paths: list[tuple[Path, str | None]] = []
    current: Path | None = None
    current_branch: str | None = None
    for line in listing.splitlines() + [""]:
        if line.startswith("worktree "):
            if current is not None:
                paths.append((current, current_branch))
            current, current_branch = Path(line[9:]), None
        elif line.startswith("branch "):
            current_branch = line[7:].removeprefix("refs/heads/")
        elif not line and current is not None:
            paths.append((current, current_branch))
            current, current_branch = None, None
    for path, worktree_branch in paths:
        if worktree_branch != branch:
            continue
        status = _run(runner, ["git", "-C", str(path), "status", "--porcelain"])
        if status:
            return True
    return False


def _allowed(path: str, scopes: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, scope) for scope in scopes)


def _status_checks(pr: dict[str, Any]) -> str:
    checks = pr.get("statusCheckRollup") or []
    if not checks:
        return "none"
    conclusions = {
        str(c.get("conclusion") or c.get("status") or "PENDING").upper() for c in checks
    }
    if conclusions & {
        "FAILURE",
        "ERROR",
        "TIMED_OUT",
        "ACTION_REQUIRED",
        "CANCELLED",
        "STARTUP_FAILURE",
    }:
        return "failure"
    if conclusions <= {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return "success"
    return "pending"


def _mergeability(pr: dict[str, Any]) -> str:
    value = pr.get("mergeable")
    return value if value in {"MERGEABLE", "CONFLICTING", "UNKNOWN"} else "UNKNOWN"


def _refresh_one(
    repo: Path, slug: str, node: StackPR, live: dict[str, Any], runner: Runner
) -> dict[str, Any]:
    number = node.number
    if live.get("state") != "OPEN":
        return {
            "number": number,
            "outcome": "skipped",
            "reason": f"PR state is {live.get('state')}",
            "mergeability": _mergeability(live),
            "checks": _status_checks(live),
        }
    head, base = live.get("headRefName"), live.get("baseRefName")
    head_oid, base_oid = live.get("headRefOid"), live.get("baseRefOid")
    if not all(isinstance(v, str) and v for v in (head, base, head_oid, base_oid)):
        raise ReconcileError(f"PR #{number} is missing live head or base identity")
    if _dirty_worktree_for_branch(repo, head, runner):
        raise ReconcileError(f"PR #{number} branch {head!r} has a dirty local worktree")
    with tempfile.TemporaryDirectory(prefix=f"worktrail-stack-{number}-") as temporary:
        wt = Path(temporary) / "worktree"
        remote_head = _run(
            runner,
            [
                "git",
                "-C",
                str(repo),
                "ls-remote",
                "--heads",
                "origin",
                f"refs/heads/{head}",
            ],
        )
        if not remote_head or remote_head.split()[0] != head_oid:
            raise ReconcileError(
                f"PR #{number} head branch is not the observed branch in origin; forked PR heads are not supported"
            )
        _run(
            runner,
            [
                "git",
                "-C",
                str(repo),
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/pull/{number}/head:refs/worktrail/pr/{number}/head",
                f"+refs/heads/{base}:refs/worktrail/base/{number}",
                f"+refs/heads/{base}:refs/remotes/origin/{base}",
            ],
        )
        fetched_head = _run(
            runner,
            ["git", "-C", str(repo), "rev-parse", f"refs/worktrail/pr/{number}/head"],
        )
        fetched_base = _run(
            runner,
            ["git", "-C", str(repo), "rev-parse", f"refs/worktrail/base/{number}"],
        )
        if fetched_head != head_oid or fetched_base != base_oid:
            raise ReconcileError(
                f"PR #{number} head or base changed during fetch; rerun reconciliation"
            )
        _run(
            runner,
            [
                "git",
                "-C",
                str(repo),
                "worktree",
                "add",
                "--detach",
                str(wt),
                fetched_head,
            ],
        )
        try:
            merge = _call(
                runner,
                [
                    "git",
                    "-C",
                    str(wt),
                    "-c",
                    "user.name=Worktrail",
                    "-c",
                    "user.email=worktrail@localhost",
                    "merge",
                    "--no-edit",
                    fetched_base,
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            if merge.returncode:
                raise ReconcileError(
                    f"PR #{number} base merge conflicted: {(merge.stderr or merge.stdout).strip()}"
                )
            changed = _run(
                runner,
                ["git", "-C", str(wt), "diff", "--name-only", fetched_base, "HEAD"],
            ).splitlines()
            outside = [path for path in changed if not _allowed(path, node.task_paths)]
            if outside:
                raise ReconcileError(
                    f"PR #{number} changes paths outside task_paths: {', '.join(outside)}"
                )
            for path in changed:
                match = re.fullmatch(r"openspec/changes/([^/]+)/tasks\.md", path)
                if match:
                    from . import check_compile_markers

                    marker = check_compile_markers.check_marker(
                        wt / "openspec" / "changes" / match.group(1)
                    )
                    if marker["status"] != "ok":
                        raise ReconcileError(
                            f"PR #{number} compile marker {marker['status']} for {match.group(1)}"
                        )
            gate = _call(
                runner,
                [
                    "worktrail-pre-pr-gate",
                    "--repo",
                    str(wt),
                    "--risk",
                    "medium",
                    "--gates",
                    "",
                    "--target-branch",
                    base,
                    "--route",
                    "D",
                ],
                cwd=str(wt),
                text=True,
                capture_output=True,
                check=False,
            )
            if gate.returncode:
                raise ReconcileError(
                    f"PR #{number} pre-PR gate failed: {(gate.stderr or gate.stdout).strip()}"
                )
            before = _pr(runner, number, slug)
            if before.get("state") != "OPEN":
                raise ReconcileError(
                    f"PR #{number} state changed before publish; rerun reconciliation"
                )
            if (
                before.get("headRefOid") != head_oid
                or before.get("baseRefOid") != base_oid
            ):
                raise ReconcileError(
                    f"PR #{number} head or base drifted before publish; rerun reconciliation"
                )
            merged_oid = _run(runner, ["git", "-C", str(wt), "rev-parse", "HEAD"])
            if merged_oid != head_oid:
                push = _call(
                    runner,
                    [
                        "git",
                        "-C",
                        str(wt),
                        "push",
                        f"--force-with-lease=refs/heads/{head}:{head_oid}",
                        "origin",
                        f"{merged_oid}:refs/heads/{head}",
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if push.returncode:
                    raise ReconcileError(
                        f"PR #{number} lease push failed: {(push.stderr or push.stdout).strip()}"
                    )
            after = _pr(runner, number, slug)
            if after.get("state") != "OPEN":
                raise ReconcileError(
                    f"PR #{number} state changed after publish; rerun reconciliation"
                )
            if (
                after.get("baseRefOid") != base_oid
                or after.get("headRefOid") != merged_oid
            ):
                raise ReconcileError(
                    f"PR #{number} head or base drifted after publish; rerun reconciliation"
                )
        finally:
            try:
                _call(
                    runner,
                    ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                    text=True,
                    capture_output=True,
                    check=False,
                )
            except ReconcileError:
                pass
    return {
        "number": number,
        "outcome": "already_current" if merged_oid == head_oid else "refreshed",
        "mergeability": _mergeability(after),
        "merge_state": after.get("mergeStateStatus") or "UNKNOWN",
        "checks": _status_checks(after),
    }


def reconcile(
    repo: str | Path,
    trigger: int,
    manifest: str | Path,
    *,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    repo = Path(repo).resolve()
    nodes, topo = load_manifest(manifest)
    targets = _stack_order(nodes, topo, trigger)
    slug = _repo_slug(runner, repo)
    live: dict[int, dict[str, Any]] = {trigger: _pr(runner, trigger, slug)}
    trigger_url = live[trigger].get("url", "")
    if f"github.com/{slug}/pull/{trigger}" not in trigger_url:
        raise ReconcileError(f"trigger PR #{trigger} does not belong to {slug}")
    outcomes: dict[int, dict[str, Any]] = {}
    branch_owners: dict[str, int] = {}
    for number in [trigger, *targets]:
        if number != trigger:
            try:
                live[number] = _pr(runner, number, slug)
            except ReconcileError as exc:
                outcomes[number] = {
                    "number": number,
                    "outcome": "failed",
                    "reason": str(exc),
                }
                continue
            url = live[number].get("url", "")
            if f"github.com/{slug}/pull/{number}" not in url:
                outcomes[number] = {
                    "number": number,
                    "outcome": "failed",
                    "reason": "PR belongs to a different repository",
                }
                continue
        pr = live[number]
        branch = pr.get("headRefName")
        if isinstance(branch, str):
            if branch in branch_owners and branch_owners[branch] != number:
                outcomes[number] = {
                    "number": number,
                    "outcome": "failed",
                    "reason": f"ambiguous head branch shared with PR #{branch_owners[branch]}",
                }
            branch_owners[branch] = number
    for number in targets:
        if number in outcomes:
            continue
        node = nodes[number]
        parent = node.parent
        if parent != trigger and parent not in outcomes:
            outcomes[number] = {
                "number": number,
                "outcome": "blocked",
                "reason": f"parent PR #{parent} was not reconciled",
            }
            continue
        if parent in outcomes and outcomes[parent]["outcome"] in {"failed", "blocked"}:
            outcomes[number] = {
                "number": number,
                "outcome": "blocked",
                "reason": f"parent PR #{parent} did not refresh successfully",
            }
            continue
        try:
            pr = _pr(runner, number, slug)
        except ReconcileError as exc:
            outcomes[number] = {
                "number": number,
                "outcome": "failed",
                "reason": str(exc),
            }
            continue
        live[number] = pr
        if pr.get("state") != "OPEN":
            outcomes[number] = {
                "number": number,
                "outcome": "skipped",
                "reason": f"PR state is {pr.get('state')}",
                "mergeability": _mergeability(pr),
                "checks": _status_checks(pr),
            }
            continue
        base_name = pr.get("baseRefName")
        expected_parent = live.get(parent, {}) if parent is not None else {}
        parent_branch = expected_parent.get("headRefName")
        if parent_branch and base_name != parent_branch and base_name in branch_owners:
            outcomes[number] = {
                "number": number,
                "outcome": "failed",
                "reason": f"live base {base_name!r} contradicts manifest parent #{parent}",
            }
            continue
        try:
            outcomes[number] = _refresh_one(repo, slug, node, pr, runner)
        except ReconcileError as exc:
            outcomes[number] = {
                "number": number,
                "outcome": "failed",
                "reason": str(exc),
                "mergeability": _mergeability(pr),
                "checks": _status_checks(pr),
            }
    return {
        "repository": slug,
        "trigger_pr": trigger,
        "inspected_descendants": targets,
        "limitations": "Only descendants explicitly listed in the supplied manifest were inspected.",
        "pull_requests": [outcomes[n] for n in targets],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--trigger-pr", required=True, type=int)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    try:
        result = reconcile(args.repo, args.trigger_pr, args.manifest)
    except ReconcileError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return (
        1
        if any(
            item["outcome"] in {"failed", "blocked"} for item in result["pull_requests"]
        )
        else 0
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
