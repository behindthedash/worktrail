#!/usr/bin/env python3.14
"""
Parallel SDD Orchestrator -- integration + grouped PRs.

After the per-task fan-out, integrate the task branches into per-group branches
(design 13.2: base first, feature groups stacked on base), push to a sandbox
GitHub repo, open one PR per group, and (optionally) drop the branches+PRs.

`finish()` integrates -> pushes -> PRs -> cleans up against a sandbox repo.
`synthetic_fanout()` fabricates per-task branches with trivial commits (NO agent
spawns), so the integration/PR mechanics can be validated for free before
spending a live run.

CLI:
  python3 integrate.py validate --sandbox owner/repo [--keep]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from ..addons import runner as addons_runner
from ..router import land_pr
from ..shared import git_merged
from ..taskformats import resolve as taskformats
from . import coordinator, dispatch, live, progress, worktree

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps `verify` a lazy import
    from . import verify

TAIL = ("e2e", "cleanup")
TERMINAL_GROUP_STATES = {"OPEN", "MERGED", "QUARANTINED"}

# Structured classification for *why* a group was quarantined, written into
# the journal's groups[name].quarantine_reason alongside state=="QUARANTINED".
# Distinguishes a group that simply never got to run (safely resumable by a
# plain re-run) from one that hit a real failure needing human review.
QUARANTINE_BUDGET_EXHAUSTED = "budget_exhausted"
QUARANTINE_TASK_FAILURE = "task_failure"
QUARANTINE_MERGE_CONFLICT = "merge_conflict"
QUARANTINE_INTEGRATION_ERROR = "integration_error"
QUARANTINE_DEPENDENCY_QUARANTINED = "dependency_quarantined"
# The merged tree built and passed smoke, but the group's spec/task bookkeeping
# has drifted from what it actually shipped (see the pre-PR drift gate below) —
# a documentation-accuracy problem, not a failing merged tree like
# QUARANTINE_INTEGRATION_ERROR, so remediation is fixing the spec/tasks, not the code.
QUARANTINE_PRE_PR_DRIFT = "pre_pr_drift"
# A `required: true` configured add-on's install/configure/run step failed
# (see `addons.runner.AddOnFailure`, per design D4). A non-required add-on's
# failure is logged and skipped instead of quarantining the group.
QUARANTINE_ADDON_FAILURE = "addon_failure"
# The group's deliverable task branch(es) merged cleanly but produced no content
# change vs the group's own base -- a delegate self-reported completion (task
# status "done") without actually implementing anything. Code-enforced backstop
# for worktrail-go's `#post-delegation-verification` mandate, which until now was
# prose-only and relied on an agent remembering to run its own `git status`
# check before trusting a delegate's report.
QUARANTINE_EMPTY_DIFF = "empty_diff"
# Same zero-diff symptom as QUARANTINE_EMPTY_DIFF, but the deliverable tasks
# declared `files` that resolve *outside* `repo` (absolute, `~`, or `..` paths):
# the worker most likely did its work in a sibling repository, where it is
# invisible to this integration and -- if committed straight onto that repo's
# checked-out default branch -- unmanaged. Reported, never remediated: the
# foreign repo is only ever inspected read-only.
QUARANTINE_FOREIGN_REPO_TARGET = "foreign_repo_target"


_HERE = Path(__file__).resolve().parent


def _spec_path_for(iw: Path, spec_id: str) -> Path:
    """Find a materialized spec, including nested devkit change specs."""
    candidates = [
        iw / "openspec" / "changes" / spec_id,
        iw / "docs" / "specs" / spec_id,
        iw / ".specify" / "specs" / spec_id,
    ]
    nested = sorted((iw / "docs" / "specs").glob(f"*/changes/{spec_id}"))
    # Preserve the historical devkit fallback when mocked or not-yet-materialized
    # specs have no on-disk path to select.
    return next((p for p in [*candidates, *nested] if p.exists()), candidates[1])


def _resolve_pre_pr_gate(here: Path = _HERE) -> Path | None:
    """Locate Worktrail's own pre-PR gate, with an explicit override for tests."""
    candidate = os.environ.get("PRE_PR_GATE_SCRIPT")
    if candidate and Path(candidate).is_file():
        return Path(candidate).resolve()
    installed = shutil.which("worktrail-pre-pr-gate")
    if installed:
        return Path(installed).resolve()
    local = here.parent.parent / "router" / "pre_pr_gate.py"
    if local.is_file():
        return local.resolve()
    return None


def _deliverable_already_in_target(
    repo: Path, spec_id: str, deliverable: list[str], target: str
) -> bool:
    """True when every deliverable task branch carries real commits whose
    content `target` already has.

    That is the "already landed, nothing left to ship" shape. It is
    deliberately distinct from "the branch has no commits at all", which is a
    delegate self-reporting completion without implementing anything -- the
    case QUARANTINE_EMPTY_DIFF exists for. Content, not commit identity: the
    tail PRs that land these tasks squash-merge, so ancestry and `git cherry`
    both report the branch as unmerged (see `shared.git_merged`).
    """
    if not deliverable:
        return False
    for tid in deliverable:
        branch = f"{spec_id}/{tid.lower()}"
        if not git_merged.has_commits_beyond(repo, branch, target):
            return False
        if not git_merged.branch_content_in_base(repo, branch, target):
            return False
    return True


def _extract_risk_from_labels(pr_labels: list[str]) -> str | None:
    for label in pr_labels:
        if label.startswith("go:risk-"):
            return label.removeprefix("go:risk-")
    return None


# Max attempts to dispatch a resolve worker when task branches conflict at assembly time.
# Assembly conflicts are deterministic (same two branches will conflict every time), so a
# single attempt is the most useful budget: if the worker can't resolve it in one pass, a
# second attempt with identical input is unlikely to succeed differently.
ASSEMBLY_RESOLVE_STRIKES = 1

# `gh` calls in the integrate tail run AFTER implement/review/merge/smoke all
# succeeded, so a single transient GitHub failure (HTTP 5xx, GraphQL "Something
# went wrong", timeouts, connection errors) must not quarantine a finished
# group -- recovery from that is fully manual (brief 20260724-142000 item 1;
# the datalena 097-app-shell run lost a 10-task group to one GraphQL 500 on
# `gh pr create`). Retry transient failures a bounded number of times with a
# short linear backoff; deterministic failures (validation errors, 422,
# "already exists", auth, unresolvable labels) keep the existing single-shot
# behavior.
GH_TRANSIENT_ATTEMPTS = 3
GH_TRANSIENT_BACKOFF_S = 5

# Substrings (lowercased match) that mark a gh failure as transient. GraphQL
# 5xx responses surface as "Something went wrong while executing your query";
# the rest cover plain HTTP 5xx, timeouts, and network-level errors.
_GH_TRANSIENT_PATTERNS = (
    "something went wrong",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway",
    "timeout",
    "timed out",
    "connection refused",
    "connection reset",
    "could not resolve host",
    "no such host",
    "unexpected eof",
    "tls handshake",
    "temporarily unavailable",
)

# Injectable sleep seam so unit tests can assert backoff without real waits.
_retry_sleep = time.sleep


def _gh_error_is_transient(text: str) -> bool:
    t = (text or "").lower()
    return any(p in t for p in _GH_TRANSIENT_PATTERNS)


def _run_gh_with_retry(cmd: list, cwd) -> subprocess.CompletedProcess:
    """Run a gh command, retrying only transient failures (bounded, short backoff).

    Returns the last CompletedProcess either way -- callers keep their existing
    returncode/output handling, so a deterministic failure (or a transient one
    that persists through every attempt) flows into the same quarantine/fallback
    paths as before.
    """
    r = subprocess.run(cmd, check=False, capture_output=True, text=True, cwd=str(cwd))
    for attempt in range(1, GH_TRANSIENT_ATTEMPTS):
        if r.returncode == 0:
            return r
        err = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()
        if not _gh_error_is_transient(err):
            return r
        wait = GH_TRANSIENT_BACKOFF_S * attempt
        detail = (err or "(no output)").splitlines()[-1][:160]
        print(
            f"  RETRY gh {' '.join(cmd[1:3])} transient failure "
            f"(attempt {attempt}/{GH_TRANSIENT_ATTEMPTS - 1}, waiting {wait}s): {detail}"
        )
        _retry_sleep(wait)
        r = subprocess.run(
            cmd, check=False, capture_output=True, text=True, cwd=str(cwd)
        )
    return r


def _git(repo, *args, check=True):
    return live._git(Path(repo), *args, check=check)


def _foreign_git(repo: Path, *args) -> str | None:
    """Read-only `git -C <foreign repo> ...`; None on any failure (never raises)."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip()


def _is_foreign_path(repo: Path, declared: str) -> Path | None:
    """Resolved path when `declared` (absolute, `~`, or `..`) lands outside `repo`."""
    expanded = os.path.expanduser(declared)
    climbs = ".." in Path(expanded).parts
    if not (os.path.isabs(expanded) or expanded.startswith("~") or climbs):
        return None
    resolved = (Path(repo) / expanded).resolve()
    root = Path(repo).resolve()
    if resolved == root or root in resolved.parents:
        return None
    return resolved


def _unmanaged_default_branch_commits(top: Path) -> tuple[str, int] | None:
    """(branch, unpushed count) when `top` sits on its default branch with commits
    ahead of upstream; None when clean or when any git call fails."""
    branch = _foreign_git(top, "symbolic-ref", "--short", "HEAD")
    if not branch:
        return None
    default = _foreign_git(top, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if default:
        default = default.split("/", 1)[-1]
    else:
        default = next(
            (
                b
                for b in ("main", "master")
                if _foreign_git(top, "rev-parse", "--verify", "--quiet", b) is not None
            ),
            None,
        )
    if default is None or branch != default:
        return None
    count = _foreign_git(top, "rev-list", "--count", "@{u}..HEAD")
    if count is None or not count.isdigit() or int(count) == 0:
        return None
    return branch, int(count)


def foreign_repo_targets(repo: Path, deliverable_tasks: list[dict]) -> list[dict]:
    """Foreign repositories behind the deliverable tasks' declared `files`.

    Each entry is ``{"repo": <git top-level or the path itself>, "unmanaged":
    (branch, count) | None}``, one per distinct foreign repo, in first-seen order.
    The foreign repo is only ever read; any git failure yields no finding.
    """
    found: dict[str, dict] = {}
    for t in deliverable_tasks:
        for declared in t.get("files") or []:
            resolved = _is_foreign_path(repo, str(declared))
            if resolved is None:
                continue
            probe = resolved
            while not probe.is_dir() and probe.parent != probe:
                probe = probe.parent
            top = _foreign_git(probe, "rev-parse", "--show-toplevel")
            key = str(Path(top).resolve()) if top else str(resolved)
            if key in found:
                continue
            found[key] = {
                "repo": key,
                "unmanaged": (
                    _unmanaged_default_branch_commits(Path(key)) if top else None
                ),
            }
    return list(found.values())


def _foreign_repo_message(foreign: list[dict]) -> str:
    names = ", ".join(f["repo"] for f in foreign)
    msg = f"deliverable tasks declare files in foreign repo(s): {names}"
    for f in foreign:
        if f["unmanaged"]:
            branch, count = f["unmanaged"]
            msg += (
                f"; UNMANAGED DEFAULT-BRANCH COMMIT: {f['repo']} is on '{branch}' "
                f"with {count} unpushed commit(s)"
            )
    return msg


def current_branch(repo) -> str:
    return live._git(Path(repo), "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _rmdir_if_empty(path: Path) -> None:
    """Remove `path` only if it is an empty directory; swallow every OSError
    (non-empty, missing, permission). Used to drop a throwaway checkout's parent
    (`<repo>-integrate/`, `<repo>-checkbox-check/`) once its last leaf is gone.
    Never called on `<repo>-worktrees/`."""
    try:
        os.rmdir(path)
    except OSError:
        pass


@contextlib.contextmanager
def _integration_worktree(repo: Path, branch: str, start_ref: str, git_lock=None):
    """Build a group branch in a throwaway worktree, never moving `repo`'s HEAD.

    The old code ran `git checkout -B <group> <start>` *inside* `repo`, which is the
    spec worktree -- hijacking HEAD off the spec branch and discarding any uncommitted
    `files:` edits, so every integration resume needed a manual `git switch` back.
    Instead we `git worktree add -B <group> <tmp> <start>`: the group branch ref is
    created/reset in an isolated checkout that we tear down afterward (the branch ref
    persists; only the temp checkout is removed). This also makes per-group integration
    safe to run concurrently (pipeline mode) -- each group merges in its own tree.

    worktree add/prune/remove mutate the shared .git registry, so they are serialized
    under `git_lock` when one is supplied (the pipeline's registry lock); the merges
    and push happen in the isolated tree and need no lock. Yields the worktree Path.
    """
    repo = Path(repo)
    lock = git_lock if git_lock is not None else contextlib.nullcontext()
    # `git worktree add` creates intermediate parent dirs, so we don't pre-mkdir
    # (which would also touch the real filesystem under mocked unit tests).
    wt = (
        repo.parent
        / f"{repo.name}-integrate"
        / f"{branch.replace('/', '-')}-{uuid.uuid4().hex[:8]}"
    )
    with lock:
        # A crashed/killed earlier integration can leave its own throwaway checkout
        # registered with the group branch still checked out; `worktree add -B` then
        # fails outright because the branch is in use elsewhere. Reclaim only our own
        # leftovers (anything under `<repo>-integrate/`) -- a checkout of the same
        # branch anywhere else is the operator's, and stays untouched.
        for stale in live._worktree_checkouts_on_branch(repo, branch):
            if stale.parent.resolve() != wt.parent.resolve():
                continue
            _git(repo, "worktree", "remove", "--force", str(stale), check=False)
            shutil.rmtree(stale, ignore_errors=True)
        _git(
            repo, "worktree", "prune", check=False
        )  # clear stale registrations from crashes
        r = _git(
            repo, "worktree", "add", "-f", "-B", branch, str(wt), start_ref, check=False
        )
        if r.returncode != 0:
            # Mirror add_stacked_worktree()'s task-level resilience (live.py): a
            # registration can still go stale between the prune above and this add
            # (a concurrent/crashed run touching the shared .git/worktrees registry).
            # Prune once more and retry before giving up.
            _git(repo, "worktree", "prune", check=False)
            r = _git(
                repo,
                "worktree",
                "add",
                "-f",
                "-B",
                branch,
                str(wt),
                start_ref,
                check=False,
            )
        if r.returncode != 0:
            raise live.WorktreeAddError(
                f"git worktree add failed for group branch {branch}: "
                f"{(r.stderr or '').strip()[:300]}"
            )
    try:
        yield wt
    finally:
        with lock:
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(
                wt, ignore_errors=True
            )  # belt-and-suspenders if remove no-op'd
            _rmdir_if_empty(wt.parent)


def _strip_spec_folder_to_base(iw: Path, spec_id: str, base_ref: str) -> None:
    """Reset the active spec folder to base_ref in a non-spec-carrier branch.

    Sibling independent groups all carry TASK-*.md status updates, causing add/add
    (or modify/modify) conflicts when the first sibling merges into the real base.
    Only the designated spec-carrier group (the "base" group, or the first feature
    group when no base group exists) carries spec folder changes forward. All other
    independent siblings reset it to base_ref so their PRs introduce zero spec-folder
    diff and cannot conflict on those files.
    """
    spec_path = _spec_path_for(iw, spec_id)
    p = _git(
        iw, "checkout", base_ref, "--", str(spec_path.relative_to(iw)), check=False
    )
    if p.returncode != 0:
        return
    diff = _git(iw, "diff", "--cached", "--quiet", check=False)
    if diff.returncode != 0:  # staged changes present after reset
        _git(
            iw,
            "commit",
            "-m",
            f"chore: reset spec folder to {base_ref} (non-spec-carrier group)",
        )


def _write_group_task_status(iw: Path, spec_id: str, group: dict, status: dict) -> None:
    """Write ``completed`` into this group's own task files, once, on the group
    branch -- the single point where run bookkeeping reaches the spec artifact.

    Task branches deliberately carry no ``docs/specs/**`` diff (see
    ``live.cleanup_task_in_python``): status lives in the run journal during a
    run. Without this step a merged PR would leave the artifact stale.

    Scoped to ``group["tasks"]``, so sibling group branches touch disjoint task
    files and cannot add/add conflict on them -- which is why this runs *after*
    ``_strip_spec_folder_to_base()`` rather than instead of it: the strip still
    owns resetting any *other* spec-folder drift, and this re-applies only the
    status this group is entitled to write.

    ``group["checkbox_tasks"]``, when present, is used instead of
    ``group["tasks"]`` for this write only -- it never affects merge/deliverable
    scope elsewhere in ``integrate_one``. `reconcile_unreconciled_tail_evidence`'s
    synthetic per-leaf group sets it: a superseded ancestor's checkbox must
    still get ticked here because the leaf's cumulative branch already carries
    the ancestor's commits (that's the whole point of skipping the ancestor's
    own PR), but merging must still see only the leaf's own single task id in
    ``group["tasks"]`` -- widening that instead would make `integrate_one`'s
    merge loop redundantly re-merge each ancestor's own task branch
    individually. Without this split, every superseded ancestor's checkbox
    goes untouched forever even though its code landed in the leaf's own merge
    (root-caused live: worktrail PR #841, 22 of 25 tasks' checkboxes lost on
    run go-20260829-205653; see docs/specs/research/ for the incident).

    Goes through ``TaskSource.mark_status`` rather than editing frontmatter
    inline so a non-devkit task format (e.g. an OpenSpec ``tasks.md`` checkbox)
    plugs in here without changing integrate.
    """
    # The integration worktree is the source of truth for the spec artifact at
    # this point. Resolve its adapter from the artifact path instead of
    # assuming the legacy devkit layout; OpenSpec stores every task in one
    # `tasks.md`, while devkit stores one file per task.
    spec_path = _spec_path_for(iw, spec_id)
    source = taskformats.task_source_for(spec_path)
    spec_ref = taskformats.spec_ref_for(spec_path)
    changed = []
    for tid in group.get("checkbox_tasks") or group.get("tasks", []):
        # DONE ({"done","completed"}), NOT ALREADY_INTEGRATED ({"completed"}):
        # a task finished in THIS run reaches integrate as "done" — filtering on
        # ALREADY_INTEGRATED made this write a silent no-op on every fresh run
        # (both schedulers), which is why merged runs kept needing manual
        # "sync: mark tasks completed post-orchestrator" doc PRs. Found by the
        # lifecycle harness; the unit tests passed "completed" directly and
        # never exercised the caller's real status values.
        if status.get(tid) not in coordinator.DONE:
            continue
        try:
            if source.mark_status(tid, "completed", spec_ref=spec_ref):
                changed.append(tid)
        except (FileNotFoundError, OSError):
            continue  # task file absent on this branch; nothing to write
    if not changed:
        return
    spec_rel = source.spec_root(spec_ref).relative_to(iw)
    _git(iw, "add", "--", str(spec_rel), check=False)
    if _git(iw, "diff", "--cached", "--quiet", check=False).returncode != 0:
        _git(
            iw,
            "commit",
            "-q",
            "-m",
            f"chore({group['name']}): mark {len(changed)} task(s) completed",
        )


def synthetic_fanout(repo: Path, spec_id: str, tasks: list, base: str) -> None:
    """Fabricate per-task branches with trivial commits (no agents)."""
    for t in [t for t in tasks if t.get("kind", "impl") not in TAIL]:
        branch = f"{spec_id}/{t['id'].lower()}"
        _git(repo, "checkout", "-q", "-B", branch, base)
        for f in t.get("files") or [f"src/{t['id'].lower()}.txt"]:
            fp = Path(repo) / f
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(f"// {t['id']}: {t.get('title', '')}\n")
            _git(repo, "add", f)
        _git(repo, "commit", "-q", "-m", f"feat({t['id']}): synthetic stub")
    _git(repo, "checkout", "-q", base)


def finish(
    repo: Path,
    spec_id: str,
    tasks: list,
    sandbox: str,
    run_id: str,
    base: str,
    cleanup: bool = True,
) -> tuple:
    """Integrate per group -> push to sandbox -> one PR per group -> cleanup."""
    groups = coordinator.plan_groups(tasks)
    _git(repo, "remote", "remove", "sandbox", check=False)
    _git(repo, "remote", "add", "sandbox", f"https://github.com/{sandbox}.git")
    # remote main == this run's base commit, so group PRs show only the group diff
    _git(repo, "push", "-q", "-f", "sandbox", f"{base}:main")

    status = {t["id"]: t.get("status", "done") for t in tasks}
    group_branch: dict = {}
    group_tasks: dict = {}  # group name -> deliverable task ids
    quarantined: dict = {}  # group name -> reason (needs a human)

    for g in groups:
        name = g["name"]
        dep_q = next((d for d in g["depends_on"] if d in quarantined), None)
        if dep_q:  # can't build on a quarantined base
            quarantined[name] = f"depends on quarantined group '{dep_q}'"
            print(f"  SKIP [{name:9}] -- {quarantined[name]}")
            continue
        deliverable, dropped = coordinator.deliverable_subset(g["tasks"], tasks, status)
        if not deliverable:  # nothing shippable -> whole group waits
            quarantined[name] = f"incomplete task(s): {', '.join(dropped)}"
            print(f"  SKIP [{name:9}] -- {quarantined[name]}")
            continue
        if dropped:  # split failed task(s) out; ship the rest
            quarantined[f"{name}/dropped"] = (
                f"split out of {name}: {', '.join(dropped)}"
            )
            print(
                f"  SPLIT [{name:9}] -- shipping {', '.join(deliverable)}; "
                f"quarantined {', '.join(dropped)}"
            )
        group_tasks[name] = deliverable
        gb = f"{run_id}/{name}"
        start = base if not g["depends_on"] else group_branch[g["depends_on"][0]]
        _git(repo, "checkout", "-q", "-B", gb, start)
        conflict = None
        for tid in deliverable:  # catch worker scope-drift collisions
            m = _git(
                repo, "merge", "--no-edit", f"{spec_id}/{tid.lower()}", check=False
            )
            if m.returncode != 0:
                _git(repo, "merge", "--abort", check=False)
                conflict = tid
                break
        if conflict:
            quarantined[name] = f"merge conflict integrating {conflict}"
            print(f"  SKIP [{name:9}] -- {quarantined[name]}")
            continue
        group_branch[name] = gb
        _git(repo, "push", "-q", "sandbox", f"{gb}:{gb}")

    prs = []
    for g in groups:
        name = g["name"]
        if name not in group_branch:  # quarantined -> no PR
            continue
        gb = group_branch[name]
        target = (
            "main"
            if not g["depends_on"]
            else group_branch.get(g["depends_on"][0], "main")
        )
        # Sandbox validation PRs go through the same shared open/update step
        # as production group PRs (no labels: the sandbox repo is policy-exempt).
        outcome = land_pr.open_or_update_pull_request(
            repo,
            target,
            gb,
            f"[{run_id}] {name}: {', '.join(group_tasks[name])}",
            (
                f"Group **{name}** | reqs: {', '.join(g['reqs']) or '-'} "
                f"| base: `{target}`\n\nparallel-orchestrator {run_id}."
            ),
            risk="",
            labels=[],
            route="",
            runner=subprocess.run,
            base_slug=sandbox,
        )
        out = outcome.get("pr_url") or outcome.get("detail") or "(no output)"
        prs.append((name, target, out))
        print(f"  PR [{name:9}] base={target:18} -> {out}")

    if quarantined:
        print("QUARANTINED groups (need human review):")
        for n, reason in quarantined.items():
            print(f"  - {n}: {reason}")

    if cleanup:
        print("cleanup: closing PRs + deleting remote branches ...")
        for g in reversed(groups):
            gb = group_branch.get(g["name"])
            if gb:
                subprocess.run(
                    ["gh", "pr", "close", "--repo", sandbox, gb, "--delete-branch"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
    return prs, group_branch, quarantined


def _write_group_journal(
    journal_path: str | None,
    name: str,
    pr_url: str,
    head_branch: str,
    state: str,
    quarantine_reason: str = "",
    quarantine_detail: str = "",
) -> None:
    """Atomically write one group's integrate record into the journal.

    quarantine_reason: one of the QUARANTINE_* categories, recorded only when
    non-empty (i.e. state == "QUARANTINED"). Rebuilding the record fresh each
    call means a group that later transitions out of QUARANTINED drops any
    stale reason automatically.

    quarantine_detail: optional free-text detail (e.g. the exception repr from
    an unhandled `integrate_one_fn` failure), recorded only when non-empty.
    Explicit quarantine paths already describe themselves via `quarantine_reason`
    categories; this exists so a quarantine caused by an unanticipated exception
    is not reduced to a bare category with the actual failure lost to an
    in-memory dict and unpersisted stdout (see
    docs/specs/research/base-integration-group-worktree-add-quarantine.md).
    """
    if not journal_path:
        return
    try:
        journal_file = Path(journal_path)
        journal: dict = {}
        if journal_file.exists():
            journal = json.loads(journal_file.read_text())
        if "groups" not in journal:
            journal["groups"] = {}
        record = {"pr_url": pr_url, "head_branch": head_branch, "state": state}
        if quarantine_reason:
            record["quarantine_reason"] = quarantine_reason
        if quarantine_detail:
            record["quarantine_detail"] = quarantine_detail
        journal["groups"][name] = record
        progress.atomic_write_text(
            journal_file, json.dumps(journal, indent=2, sort_keys=True) + "\n"
        )
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: Failed to write journal for group {name}: {e}")


# Why integrate_complete can be True while tail-kind tasks remain unrun. Recorded
# verbatim in the journal so a cold `continue` reads intent in one shot instead of
# re-deriving it from the absence of tail entries (see _pending_tail_task_ids).
PENDING_TAIL_REASON = (
    "tail-kind tasks (e2e/cleanup) are held out of the parallel fan-out by design and "
    "run after the group PRs merge; integrate_complete reflects the impl groups only"
)


def _pending_tail_task_ids(tasks: list | None) -> list:
    """Task ids held out by the fan-out and not yet terminal.

    This includes tail-kind tasks (e2e/cleanup) plus pending non-tail tasks whose
    only unmet deps are tail-kind tasks. Those tasks cannot be dispatched during
    the parallel fan-out, so the dashboard should surface them with the tail work.
    """
    return coordinator.tail_held_out_task_ids(tasks or [])


def _mark_integrate_complete_if_terminal(
    journal_path: str | None, groups: list, tasks: list | None = None
) -> bool:
    """Set integrate_complete only when every planned group has terminal state.

    When `tasks` is supplied and the impl groups are complete, also records the
    tail-kind tasks (e2e/cleanup) the fan-out held out -- as `pending_tail_tasks`
    (the ids) plus `pending_tail_reason` (why integrate completed with them
    outstanding). This makes "done" honest: a resumed run / `go` dashboard reads
    the outstanding tail work directly instead of diffing journal entries against
    tasks.md. Fields are cleared when no tail work remains (idempotent on resume).
    """
    if not journal_path:
        return False
    try:
        journal_file = Path(journal_path)
        journal: dict = {}
        if journal_file.exists():
            journal = json.loads(journal_file.read_text())
        records = journal.get("groups", {})
        expected = [g["name"] for g in groups]
        complete = bool(expected) and all(
            records.get(name, {}).get("state") in TERMINAL_GROUP_STATES
            for name in expected
        )
        if complete:
            journal["integrate_complete"] = True
            tail_ids = _pending_tail_task_ids(tasks)
            if tail_ids:
                journal["pending_tail_tasks"] = tail_ids
                journal["pending_tail_reason"] = PENDING_TAIL_REASON
            else:
                journal.pop("pending_tail_tasks", None)
                journal.pop("pending_tail_reason", None)
            progress.atomic_write_text(
                journal_file, json.dumps(journal, indent=2, sort_keys=True) + "\n"
            )
        return complete
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: Failed to finalize integrate journal: {e}")
        return False


def detect_unreconciled_evidence(
    repo: Path,
    remote: str | None,
    base: str | None,
    spec_id: str,
    wt_base: Path,
    tasks: list,
) -> list:
    """Flag any DONE task whose own worktree branch carries commits that never
    made it onto the base branch -- the delivery-ledger invariant: *every task
    the run reports DONE must be provably an ancestor of the base branch.*

    Originally this covered tail-kind (e2e/cleanup) tasks only. Tail tasks are
    held out of the parallel fan-out's group/PR machinery by design (see
    PENDING_TAIL_REASON) and each runs in its own stacked per-task worktree
    (`live.py`'s `ensure_wt`/`_dispatch_pending_tail`); nothing merges, pushes,
    or opens a PR for that worktree afterward, so a spawned worker's real commit
    there sits on a throwaway branch that a later worktree-cleanup pass deletes
    with zero trace -- while the task itself still reports DONE and the run
    claims full completion (reproduced 2026-08-12: a fixture-backed dry-run
    evidence commit sat on an unpushed, unmerged task branch after a 12/12-done
    run).

    Impl tasks turned out to need exactly the same check. They *do* go through
    the group/PR machinery, but can still be dropped on the way: in run
    full-1786812908, task 1.3 was reviewed-PASSED and journal-done, yet
    `deliverable_subset()` excluded it and PR #419 squash-merged as
    "base: 1.1, 1.2", silently missing 1.3's entire `no_stub_markers` check
    type. Downstream tasks then built against code that was never shipped, and
    the only signal was a human hand-running the suite against origin/main
    (brief 20260815-115257). Notably this detector fired correctly for tail
    task 3.3 in that same run -- it simply never looked at 1.3.

    So the kind filter is gone: any task in `coordinator.DONE` is subject to the
    invariant, regardless of kind. Tasks still in flight are not (they have no
    delivery obligation yet).

    Detection only -- this never merges, pushes, or deletes anything. A task
    with an empty `files:` scope that genuinely made no commits (HEAD never
    moved past its stacked-base) is not flagged; only one whose HEAD is not
    an ancestor of `<remote>/<base>` is.
    """
    if not remote or not base:
        return []
    findings: list = []
    remote_base_ref = f"{remote}/{base}"
    for task in tasks:
        if task.get("status") not in coordinator.DONE:
            continue
        wt = worktree.worktree_path(wt_base, spec_id, task["id"])
        if not wt.is_dir():
            continue
        head = _git(wt, "rev-parse", "HEAD", check=False).stdout.strip()
        if not head:
            continue
        if not live._is_ancestor(wt, head, remote_base_ref):
            findings.append(
                {"task": task["id"], "worktree": str(wt), "head_sha": head[:8]}
            )
    return findings


# Pre-widening name. Kept so out-of-tree callers and existing `patch.object(
# integrate, "detect_unreconciled_tail_evidence", ...)` targets keep resolving.
detect_unreconciled_tail_evidence = detect_unreconciled_evidence


def detect_checkbox_status_divergence(
    repo: Path,
    remote: str | None,
    base: str | None,
    spec_id: str,
    tasks: list,
    git_lock: threading.Lock | None = None,
) -> list:
    """Flag any task this run's in-memory record calls DONE whose task-source
    artifact (a devkit `TASK-*.md` `status:` field, or an OpenSpec/speckit
    `tasks.md` checkbox) does not show it done on `<remote>/<base>` right now --
    the conservation invariant: *every task this run believes it delivered must
    be provably reflected in the artifact that tracks completion, on the branch
    that artifact actually lives on.*

    This generalizes two incidents each fixed one-off before this check existed:
    - PR #414: `integrate_one`'s dependency-branch-gone fallback reconciled a
      stale reconstructed start point against the live base with an
      unconditioned `-X ours` merge, silently reverting a *different* group's
      already-landed `tasks.md` checkboxes (see
      `docs/specs/research/integrate-one-dep-branch-gone-fallback-root-cause.md`).
    - PR #847: a synthetic tail-reconciliation group's `_write_group_task_status`
      call was scoped to only the leaf task id, so every superseded ancestor's
      checkbox was ticked nowhere at all.

    Both were only caught by a human manually diffing `origin/<base>` against
    the spec artifact after the fact. This check re-reads the artifact from a
    disposable, detached checkout of `<remote>/<base>` -- the same source of
    truth a human diff would use -- via the format-agnostic
    `taskformats.load_spec`, instead of trusting any bookkeeping this run
    performed along the way.

    Detection only -- this never writes, merges, or pushes anything. Best
    effort: a `git worktree add`/fetch failure or an unreadable/missing
    artifact on base returns no findings rather than raising, since an infra
    hiccup here must never fail an otherwise-complete run.
    """
    if not remote or not base:
        return []
    done_ids = sorted({t["id"] for t in tasks if t.get("status") in coordinator.DONE})
    if not done_ids:
        return []
    repo = Path(repo)
    _git(repo, "fetch", "-q", remote, base, check=False)
    remote_base_ref = f"{remote}/{base}"
    lock = git_lock if git_lock is not None else contextlib.nullcontext()
    wt = (
        repo.parent
        / f"{repo.name}-checkbox-check"
        / f"{base.replace('/', '-')}-{uuid.uuid4().hex[:8]}"
    )
    with lock:
        _git(repo, "worktree", "prune", check=False)
        r = _git(
            repo,
            "worktree",
            "add",
            "-f",
            "--detach",
            str(wt),
            remote_base_ref,
            check=False,
        )
    if r.returncode != 0:
        return []
    try:
        try:
            _, base_tasks = taskformats.load_spec(str(_spec_path_for(wt, spec_id)))
        except Exception:  # noqa: BLE001 -- best-effort; an unreadable/missing artifact on base must never fail the run
            return []
        base_status = {t["id"]: t.get("status") for t in base_tasks}
        findings = []
        for tid in done_ids:
            status_on_base = base_status.get(tid)
            if status_on_base not in coordinator.DONE:
                findings.append(
                    {"task": tid, "base_status": status_on_base or "missing"}
                )
        return findings
    finally:
        with lock:
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
            _rmdir_if_empty(wt.parent)


def _record_checkbox_status_divergence(
    journal_path: str | None, findings: list
) -> None:
    """Persist `detect_checkbox_status_divergence`'s findings into the run
    journal as `checkbox_status_divergence`, mirroring
    `_record_unreconciled_tail_evidence` -- `journal_selfcheck.check_repo()`
    reads this field into a `checkbox-status-divergence` finding, which the
    `go` dashboard's existing "Stranded runs" section renders generically by
    kind (no dashboard change needed). Cleared when there is nothing to
    report (idempotent).
    """
    if not journal_path:
        return
    try:
        journal_file = Path(journal_path)
        journal: dict = {}
        if journal_file.exists():
            journal = json.loads(journal_file.read_text())
        if findings:
            journal["checkbox_status_divergence"] = findings
        else:
            journal.pop("checkbox_status_divergence", None)
        progress.atomic_write_text(
            journal_file, json.dumps(journal, indent=2, sort_keys=True) + "\n"
        )
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: Failed to record checkbox status divergence: {e}")


CHECKBOX_SYNC_GROUP = "checkbox-sync"


def sync_checkbox_status(
    repo: Path,
    remote: str | None,
    base: str | None,
    spec_id: str,
    tasks: list,
    run_id: str,
    journal_path: str | None = None,
    *,
    route: str | None = None,
    gates: str = "",
    make_verifier: Callable[[], verify.Verifier] | None = None,
    git_lock: threading.Lock | None = None,
) -> dict | None:
    """Land the checkbox flips `detect_checkbox_status_divergence` would
    otherwise only report, so the run's own closeout leaves the task artifact
    consistent on base.

    Tail tasks (e2e/cleanup/docs kinds) routinely complete with zero commits --
    an e2e task that only runs the suite has nothing to ship -- so no tail PR
    ever carries their `tasks.md` checkbox, and every such run ended in
    `checkbox_status_divergence` plus a manual sync PR (worktrail PR #982
    existed only to tick 2.1 and archive). This step opens that PR itself: a
    disposable worktree on `<remote>/<base>`, the same `_write_group_task_status`
    write the group PRs use, `openspec archive -y` once every task is checked,
    then the shared `land_pr.open_or_update_pull_request` step (labels computed
    there from `risk="low"` + this run's gates/route -- a docs-only diff) and
    the same verify/merge path the tail-reconciliation PRs take.

    Returns None when nothing diverged (or nothing could be written); otherwise
    `{"tasks", "branch", "pr_url", "archived", "state", "detail"}` with `state`
    one of `MERGED`/`OPEN`/`QUARANTINED`, mirrored into the journal's
    `groups["checkbox-sync"]` record like any other group.
    """
    findings = detect_checkbox_status_divergence(
        repo, remote, base, spec_id, tasks, git_lock=git_lock
    )
    if not findings or not remote or not base:
        return None
    task_ids = sorted(f["task"] for f in findings)
    repo = Path(repo)
    branch = f"{run_id}/{CHECKBOX_SYNC_GROUP}"
    remote_base_ref = f"{remote}/{base}"
    lock = git_lock if git_lock is not None else contextlib.nullcontext()
    wt = (
        repo.parent
        / f"{repo.name}-{CHECKBOX_SYNC_GROUP}"
        / f"{run_id}-{uuid.uuid4().hex[:8]}"
    )
    with lock:
        _git(repo, "worktree", "prune", check=False)
        r = _git(
            repo,
            "worktree",
            "add",
            "-f",
            "-B",
            branch,
            str(wt),
            remote_base_ref,
            check=False,
        )
    if r.returncode != 0:
        return None
    result: dict = {
        "tasks": task_ids,
        "branch": branch,
        "pr_url": "",
        "archived": False,
        "state": "",
        "detail": "",
    }
    try:
        status = {t["id"]: t.get("status") for t in tasks}
        _write_group_task_status(
            wt, spec_id, {"name": CHECKBOX_SYNC_GROUP, "tasks": task_ids}, status
        )
        spec_path = _spec_path_for(wt, spec_id)
        if (
            spec_path.parent.name == "changes"
            and spec_path.parent.parent.name == "openspec"
        ):
            try:
                _, now_tasks = taskformats.load_spec(str(spec_path))
            except Exception:  # noqa: BLE001 -- unreadable artifact: skip archive, keep the flips
                now_tasks = []
            if now_tasks and all(
                t.get("status") in coordinator.DONE for t in now_tasks
            ):
                a = subprocess.run(
                    ["openspec", "archive", "-y", spec_id, "--json"],
                    cwd=wt,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                if a.returncode == 0:
                    _git(wt, "add", "-A", check=False)
                    if (
                        _git(wt, "diff", "--cached", "--quiet", check=False).returncode
                        != 0
                    ):
                        _git(
                            wt,
                            "commit",
                            "-q",
                            "-m",
                            f"chore({spec_id}): archive completed change",
                        )
                    result["archived"] = True
        if (
            _git(wt, "rev-parse", "HEAD").stdout.strip()
            == _git(wt, "rev-parse", remote_base_ref).stdout.strip()
        ):
            return None  # nothing was written after all
        push = _git(wt, "push", "-u", remote, f"HEAD:{branch}", check=False)
        if push.returncode != 0:
            result.update(
                state="QUARANTINED", detail=f"push failed: {push.stderr.strip()[:300]}"
            )
            _write_group_journal(
                journal_path,
                CHECKBOX_SYNC_GROUP,
                "",
                branch,
                "QUARANTINED",
                QUARANTINE_INTEGRATION_ERROR,
            )
            return result
        remote_url = _git(repo, "remote", "get-url", remote).stdout.strip()
        gh_repo = (
            remote_url.removesuffix(".git").split("github.com", 1)[-1].lstrip(":/")
            if "github.com" in remote_url
            else None
        )
        outcome = land_pr.open_or_update_pull_request(
            wt,
            base,
            branch,
            f"[{run_id}] {CHECKBOX_SYNC_GROUP}: {', '.join(task_ids)}",
            (
                f"Marks {', '.join(f'`{t}`' for t in task_ids)} completed in the task "
                f"artifact{' and archives the change' if result['archived'] else ''} -- "
                f"these tail task(s) completed with no commits of their own, so no other "
                f"PR carried their checkbox.\n\nparallel-orchestrator {run_id}."
            ),
            risk="low",
            labels=None,
            route=route or "",
            gates=[g for g in gates.split(",") if g] if gates else [],
            runner=subprocess.run,
            base_slug=gh_repo,
        )
        if outcome.get("refused_step"):
            result.update(state="QUARANTINED", detail=str(outcome.get("detail") or ""))
            _write_group_journal(
                journal_path,
                CHECKBOX_SYNC_GROUP,
                "",
                branch,
                "QUARANTINED",
                QUARANTINE_INTEGRATION_ERROR,
            )
            return result
        result["pr_url"] = outcome["pr_url"]
        _write_group_journal(
            journal_path, CHECKBOX_SYNC_GROUP, outcome["pr_url"], branch, "OPEN"
        )
        print(f"  PR [{CHECKBOX_SYNC_GROUP:9}] base={base:18} -> {outcome['pr_url']}")
        verifier = (
            make_verifier()
            if make_verifier is not None
            else _default_tail_verifier(repo, remote, base, spec_id)
        )
        merged: list = []
        quarantined: dict = {}
        verifier.verify_one(
            {
                "name": CHECKBOX_SYNC_GROUP,
                "tasks": task_ids,
                "depends_on": [],
                "reqs": [],
            },
            branch,
            None,
            merged,
            quarantined,
            threading.Lock(),
            armed={},
        )
        if CHECKBOX_SYNC_GROUP in merged:
            result["state"] = "MERGED"
            _write_group_journal(
                journal_path, CHECKBOX_SYNC_GROUP, outcome["pr_url"], branch, "MERGED"
            )
        elif CHECKBOX_SYNC_GROUP in quarantined:
            result.update(
                state="QUARANTINED", detail=str(quarantined[CHECKBOX_SYNC_GROUP])
            )
            _write_group_journal(
                journal_path,
                CHECKBOX_SYNC_GROUP,
                outcome["pr_url"],
                branch,
                "QUARANTINED",
                QUARANTINE_INTEGRATION_ERROR,
            )
        else:
            result["state"] = "OPEN"
        return result
    finally:
        with lock:
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
            _rmdir_if_empty(wt.parent)


def _record_unreconciled_tail_evidence(
    journal_path: str | None, findings: list
) -> None:
    """Persist `detect_unreconciled_tail_evidence`'s findings into the run
    journal as `unreconciled_tail_evidence`, mirroring how `pending_tail_tasks`
    is recorded -- `journal_selfcheck.check_repo()` reads this field into a
    `unreconciled-tail-evidence` finding, which the `go` dashboard's existing
    "Stranded runs" section already renders generically by kind (no dashboard
    change needed). Cleared when there is nothing to report (idempotent).
    """
    if not journal_path:
        return
    try:
        journal_file = Path(journal_path)
        journal: dict = {}
        if journal_file.exists():
            journal = json.loads(journal_file.read_text())
        if findings:
            journal["unreconciled_tail_evidence"] = findings
        else:
            journal.pop("unreconciled_tail_evidence", None)
        progress.atomic_write_text(
            journal_file, json.dumps(journal, indent=2, sort_keys=True) + "\n"
        )
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: Failed to record unreconciled tail evidence: {e}")


SMOKE_TIMEOUT_DEFAULT = int(os.environ.get("ORCH_SMOKE_TIMEOUT", "1800"))


def _run_integration_smoke(
    iw: Path, name: str, smoke_cmd: str, retries: int = 0
) -> tuple:
    """Run the policy smoke command in a group's integration worktree.

    Returns (ok, detail). `ok` is True on exit 0; on failure `detail` carries a
    short tail of stderr/stdout for the quarantine reason. A timeout or spawn
    error counts as failure (fail-closed: never open a PR on an unverified merge)
    and is never retried.

    retries: extra attempts allowed after a non-zero exit (policy
    `integrate_smoke_retries`, default 0). The same command re-runs in the same
    worktree. On exhaustion the last attempt's `exit N: <tail>` is returned. On
    a pass after the first attempt, `detail` is
    `attempt K of N; attempt 1: <first attempt's detail>` rather than "ok", so
    the caller can log and record the flake.
    """
    attempts = retries + 1
    first_detail = ""
    for attempt in range(1, attempts + 1):
        label = f" (attempt {attempt} of {attempts})" if attempts > 1 else ""
        print(f"  SMOKE [{name:9}] running integrated test{label}: {smoke_cmd}")
        try:
            r = subprocess.run(
                smoke_cmd,
                check=False,
                shell=True,
                cwd=str(iw),
                capture_output=True,
                text=True,
                timeout=SMOKE_TIMEOUT_DEFAULT,
            )
        except subprocess.TimeoutExpired:
            return False, f"timed out after {SMOKE_TIMEOUT_DEFAULT}s"
        except OSError as e:
            return False, f"could not run smoke command: {e}"
        if r.returncode == 0:
            if attempt == 1:
                return True, "ok"
            return True, f"attempt {attempt} of {attempts}; attempt 1: {first_detail}"
        tail = ((r.stderr or "") + (r.stdout or "")).strip()[-300:]
        detail = f"exit {r.returncode}: {tail}"
        if attempt == 1:
            first_detail = detail
    return False, detail


def _record_smoke_flake(journal_path: str | None, name: str, detail: str) -> None:
    """Persist a pass-after-retry smoke result under `smoke_flakes[<group>]` in
    the run journal, so a repeated entry for the same suite across runs is
    visible as a flake to fix rather than a reason to raise the retry count.
    Direct atomic write, mirroring `_record_unreconciled_tail_evidence`.
    """
    if not journal_path:
        return
    try:
        journal_file = Path(journal_path)
        journal: dict = {}
        if journal_file.exists():
            journal = json.loads(journal_file.read_text())
        journal.setdefault("smoke_flakes", {})[name] = detail
        progress.atomic_write_text(
            journal_file, json.dumps(journal, indent=2, sort_keys=True) + "\n"
        )
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: Failed to record smoke flake evidence: {e}")


DRIFT_GATE_TIMEOUT_DEFAULT = int(os.environ.get("ORCH_DRIFT_GATE_TIMEOUT", "300"))


def _run_drift_gate(iw: Path, name: str) -> tuple:
    """Run the deterministic pre-PR drift checks against a group's integrated tree.

    Returns (ok, detail), mirroring `_run_integration_smoke`'s contract.

    `--repo` is the group's integration worktree `iw`, never the canonical
    checkout. Three of the four checks are diff-scoped through
    `pre_pr_gate.changed_paths()`, which runs `git merge-base HEAD <base>` and
    `git diff --name-only` with `cwd` set to `--repo`; pointing this at the
    canonical repo (whose HEAD is the base branch) would yield an empty diff and
    silently pass every check. (Label resolution, by contrast, lives in
    `land_pr.open_or_update_pull_request` and reads no diff.)

    Fail-closed like the smoke gate: an unresolvable gate script, a timeout, or a
    spawn error all return failure rather than letting an unchecked group open a PR.
    """
    gate_script = _resolve_pre_pr_gate()
    if gate_script is None:
        return False, "could not resolve worktrail-pre-pr-gate"
    print(f"  DRIFT [{name:9}] running pre-PR drift checks against integrated tree")
    try:
        r = subprocess.run(
            [sys.executable, str(gate_script), "--repo", str(iw), "--checks-only"],
            check=False,
            capture_output=True,
            text=True,
            timeout=DRIFT_GATE_TIMEOUT_DEFAULT,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {DRIFT_GATE_TIMEOUT_DEFAULT}s"
    except OSError as e:
        return False, f"could not run drift gate: {e}"
    if r.returncode == 0:
        return True, "ok"
    tail = ((r.stderr or "") + (r.stdout or "")).strip()[-300:]
    return False, f"exit {r.returncode}: {tail}"


# Conflicted files we auto-resolve at assembly time without a worker: package
# `__init__.py` markers that two task branches each ADDED independently (add/add).
# Every task that creates a new package adds the same `pkg/__init__.py`, so this is a
# recurring quarantine cause; their contents (docstring / imports / `__all__`) union
# cleanly and must all survive. Scope is deliberately narrow -- basename match AND
# add/add only -- so a real modify/modify code conflict is never silently unioned.
AUTO_RESOLVE_BASENAMES = {"__init__.py"}


def _union_init(ours: str, theirs: str) -> str:
    """Content-preserving union of two independently ADDED package-init files.

    Identical sides collapse to one copy; otherwise both sides are kept (ours then
    theirs, newline-separated) so every symbol survives. The resulting PR still runs
    CI, which is the backstop if the union is not import-clean -- strictly better than
    today's hard quarantine + manual hand-consolidation.
    """
    if ours == theirs:
        return ours
    if not ours.strip():
        return theirs
    if not theirs.strip():
        return ours
    sep = "" if ours.endswith("\n") else "\n"
    return ours + sep + theirs


def _auto_resolve_addadd_inits(iw: Path) -> bool:
    """Resolve an in-progress conflicted merge IFF every conflicted path is an
    add/add (`AA`) on a whitelisted package-init file, by union-merging the two
    added blobs and committing.

    Returns True only when the merge is fully resolved and committed. Returns False
    (leaving the conflict state intact) when there is nothing to resolve or any
    conflicted path is off-pattern, so the caller falls back to a resolve worker or
    quarantine unchanged.
    """
    porcelain = _git(iw, "status", "--porcelain", check=False).stdout
    conflicted = []
    for line in porcelain.splitlines():
        xy, path = line[:2], line[3:].strip()
        if "U" in xy or xy in {"AA", "DD"}:  # any unmerged / add-add / del-del state
            if path.startswith('"'):  # quoted (space/unicode) path -> safe fallback
                return False
            conflicted.append((xy, path))
    if not conflicted:
        return False
    # Every conflicted path must be an add/add on a whitelisted init file, else bail.
    for xy, path in conflicted:
        if xy != "AA" or os.path.basename(path) not in AUTO_RESOLVE_BASENAMES:
            return False
    for _, path in conflicted:
        ours = _git(iw, "show", f":2:{path}", check=False).stdout
        theirs = _git(iw, "show", f":3:{path}", check=False).stdout
        (iw / path).write_text(_union_init(ours, theirs))
        _git(iw, "add", "--", path)
    _git(iw, "commit", "--no-edit", check=False)
    return True


def _assembly_resolve_salvage(iw: Path, conflicted_files: list) -> bool:
    """Bounded git-state salvage for an unparseable resolve report-back.

    A resolve worker that actually finished leaves the integration worktree
    with the merge concluded (no MERGE_HEAD), a clean tree, and no conflict
    markers left in the files that were conflicted. When all three hold, the
    resolution is real even though the report-back could not be parsed -- the
    same graceful degradation implement/fix get from their git-commit salvage
    path. Unlike review/cleanup (whose verdicts cannot be inferred from git
    state), a concluded conflict-free merge IS the outcome being reported.
    """
    if (
        _git(iw, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode
        == 0
    ):
        return False  # merge still in progress
    if _git(iw, "status", "--porcelain", check=False).stdout.strip():
        return False  # dirty tree
    for f in conflicted_files:
        p = Path(iw) / f
        if p.is_file() and "<<<<<<<" in p.read_text(errors="replace"):
            return False
    return True


def _attempt_assembly_resolve(
    iw: Path,
    name: str,
    tid: str,
    spec_id: str,
    g: dict,
    spawn_fn,
) -> bool:
    """Dispatch a resolve worker to fix an assembly-time merge conflict.

    Called when `git merge --no-edit <task-branch>` returns non-zero inside the
    integration worktree.  The merge state (conflict markers) is still in place
    when this function is entered.  Returns True if the worker resolved and
    committed the merge; False otherwise.  On False the merge is left aborted so
    the caller can immediately quarantine.
    """
    task_branch = f"{spec_id}/{tid.lower()}"
    conflicted_files = [
        ln.strip()
        for ln in _git(
            iw, "diff", "--name-only", "--diff-filter=U", check=False
        ).stdout.splitlines()
        if ln.strip()
    ]
    prompt = dispatch.build_group_prompt(
        dispatch.ROLE_ASSEMBLY_RESOLVE,
        g,
        {
            "spec_id": spec_id,
            "group_branch": name,
            "worktree_path": str(iw),
            "conflicting_branch": task_branch,
            "base_branch": "",
            "remote": "",
        },
    )
    for strike in range(ASSEMBLY_RESOLVE_STRIKES):
        print(
            f"  RESOLVE [{name:9}] merge conflict on {task_branch} "
            f"-- spawning resolve worker (strike {strike + 1}/{ASSEMBLY_RESOLVE_STRIKES})"
        )
        parsed_failure = False
        try:
            raw = spawn_fn(prompt, iw)
            rep = dispatch.parse_report_back(raw)
            if rep.get("status") == "success":
                return True
            parsed_failure = True  # worker explicitly reported failure; trust it
        except Exception as exc:  # noqa: BLE001
            print(f"  RESOLVE [{name:9}] worker error: {exc!r}")
        if not parsed_failure and _assembly_resolve_salvage(iw, conflicted_files):
            print(
                f"  RESOLVE [{name:9}] salvaged from git state (merge concluded, "
                f"clean tree, no conflict markers; report-back unparseable)"
            )
            return True
        # Worker failed; abort the conflicted merge so subsequent re-attempts or the
        # outer quarantine path start from a clean tree.
        _git(iw, "merge", "--abort", check=False)
        if strike < ASSEMBLY_RESOLVE_STRIKES - 1:
            # Re-issue the conflicting merge to restore conflict state for the next strike.
            m = _git(iw, "merge", "--no-edit", task_branch, check=False)
            if m.returncode == 0:
                return True  # Merged cleanly on the retry (unlikely but safe)
    return False


def integrate_one(
    g: dict,
    repo: Path,
    spec_id: str,
    tasks: list,
    remote: str,
    run_id: str,
    base: str,
    journal_path: str | None,
    status: dict,
    group_branch: dict,
    quarantined: dict,
    _record_group=None,
    git_lock=None,
    strip_spec_folder: bool = False,
    smoke_cmd: str | None = None,
    assembly_resolve_spawn=None,
    pr_labels: list[str] | None = None,
    route: str | None = None,
    gates: str = "",
    policy: dict | None = None,
    smoke_retries: int = 0,
) -> tuple | None:
    """Integrate exactly one group and record its result in the journal.

    Computes the deliverable subset for the named group, creates or reuses its
    stacked group branch, pushes, and opens or reuses its PR. Writes the group's
    per-group record (pr_url, head_branch, state) to the journal atomically.

    Returns a (name, target, pr_url) tuple when the group receives a PR, or None
    when the group is quarantined or already merged.

    Modifies group_branch and quarantined in-place; callers rely on these for
    dependent-group stacking and dep-on-quarantined cascade.

    Reconcile-safe: skips a MERGED group, reuses an existing OPEN PR (including
    operator-PR discovery), reuses an existing remote branch, and creates only
    what is missing.

    _record_group: optional callable(name, pr_url, head_branch, state, quarantine_reason="")
    injected by the pipeline scheduler so every group journal write is serialized under
    state_lock and merged with the in-memory entries list (AC-015). When None, falls
    back to _write_group_journal (sequential/non-pipeline path).

    smoke_cmd: optional shell command (from worktrail-go-policy.yaml's integrate_smoke_cmd) run
    in the freshly-merged integration worktree -- where the group's task branches first
    coexist -- BEFORE pushing/opening the PR. A non-zero exit quarantines the group
    instead of opening a red-CI PR, catching cross-task drift a CI round-trip earlier.
    None = skip. Only runs when the branch is freshly built (not on a remote-branch reuse).
    smoke_retries (policy integrate_smoke_retries, default 0): extra attempts
    after a non-zero exit before quarantining; timeouts/spawn errors are never
    retried. A pass after retry still pushes and opens the PR, but is logged as
    `FLAKY [<group>] smoke passed on attempt K of N; attempt 1: <detail>` and
    recorded under the journal's `smoke_flakes[<group>]` as flake evidence.
    pr_labels: seed labels resolved by the GO pre-PR gate. Only the seed's
    go:risk-* label is used, as the risk from which
    `land_pr.open_or_update_pull_request` recomputes the labels immediately
    before each new group PR creation, so every fresh PR reflects the current
    policy and required-check state. Existing OPEN/MERGED PRs keep their
    original labels (deterministic). Pass None to skip label handling.
    route, gates: the classified route letter and comma-joined gates for
    this run, forwarded to that label computation so require_human_routes
    (and any gate-driven eligibility check) reaches orchestrator-created group
    PRs the same way it reaches one-off PRs. Omit when unknown.
    policy: worktrail-go-policy.yaml's parsed dict, forwarded to
    `addons.runner.run_addons` so a freshly-built group branch gets its
    configured add-ons' output staged and committed before the drift/smoke
    gates and the push. None (or a policy with no `add_ons` key) runs zero
    add-ons -- the zero-behavior-change default for an unconfigured repo.
    """
    name = g["name"]

    def _ensure_pr_ready(pr_data: dict) -> bool:
        """Convert a reused draft PR before it enters the CI/auto-merge path.

        Worktrail-created PRs are ready by construction (the create command does
        not pass ``--draft``), but a resumed run can encounter a draft created by
        another publisher.  Treat that state explicitly: GitHub's auto-merge
        automation commonly skips draft PRs, so silently recording it as OPEN can
        strand the run indefinitely.
        """
        if not pr_data.get("isDraft"):
            return True
        pr_ref = str(pr_data.get("number") or pr_data.get("url") or "")
        if not pr_ref:
            print(f"  SKIP [{name:9}] -- draft PR has no resolvable number or URL")
            return False
        ready_cmd = ["gh", "pr", "ready", pr_ref]
        ready = _run_gh_with_retry(ready_cmd, repo)
        if ready.returncode != 0:
            detail = (ready.stderr or ready.stdout or "unable to mark PR ready").strip()
            print(f"  SKIP [{name:9}] -- could not mark draft PR ready: {detail[:240]}")
            return False
        print(f"  READY [{name:9}] draft PR {pr_ref} converted to ready-for-review")
        return True

    def _do_journal(
        nm: str, pu: str, hb: str, st: str, quarantine_reason: str = ""
    ) -> None:
        if _record_group is not None:
            _record_group(nm, pu, hb, st, quarantine_reason)
        else:
            _write_group_journal(journal_path, nm, pu, hb, st, quarantine_reason)

    # Dep-on-quarantined cascade
    dep_q = next((d for d in g["depends_on"] if d in quarantined), None)
    if dep_q:
        quarantined[name] = f"depends on quarantined group '{dep_q}'"
        print(f"  SKIP [{name:9}] -- {quarantined[name]}")
        _do_journal(
            name,
            "",
            f"{run_id}/{name}",
            "QUARANTINED",
            QUARANTINE_DEPENDENCY_QUARANTINED,
        )
        return None

    # Deliverable subset
    deliverable, dropped = coordinator.deliverable_subset(g["tasks"], tasks, status)
    if not deliverable:
        # If every task in the group is already integrated (completed from a prior run),
        # the group's work is already on the base branch — treat it as implicitly merged
        # so dependent groups can target the base branch directly (no quarantine cascade).
        if all(status.get(tid) in coordinator.ALREADY_INTEGRATED for tid in g["tasks"]):
            gb_implicit = f"{run_id}/{name}"
            print(f"  MERGED [{name:9}] (all tasks already integrated from prior run)")
            _do_journal(name, "", gb_implicit, "MERGED")
            group_branch[name] = gb_implicit
            return None
        quarantined[name] = f"incomplete task(s): {', '.join(dropped)}"
        print(f"  SKIP [{name:9}] -- {quarantined[name]}")
        _do_journal(
            name, "", f"{run_id}/{name}", "QUARANTINED", QUARANTINE_TASK_FAILURE
        )
        return None
    if dropped:
        quarantined[f"{name}/dropped"] = f"split out of {name}: {', '.join(dropped)}"
        print(
            f"  SPLIT [{name:9}] -- shipping {', '.join(deliverable)}; "
            f"quarantined {', '.join(dropped)}"
        )
        _do_journal(
            f"{name}/dropped",
            "",
            f"{run_id}/{name}/dropped",
            "QUARANTINED",
            QUARANTINE_TASK_FAILURE,
        )

    gb = f"{run_id}/{name}"
    target = base if not g["depends_on"] else group_branch.get(g["depends_on"][0], base)
    # PR base ref — must always be a real branch (GitHub rejects a commit SHA as a PR
    # base). `target` is the worktree start-ref and may be reassigned to a commit in the
    # dep-branch-gone fallback below; pr_base tracks the branch to open the PR against.
    pr_base = target

    # When the dep group's branch is the target but has since been deleted (merged +
    # cleanup) OR was never a real branch at all (dependency verified ALREADY_INTEGRATED
    # from a prior run — group_branch holds only the synthetic f"{run_id}/{name}" marker
    # the implicit-merge early return above writes), git worktree add fails with "src
    # refspec does not match any". Detect the missing ref. Either way the dependency's
    # content is already fully present on the live base by construction (that is why its
    # branch is gone), so resolve directly to the freshly-fetched live base ref instead of
    # reconstructing a historical pre-squash point and reconciling divergence with an
    # unconditioned `-X ours` merge — that reconstruction can predate content the live base
    # actually has (e.g. a dependency integrated via an unrelated prior run shares no
    # lineage with this run's task branches), and `-X ours` then silently discards live-base
    # content on any overlapping line instead of failing loud. Root-caused live: reintroduced
    # duplicate code and reverted tasks.md checkboxes (PR #414); see
    # docs/specs/research/integrate-one-dep-branch-gone-fallback-root-cause.md.
    if g["depends_on"] and target != base:
        ref_ok = _git(repo, "rev-parse", "--verify", target, check=False)
        if ref_ok.returncode != 0:
            remote_base_ref = f"{remote}/{base}"
            # This process's local base ref may predate the dependency's actual merge —
            # nothing else in this run guarantees a fetch happened since. Fetch now so
            # `remote_base_ref` reflects the dependency's real, current position.
            _git(repo, "fetch", "-q", remote, base, check=False)
            target = remote_base_ref
            # The dep group has been merged into `base` and its branch is gone; this
            # dependent group's PR must target the real base branch, not the (now-gone)
            # dep branch — GitHub requires a branch ref.
            pr_base = base
            print(
                f"  FALLBACK [{name:9}] dep branch '{g['depends_on'][0]}' gone — "
                f"start {remote_base_ref}"
            )

    # Reconcile: MERGED? Skip branch/PR creation and write MERGED record.
    # Transient-retried: a flaky 5xx here would otherwise read as "no PR",
    # sending an already-integrated group back down the create path.
    pr_view = _run_gh_with_retry(
        ["gh", "pr", "view", gb, "--json", "number,state,url,headRefName,isDraft"],
        repo,
    )
    if pr_view.returncode == 0:
        try:
            pr_data = json.loads(pr_view.stdout)
            if pr_data.get("state") == "MERGED":
                pr_url = pr_data.get("url", "")
                print(f"  MERGED [{name:9}] (already integrated, skipping)")
                _do_journal(name, pr_url, gb, "MERGED")
                group_branch[name] = gb
                return None
        except Exception:  # noqa: BLE001, S110
            pass

    # Reconcile: remote branch (reuse or create)
    ls_check = _git(repo, "ls-remote", remote, gb, check=False)
    if ls_check.returncode == 0 and ls_check.stdout.strip():
        # Remote branch exists; fetch locally so dependent groups can use it as a start ref.
        _git(repo, "fetch", "-q", remote, f"{gb}:{gb}")
        print(f"  REUSE [{name:9}] remote branch {gb}")
    else:
        # Build `gb` in an isolated worktree so `repo` (the spec worktree) keeps its
        # HEAD and any uncommitted edits. The merges + push run inside that tree.
        with _integration_worktree(repo, gb, target, git_lock=git_lock) as iw:
            conflict = None
            for tid in deliverable:
                m = _git(
                    iw, "merge", "--no-edit", f"{spec_id}/{tid.lower()}", check=False
                )
                if m.returncode != 0:
                    if _auto_resolve_addadd_inits(iw):
                        print(
                            f"  AUTORESOLVE [{name:9}] add/add package-init conflict "
                            f"on {spec_id}/{tid.lower()} -- union-merged"
                        )
                        continue  # deterministic resolve; loop to next task
                    if assembly_resolve_spawn is not None and _attempt_assembly_resolve(
                        iw, name, tid, spec_id, g, assembly_resolve_spawn
                    ):
                        continue  # worker resolved the conflict; loop to next task
                    _git(iw, "merge", "--abort", check=False)
                    conflict = tid
                    break
            if conflict:
                quarantined[name] = f"merge conflict integrating {conflict}"
                print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                _do_journal(name, "", gb, "QUARANTINED", QUARANTINE_MERGE_CONFLICT)
                return None
            # Empty-diff guard: merging the deliverable task branch(es) into a
            # freshly-built group branch (still at `target`, its own start ref, per
            # `_integration_worktree`) must produce a real content change. A clean
            # merge with zero diff means every deliverable task's branch was itself
            # already identical to `target` -- the delegate reported "done" and
            # changed nothing (the exact self-report-without-verification failure
            # `#post-delegation-verification` names). Checked here, before any
            # orchestrator-added bookkeeping commit (status write, add-ons) that
            # would otherwise mask a true no-op as a non-empty diff.
            empty_diff = _git(iw, "diff", "--quiet", target, check=False)
            if empty_diff.returncode == 0:
                # ...unless every deliverable task's own branch DOES carry
                # commits whose content is already in `target`. Then the work
                # was delivered out-of-band (the tail phase opened per-task
                # PRs and they merged) and there is simply nothing left for
                # this group PR to ship. Quarantining that cascades
                # `dependency_quarantined` onto every dependent group whose
                # tasks passed review -- aspens run go-20260918-193109 lost
                # feature-1/3/4 that way after tail PRs #19-#23 landed
                # 1.1/2.1 (brief 20260918-213220 member 3). A delegate that
                # self-reported "done" without implementing anything has no
                # commits beyond `target` at all, which is what still
                # quarantines below.
                if _deliverable_already_in_target(repo, spec_id, deliverable, target):
                    gb_delivered = gb
                    print(
                        f"  MERGED [{name:9}] -- empty diff vs {target}, but "
                        f"{', '.join(deliverable)} already landed on it "
                        "(delivered out-of-band)"
                    )
                    _do_journal(name, "", gb_delivered, "MERGED")
                    group_branch[name] = gb_delivered
                    return None
                foreign = foreign_repo_targets(
                    repo, [t for t in tasks if t.get("id") in deliverable]
                )
                if foreign:
                    quarantined[name] = (
                        f"empty diff vs {target} after merging "
                        f"{', '.join(deliverable)} -- {_foreign_repo_message(foreign)}"
                    )
                    reason = QUARANTINE_FOREIGN_REPO_TARGET
                else:
                    quarantined[name] = (
                        f"empty diff vs {target} after merging "
                        f"{', '.join(deliverable)} -- no changes to integrate"
                    )
                    reason = QUARANTINE_EMPTY_DIFF
                print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                _do_journal(name, "", gb, "QUARANTINED", reason)
                return None
            if strip_spec_folder:
                _strip_spec_folder_to_base(iw, spec_id, target)
            _write_group_task_status(iw, spec_id, g, status)
            # Configured add-ons (aspens sync, etc.) run and commit here, after the
            # task branches are merged and the status write above but before the
            # drift/smoke gates and the push -- so their output is part of what
            # those gates verify and what reaches the PR, not a trailing commit
            # tacked on after the fact.
            try:
                addons_runner.run_addons(iw, repo, policy or {})
            except addons_runner.AddOnFailure as e:
                quarantined[name] = f"required add-on failed: {e.detail}"
                print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                _do_journal(name, "", gb, "QUARANTINED", QUARANTINE_ADDON_FAILURE)
                return None
            # Deterministic drift checks, before the smoke command and before the
            # push. After the status write above, because DoD verification's entire
            # population is the set of task files that write just stamped
            # `status: completed`; running earlier would verify nothing. Before the
            # smoke command, because these checks take seconds while the smoke
            # command is a full suite -- failing fast saves it on every drift
            # failure. Both precede the push, so a drifted branch never reaches the
            # remote, not merely never reaches a PR.
            ok, detail = _run_drift_gate(iw, name)
            if not ok:
                quarantined[name] = f"pre-PR drift gate failed: {detail}"
                print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                _do_journal(name, "", gb, "QUARANTINED", QUARANTINE_PRE_PR_DRIFT)
                return None
            if smoke_cmd:
                ok, detail = _run_integration_smoke(
                    iw, name, smoke_cmd, retries=smoke_retries
                )
                if ok and detail != "ok":
                    print(f"  FLAKY [{name}] smoke passed on {detail}")
                    _record_smoke_flake(journal_path, name, detail)
                if not ok:
                    quarantined[name] = f"integrated smoke test failed: {detail}"
                    print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                    _do_journal(
                        name, "", gb, "QUARANTINED", QUARANTINE_INTEGRATION_ERROR
                    )
                    return None
            push = _git(iw, "push", "-q", remote, f"{gb}:{gb}", check=False)
            if push.returncode != 0:
                # Base may have advanced since we branched — retry once after rebasing.
                print(
                    f"  RETRY [{name:9}] push failed, rebasing onto {remote}/{base} ..."
                )
                _git(iw, "fetch", "-q", remote, base, check=False)
                rebase = _git(iw, "rebase", f"{remote}/{base}", check=False)
                if rebase.returncode != 0:
                    _git(iw, "rebase", "--abort", check=False)
                    quarantined[name] = (
                        f"rebase failed after push rejection: {push.stderr.strip()[:200]}"
                    )
                    print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                    _do_journal(name, "", gb, "QUARANTINED", QUARANTINE_MERGE_CONFLICT)
                    return None
                retry = _git(iw, "push", "-q", remote, f"{gb}:{gb}", check=False)
                if retry.returncode != 0:
                    quarantined[name] = (
                        f"push still failing after rebase: {retry.stderr.strip()[:200]}"
                    )
                    print(f"  SKIP [{name:9}] -- {quarantined[name]}")
                    _do_journal(
                        name, "", gb, "QUARANTINED", QUARANTINE_INTEGRATION_ERROR
                    )
                    return None

    group_branch[name] = gb

    # Reconcile: PR (reuse OPEN, discover operator PR, or create new).
    # Transient-retried: a flaky 5xx here would otherwise skip the reuse path
    # and fall through to `gh pr create`, which then fails deterministically
    # with "already exists" and quarantines a finished group.
    pr_view = _run_gh_with_retry(
        ["gh", "pr", "view", gb, "--json", "number,state,url,headRefName,isDraft"],
        repo,
    )
    head_branch = gb

    if pr_view.returncode == 0:
        try:
            pr_data = json.loads(pr_view.stdout)
            pr_state = pr_data.get("state")
            if pr_state == "OPEN":
                if not _ensure_pr_ready(pr_data):
                    quarantined[name] = "existing draft PR could not be marked ready"
                    _do_journal(
                        name, "", gb, "QUARANTINED", QUARANTINE_INTEGRATION_ERROR
                    )
                    return None
                pr_url = pr_data.get(
                    "url", f"https://github.com/o/r/pull/{pr_data.get('number', '?')}"
                )
                head_branch = pr_data.get("headRefName", gb)
                print(f"  PR [{name:9}] base={pr_base:18} -> {pr_url} (existing OPEN)")
                _do_journal(name, pr_url, head_branch, "OPEN")
                return (name, pr_base, pr_url)
            elif pr_state == "MERGED":
                print(f"  MERGED [{name:9}] (already integrated, skipping)")
                return None
        except Exception:  # noqa: BLE001, S110
            pass

    # No open PR on conventional branch; try operator PR discovery
    search_result = _run_gh_with_retry(
        [
            "gh",
            "pr",
            "list",
            "--search",
            f"{name} {spec_id}",
            "--json",
            "number,state,url,headRefName,baseRefName,isDraft",
            "--state",
            "open",
        ],
        repo,
    )
    if search_result.returncode == 0:
        try:
            matches = json.loads(search_result.stdout)
            matches = [
                m
                for m in matches
                if m.get("headRefName") == gb or m.get("baseRefName") == pr_base
            ]
            if matches:
                match = matches[0]
                if not _ensure_pr_ready(match):
                    quarantined[name] = "discovered draft PR could not be marked ready"
                    _do_journal(
                        name, "", gb, "QUARANTINED", QUARANTINE_INTEGRATION_ERROR
                    )
                    return None
                pr_url = match.get("url")
                head_branch = match.get("headRefName", gb)
                print(
                    f"  PR [{name:9}] base={pr_base:18} -> {pr_url} (discovered operator PR)"
                )
                _do_journal(name, pr_url, head_branch, "OPEN")
                return (name, pr_base, pr_url)
        except Exception:  # noqa: BLE001, S110
            pass

    # No PR found (conventional or operator); open/update via land_pr pipeline
    remote_url = _git(repo, "remote", "get-url", remote).stdout.strip()
    gh_repo = (
        remote_url.removesuffix(".git").split("github.com", 1)[-1].lstrip(":/")
        if "github.com" in remote_url
        else None
    )
    escalations = [
        f"- `{task['id']}`: {', '.join(f'`{path}`' for path in task['_scope_escalation_files'])}"
        for task in tasks
        if task.get("id") in deliverable and task.get("_scope_escalation_files")
    ]
    escalation_note = (
        "\n\n### Automatic scope escalation\n\n" + "\n".join(escalations)
        if escalations
        else ""
    )
    title = f"[{run_id}] {name}: {', '.join(deliverable)}"
    body = (
        f"Group **{name}** | reqs: {', '.join(g['reqs']) or '-'} "
        f"| base: `{pr_base}`\n\nparallel-orchestrator {run_id}.{escalation_note}"
    )
    # Labels are computed inside the shared open/update step from the seed
    # risk + this run's gates/route (design.md D6) -- integrate.py no longer
    # runs a label refresh of its own. A seed with no go:risk-* label has
    # nothing to recompute from, so it is forwarded verbatim instead.
    risk = _extract_risk_from_labels(pr_labels or [])
    effective_labels = None if risk is not None else list(pr_labels or [])
    gates_list = [g for g in gates.split(",") if g] if gates else []

    def _open_or_update() -> dict:
        return land_pr.open_or_update_pull_request(
            repo,
            pr_base,
            gb,
            title,
            body,
            risk=risk or "",
            labels=effective_labels,
            route=route or "",
            gates=gates_list,
            runner=subprocess.run,
            base_slug=gh_repo,
        )

    outcome = _open_or_update()
    for attempt in range(1, GH_TRANSIENT_ATTEMPTS):
        if not outcome.get("refused_step"):
            break
        detail = outcome.get("detail", "")
        if not _gh_error_is_transient(detail):
            break
        wait = GH_TRANSIENT_BACKOFF_S * attempt
        detail_excerpt = (detail or "(no detail)").splitlines()[-1][:160]
        print(
            f"  RETRY open/update PR transient failure "
            f"(attempt {attempt}/{GH_TRANSIENT_ATTEMPTS - 1}, waiting {wait}s): {detail_excerpt}"
        )
        _retry_sleep(wait)
        outcome = _open_or_update()
    # `gh pr create` fails the WHOLE command (no PR created, non-zero exit) on
    # an unresolvable --label, e.g. "could not add label: 'go:risk-medium' not
    # found" -- catch that here rather than recording the error text itself as
    # `pr_url` with state OPEN, which corrupts the journal and (on --pipeline)
    # reads back as a truthy pr_url, wrongly treated as "already integrated"
    # (see brief 20260723-102500, Bug 1 + Bug 2).
    if outcome.get("refused_step"):
        detail = outcome.get("detail", "(no detail)")
        quarantined[name] = f"gh pr create failed: {detail}"
        print(f"  SKIP [{name:9}] -- {quarantined[name]}")
        _do_journal(name, "", gb, "QUARANTINED", QUARANTINE_INTEGRATION_ERROR)
        return None
    pr_url = outcome.get("pr_url")
    print(f"  PR [{name:9}] base={pr_base:18} -> {pr_url}")
    _do_journal(name, pr_url, gb, "OPEN")
    return (name, pr_base, pr_url)


def _read_group_journal_record(journal_path: str | None, name: str) -> dict:
    """Return group `name`'s current journal record, or `{}` if absent."""
    if not journal_path:
        return {}
    try:
        journal_file = Path(journal_path)
        if not journal_file.exists():
            return {}
        journal = json.loads(journal_file.read_text())
        return journal.get("groups", {}).get(name, {})
    except Exception:  # noqa: BLE001
        return {}


def _tail_dependency_closure(task_id: str, by_id: dict) -> set:
    """All transitive dependency ids of `task_id`, per each task's `deps`."""
    seen: set = set()
    stack = list(by_id.get(task_id, {}).get("deps", []))
    while stack:
        dep = stack.pop()
        if dep in seen:
            continue
        seen.add(dep)
        stack.extend(by_id.get(dep, {}).get("deps", []))
    return seen


def _tail_superseded_by_map(findings: list, by_id: dict) -> dict:
    """Map each finding task id that is a transitive dependency of another
    finding task id (in the same batch) to a *leaf* finding that supersedes it
    -- one that is not itself a transitive dependency of any other finding, so
    it is the one that actually gets its own tail PR (via `integrate_one`)
    below. Citing a non-leaf intermediate would point the informational
    `reconcile_superseded_by` field at a task that never gets a PR either.

    A tail task's own worktree is stacked on its full dependency chain, so a
    descendant finding's cumulative branch already carries every ancestor
    finding's commits -- opening a separate tail PR for the ancestor is
    redundant. When more than one leaf's closure contains the same ancestor,
    which leaf is recorded is informational only; `sorted(leaf ids)` makes the
    choice deterministic across runs.
    """
    finding_ids = {f["task"] for f in findings}
    closures = {
        tid: _tail_dependency_closure(tid, by_id) & finding_ids for tid in finding_ids
    }
    superseded_ids = set().union(*closures.values()) if closures else set()
    leaf_ids = sorted(finding_ids - superseded_ids)

    superseded_by: dict = {}
    for leaf in leaf_ids:
        for ancestor in closures[leaf]:
            superseded_by.setdefault(ancestor, leaf)
    return superseded_by


def _close_superseded_tail_pr(
    repo: Path, remote: str, name: str, journal_path: str | None
) -> None:
    """Close `name`'s tail PR and cancel its non-terminal GitHub Actions runs,
    if the journal shows one already open from an earlier reconciliation pass.

    A superseded finding may have been reconciled into its own open PR by a
    prior (pre-dedup, or partially-retried) call before a descendant finding
    made it redundant -- closing a PR does not cancel its already-dispatched
    Actions runs, so both steps are needed to stop the redundant PR from
    running CI for free on the shared self-hosted fleet. Best-effort: `gh`
    failures are printed, never raised, so a close/cancel hiccup never blocks
    reconciling the rest of the batch.
    """
    record = _read_group_journal_record(journal_path, name)
    if record.get("state") != "OPEN":
        return
    branch = record.get("head_branch") or name
    remote_url = _git(repo, "remote", "get-url", remote, check=False).stdout.strip()
    gh_repo = (
        remote_url.removesuffix(".git").split("github.com", 1)[-1].lstrip(":/")
        if "github.com" in remote_url
        else None
    )
    repo_args = ["--repo", gh_repo] if gh_repo else []
    close = subprocess.run(
        ["gh", "pr", "close", branch, *repo_args],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(repo),
    )
    if close.returncode != 0:
        print(
            f"  WARNING: failed to close superseded tail PR for {name}: "
            f"{(close.stdout or close.stderr).strip()}"
        )
        return
    list_runs = subprocess.run(
        [
            "gh",
            "run",
            "list",
            "--branch",
            branch,
            "--json",
            "databaseId,status",
            *repo_args,
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(repo),
    )
    try:
        runs = json.loads(list_runs.stdout or "[]")
    except Exception:  # noqa: BLE001
        runs = []
    for run in runs:
        if run.get("status") == "completed":
            continue
        subprocess.run(
            ["gh", "run", "cancel", str(run["databaseId"]), *repo_args],
            check=False,
            capture_output=True,
            text=True,
            cwd=str(repo),
        )


def _default_tail_verifier(
    repo: Path, remote: str, base: str, spec_id: str
) -> verify.Verifier:
    """Default `make_verifier` factory for `reconcile_unreconciled_tail_evidence`
    when the caller (the pipeline scheduler) doesn't inject one -- standalone
    callers and tests get a `Verifier` with its own private `git_lock`/
    `merge_lock` (nothing to share them with outside a scheduler run) and the
    same resolve/ci-fix spawn roles live.py's `_pipeline_scheduler` wires up,
    at that module's run-wide agent/model/timeout defaults since this
    function has none of its own to honor."""
    from . import live, verify

    resolve_spawn, ci_fix_spawn = live._verifier_role_spawns(
        live.DEFAULT_AGENT,
        verify.DEFAULT_MODEL,
        live.WORKER_TIMEOUT_DEFAULT,
        None,
        None,
    )
    return verify.Verifier(
        repo,
        remote,
        base,
        spec_id,
        spawn=resolve_spawn,
        ci_fix_spawn=ci_fix_spawn,
    )


def reconcile_unreconciled_tail_evidence(
    findings: list,
    repo: Path,
    spec_id: str,
    tasks: list,
    remote: str,
    run_id: str,
    base: str,
    journal_path: str | None,
    pr_labels: list[str] | None = None,
    route: str | None = None,
    gates: str = "",
    make_verifier: Callable[[], verify.Verifier] | None = None,
) -> list:
    """Open (or reuse) a group PR for each `detect_unreconciled_tail_evidence`
    finding, so a tail task's stranded evidence commit reaches `base` the same
    way an impl group's does -- instead of sitting on a throwaway worktree
    branch a later cleanup pass deletes with zero trace.

    Each finding becomes a synthetic single-task group (`tail-<task-id>`, no
    deps) fed straight into `integrate_one` -- the same merge/push/PR/quarantine
    seam every impl group already goes through, so a real merge conflict on
    the tail branch quarantines it exactly like any other group would rather
    than needing new handling here.

    Before that: a finding whose task is a transitive dependency of another
    finding's task (`_tail_superseded_by_map`) is superseded rather than
    reconciled on its own -- the descendant's tail worktree is stacked on its
    full dependency chain, so its cumulative branch already carries the
    ancestor's commits. This is the common shape when a base integration
    group quarantines: every DONE task's worktree goes unmerged at once, but
    only the task DAG's leaf tasks actually need their own PR. Any of those
    superseded findings that already has an open tail PR from an earlier
    call is closed (with its non-terminal CI runs cancelled) rather than left
    to merge redundantly -- see `_close_superseded_tail_pr`.

    Returns a new list (the input `findings` is never mutated) of dicts each
    carrying the original finding fields plus `reconcile_state` (one of
    "opened", "already-open", "merged", "quarantined", "superseded") and
    `reconcile_pr_url` (empty string when there is none, e.g. quarantined or
    superseded). A "superseded" finding also carries `reconcile_superseded_by`
    (the descendant task id). The journal is re-read after each
    `integrate_one` call rather than trusting its return value, since that
    call returns None on both a MERGED-skip and a QUARANTINED outcome.
    Distinguishing a freshly-opened PR from one reused from a prior call
    requires the group's journal state from *before* this call too, so that
    is captured first -- this makes reconciliation safe to retry across
    resumed runs.

    When `integrate_one` leaves the group OPEN (a PR exists but has not
    merged), a freshly-built `Verifier` -- from `make_verifier` if the
    caller supplies one, otherwise `_default_tail_verifier` -- runs
    `verify_one` against that same synthetic group and its journaled
    `head_branch`, so a stranded tail PR actually gets pushed through
    retarget/CI-wait/merge instead of sitting OPEN until a future run
    happens to notice it. The journal is re-read again after `verify_one`
    returns (it, like `integrate_one`, communicates outcome via the
    journal rather than a return value) so `reconcile_state`/`reconcile_pr_url`
    reflect verify's outcome (e.g. a confirmed merge) rather than the
    pre-verify OPEN snapshot. A `verify_one` exception for one finding is
    caught and recorded as "quarantined" for that finding without preventing
    reconciliation of other findings.

    make_verifier: optional callable that constructs a `Verifier` instance
    for the verify step. When None (standalone/non-pipeline calls), uses
    `_default_tail_verifier` which builds a Verifier with private locks and
    default agent/model/timeout settings. Pipeline callers inject their own
    factory to share run-wide locks and configuration across multiple verify
    calls for efficiency.

    Each finding is reconciled independently by its own task id: an
    unexpected failure reconciling one finding (e.g. `detect_unreconciled_tail_evidence`
    somehow yielding more than one finding for the same task across repeated
    calls -- should not happen given its dedup-by-construction, but this is
    the last line of defense), including one raised by `verify_one`, is
    caught and recorded as "quarantined" for that finding alone, rather than
    raising and losing every other finding in the same batch.
    """
    status = {t["id"]: t.get("status", "done") for t in tasks}
    by_id = {t["id"]: t for t in tasks}
    superseded_by = _tail_superseded_by_map(findings, by_id)
    # Every ancestor task id this leaf supersedes -- its cumulative branch
    # carries their commits, so their checkboxes belong to this leaf's write,
    # never their own (they get no PR/group of their own at all).
    superseded_ids_by_leaf: dict = {}
    for ancestor, leaf in superseded_by.items():
        superseded_ids_by_leaf.setdefault(leaf, []).append(ancestor)
    verifier_factory = (
        make_verifier
        if make_verifier is not None
        else (lambda: _default_tail_verifier(repo, remote, base, spec_id))
    )
    enriched: list = []
    for finding in findings:
        task_id = finding["task"]
        name = f"tail-{task_id.lower()}"
        descendant = superseded_by.get(task_id)
        if descendant is not None:
            try:
                _close_superseded_tail_pr(repo, remote, name, journal_path)
            except Exception as e:  # noqa: BLE001
                print(
                    f"  WARNING: failed to close superseded tail PR for {task_id}: {e}"
                )
            enriched.append(
                {
                    **finding,
                    "reconcile_state": "superseded",
                    "reconcile_pr_url": "",
                    "reconcile_superseded_by": descendant,
                }
            )
            continue
        try:
            pre_state = _read_group_journal_record(journal_path, name).get("state")
            g = {
                "name": name,
                "tasks": [task_id],
                "checkbox_tasks": sorted(
                    [task_id, *superseded_ids_by_leaf.get(task_id, [])]
                ),
                "depends_on": [],
                "reqs": by_id.get(task_id, {}).get("reqs", []),
            }
            integrate_one(
                g,
                repo,
                spec_id,
                tasks,
                remote,
                run_id,
                base,
                journal_path,
                status,
                group_branch={},
                quarantined={},
                pr_labels=pr_labels,
                route=route,
                gates=gates,
            )
            post_record = _read_group_journal_record(journal_path, name)
            post_state = post_record.get("state")
            was_already_open = pre_state == "OPEN"
            if post_state == "OPEN":
                verifier = verifier_factory()
                verify_merged: list = []
                verify_quarantined: dict = {}
                verify_armed: dict = {}
                verifier.verify_one(
                    g,
                    post_record.get("head_branch") or name,
                    None,
                    verify_merged,
                    verify_quarantined,
                    threading.Lock(),
                    armed=verify_armed,
                )
                # verify_one communicates outcome via the merged/quarantined
                # accumulators, not a return value or a journal write of its
                # own (see live.py's _pipeline_scheduler, which does the same
                # after every verify_one call) -- persist it here so the
                # re-read below actually observes the new state. `armed`
                # (queued for auto-merge but not yet confirmed) is passed
                # separately so it is never mistaken for a confirmed merge
                # and stamped MERGED -- design.md's non-goal is no new
                # journal state beyond MERGED/QUARANTINED, so an armed PR is
                # left OPEN, same as it would be without this verify step.
                if name in verify_merged:
                    _write_group_journal(
                        journal_path,
                        name,
                        post_record.get("pr_url", ""),
                        post_record.get("head_branch") or name,
                        "MERGED",
                    )
                elif name in verify_quarantined:
                    _write_group_journal(
                        journal_path,
                        name,
                        "",
                        post_record.get("head_branch") or name,
                        "QUARANTINED",
                        QUARANTINE_INTEGRATION_ERROR,
                    )
                post_record = _read_group_journal_record(journal_path, name)
                post_state = post_record.get("state")
            if post_state == "OPEN":
                reconcile_state = "already-open" if was_already_open else "opened"
            elif post_state == "MERGED":
                reconcile_state = "merged"
            else:
                reconcile_state = "quarantined"
            pr_url = post_record.get("pr_url", "") or ""
        except Exception as e:  # noqa: BLE001
            print(f"  WARNING: reconciliation failed for tail task {task_id}: {e}")
            reconcile_state = "quarantined"
            pr_url = ""
        enriched.append(
            {
                **finding,
                "reconcile_state": reconcile_state,
                "reconcile_pr_url": pr_url,
            }
        )
    return enriched


def _wait_for_pr_checks(
    repo: Path, pr_url: str, timeout_s: int, poll_s: int = 30
) -> str:
    """Block until `pr_url`'s checks resolve, it merges/closes, or `timeout_s`.

    PR pacing support: called between group PR creations so N stacked/sibling
    PRs don't hit a shared CI runner pool simultaneously. Best-effort by
    design — returns a short outcome string ('merged', 'closed', 'checks-done',
    'no-checks', 'timeout', 'error') and NEVER raises: a red or stuck PR must
    not deadlock the rest of the integration (quarantine/CI-fix flows own
    failures; this function only paces).

    statusCheckRollup entries are either CheckRun ({status, conclusion}) or
    StatusContext ({state}); both shapes are treated as pending until terminal.
    An empty rollup two polls in a row means the repo reports no checks for
    this PR (e.g. no CI wired) — treated as done rather than waiting out the
    full timeout.
    """
    deadline = time.monotonic() + timeout_s
    empty_polls = 0
    while time.monotonic() < deadline:
        view = subprocess.run(
            ["gh", "pr", "view", pr_url, "--json", "state,statusCheckRollup"],
            check=False,
            capture_output=True,
            text=True,
            cwd=str(repo),
        )
        if view.returncode != 0:
            return "error"
        try:
            data = json.loads(view.stdout)
        except Exception:  # noqa: BLE001
            return "error"
        state = data.get("state", "")
        if state in ("MERGED", "CLOSED"):
            return state.lower()
        rollup = data.get("statusCheckRollup") or []
        if not rollup:
            empty_polls += 1
            if empty_polls >= 2:
                return "no-checks"
        else:
            empty_polls = 0
            pending = [
                c
                for c in rollup
                if (
                    # CheckRun shape
                    (c.get("status") or "").upper() not in ("", "COMPLETED")
                    # StatusContext shape
                    or (c.get("state") or "").upper() in ("PENDING", "EXPECTED")
                )
            ]
            if not pending:
                return "checks-done"
        time.sleep(poll_s)
    return "timeout"


def validate(sandbox: str, keep: bool = False) -> list:
    repo = live.instantiate(live.SAMPLE_TEMPLATE)
    spec_id, tasks = taskformats.load_spec(str(repo / live.SAMPLE_SPEC_REL))
    base = current_branch(repo)
    run_id = f"val-{int(time.time())}"
    print(
        f"=== synthetic fan-out: {len([t for t in tasks if t.get('kind', 'impl') not in TAIL])} impl branches ==="
    )
    synthetic_fanout(repo, spec_id, tasks, base)
    print(f"=== integrate + grouped PRs (run {run_id}) on {sandbox} ===")
    prs, _, _ = finish(repo, spec_id, tasks, sandbox, run_id, base, cleanup=not keep)
    print(
        f"=== done: {len(prs)} group PRs{' (kept for inspection)' if keep else ' created + cleaned up'} ==="
    )
    return prs


def finish_existing(dest, sandbox: str, keep: bool = False) -> list:
    """Integrate + PR an existing repo that already has per-task branches from a
    live fan-out (no synthetic commits, no spawns)."""
    repo = Path(dest).resolve()
    spec_id, tasks = taskformats.load_spec(str(repo / live.SAMPLE_SPEC_REL))
    base = current_branch(repo)
    run_id = f"live-{int(time.time())}"
    print(f"=== integrate existing fan-out ({spec_id}) run {run_id} on {sandbox} ===")
    prs, _, _ = finish(repo, spec_id, tasks, sandbox, run_id, base, cleanup=not keep)
    print(
        f"=== {len(prs)} group PRs{' (kept)' if keep else ' created + cleaned up'} ==="
    )
    return prs


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Integration + grouped PRs")
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="Synthetic (no-spawn) integrate+PR validation")
    v.add_argument("--sandbox", default="behindthedash/orch-sandbox")
    v.add_argument(
        "--keep", action="store_true", help="leave the branches/PRs for inspection"
    )
    fe = sub.add_parser(
        "finish-existing", help="Integrate+PR an already-fanned-out repo"
    )
    fe.add_argument("--dest", default=str(live.DEFAULT_DEST))
    fe.add_argument("--sandbox", default="behindthedash/orch-sandbox")
    fe.add_argument("--keep", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "validate":
        validate(args.sandbox, args.keep)
    if args.cmd == "finish-existing":
        finish_existing(args.dest, args.sandbox, args.keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
