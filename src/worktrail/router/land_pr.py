"""The one shared PR-landing pipeline: commit, compile-marker gate, preflight
gate + labels, push, create/update the PR, watch CI to a terminal outcome,
and finish (or checkpoint) the run record.

Every current PR-opening call site (`queue_triage.py`, `drain.py`,
`orchestrator/integrate.py`'s group-PR step, and the agent-executed prose in
`worktrail-sdd-workflow`/`worktrail-go`) reimplements a subset of this
sequence, each missing a different piece -- see `design.md`'s inventory
table. `land_pr()` is the single implementation every caller composes with
instead, so a fix here (e.g. the compile-marker gap PR #902 hit) closes for
every caller at once rather than needing a matching patch per call site.

Ordered steps (design.md D2 -- this docstring is the authoritative list; the
executable order differs from the request's own step numbering because
`worktrail-preflight run` refuses on a dirty tree, and the compile marker
itself is an uncommitted file until step 1 commits it):

0. `_resume_state` -- resume probe: when the tree is clean, the remote
   branch tip already equals `HEAD`, and the branch already has a pull
   request, steps 1-4 have provably already run against this exact commit,
   so they are skipped and the pipeline resumes at step 5 (an OPEN PR), or
   short-circuits entirely (a MERGED PR lands; a CLOSED unmerged one is a
   `ceiling`). Declines on anything unclear -- any nonzero exit, timeout, or
   unparseable output makes it fall through to the full pipeline below,
   because the only cost of a wrong decline is redoing work, while a wrong
   hit would skip the gates.
1. `_commit_pending` -- commit pending work if the tree is dirty (refuses
   without a `commit_message`; PR #902 shipped 112 files of gate-verified
   fixes that were never committed before `git push`).
2. `_ensure_compile_markers` -- for every OpenSpec change whose `tasks.md`
   changed relative to `base_branch`, compile it in-process and require a
   fresh `.compile-ok` marker (PR #902's root cause: a stale/missing marker
   reached `gh pr create` undetected).
3. `_run_preflight_and_labels` -- run the pre-PR gate in-process, capturing
   its stdout/stderr so a denial carries the gate's own failure text in
   `LandOutcome.detail`; labels are read back from the pass marker so they
   are byte-identical to what the PreToolUse hook will independently check.
4. `_push` -- push the (now clean, gate-passed) branch.
5. `open_or_update_pull_request` -- find or create the PR; ensure labels on
   an existing OPEN PR rather than re-creating it (idempotent re-invocation).
   Every PR URL this returns (created, found-open, or resumed) is registered
   in the shared PR ledger (`pr_ledger.register`, an upsert keyed by URL)
   before anything else happens, so the external sweep can recover it if
   this process dies. A registration failure is a `ceiling`, never `landed`:
   the pipeline cannot claim durable recovery it does not have.
6. `_ensure_run_record` -- start a run record for a caller that has none
   (queue-triage, drain), or reuse the caller's; record the PR immediately
   so a crash mid-watch still leaves it discoverable.
7. `_watch_ci` -> `_merge_state_guard` -> `_review_thread_gate` ->
   `_finish_or_checkpoint` -- watch CI to a terminal outcome (heartbeating
   the ledger entry on every watch iteration and clearing the watcher when
   the watch returns, so the sweep leaves an actively watched PR alone
   and picks up an abandoned one), guard the
   merge state and review threads, then finish the run record (or, in
   checkpoint mode, append a decision instead of finishing).

Refusal (steps 1-4) never touches the remote: no commit beyond the local
tree, no push, no PR -- a failed push attempt (step 4) is included because a
failed push, by definition, put nothing new on the remote. A step 5 PR-create
failure is different: it always follows a successful push, so the remote is
already mutated and a plain `refused` would misrepresent that; it is reported
as `ceiling` instead (needs reconciliation, not a clean retry). A code defect
or blocked review-thread gate (step 7) leaves the PR open and the run record
unfinished -- the caller's turn to repair and re-invoke with the same `run`
path.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from worktrail.conductor import compile as conductor_compile

from . import (
    automerge_preflight,
    check_compile_markers,
    check_review_threads,
    pr_labels,
    pr_ledger,
    pre_pr_gate,
    preflight,
)
from . import run_record as run_record_module
from .policy import load_policy
from .run_record import _load as _load_run_record

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

# `gh pr checks --watch` re-issue budget (ci-watch-loop.md's own discipline):
# a watch that times out is re-issued, not treated as a settled failure,
# until the budget below is spent.
WATCH_REISSUE_MAX = 3

# `gh run rerun --failed` budget for a transient infra failure (case 2) --
# bounded so a persistently-flaky runner doesn't loop forever.
TRANSIENT_RERUN_MAX = 3

# `gh run rerun <id>` budget for the merge-state guard's CANCELLED/SUCCESS
# same-name pair (design.md D7) -- distinct from TRANSIENT_RERUN_MAX because
# it fires post-watch, against a specific check pair, not the whole run.
MERGE_STATE_RERUN_MAX = 2

# `gh pr checks` exits non-zero with this message both when a PR genuinely
# has no CI configured AND when checks simply haven't registered yet (a race
# right after `gh pr create` -- GitHub does not attach workflow runs to a PR
# instantaneously). Neither case is a real pending/failed state, so
# `_watch_ci` gives it a short, separate grace period before entering the
# normal watch loop, rather than letting both burn the WATCH_REISSUE_MAX
# budget in milliseconds and misclassify a healthy PR (or a no-CI repo) as
# `failed_recoverable`.
_NO_CHECKS_STDERR_MARKER = "no checks reported"
_NO_CHECKS_GRACE_ATTEMPTS = 3
_NO_CHECKS_POLL_INTERVAL_S = 3


def _no_checks_grace_attempts(watch_timeout_s: int) -> int:
    """Registration-grace probe count for a run whose watch budget is
    `watch_timeout_s`. A fixed three probes (~9s) is far shorter than the
    registration race it exists to absorb on a run that was given a long
    watch budget, so the count scales with that budget -- capped at one
    `watch_timeout_s` window of grace (floor division already guarantees
    `attempts * _NO_CHECKS_POLL_INTERVAL_S <= watch_timeout_s`) and floored
    at `_NO_CHECKS_GRACE_ATTEMPTS` so a very short `--watch-timeout` keeps
    today's behaviour.
    """
    return max(_NO_CHECKS_GRACE_ATTEMPTS, watch_timeout_s // _NO_CHECKS_POLL_INTERVAL_S)


# A `statusCheckRollup` entry with no `conclusion` and one of these `state`
# values has not reported yet. GitHub reports `mergeStateStatus: BLOCKED`
# both for "a required check failed" and for "a required check has not
# reported yet", so classifying BLOCKED as a product decision without first
# checking that every required context is terminal turns a still-running
# required check into a permanent `blocked_product_decision`.
_NONTERMINAL_CHECK_STATES = frozenset(
    {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED"}
)

# How many times the BLOCKED branch re-enters `_merge_state_guard` waiting
# for the required contexts to report before giving up as a ceiling.
BLOCKED_REQUIRED_CONTEXT_POLL_MAX = 20

# `ci_patch_iterations` value at which a new code defect becomes a ceiling
# (`failed_recoverable`) instead of another `code_defect` outcome.
CI_PATCH_ITERATION_CEILING = 5

# Failing check names/log excerpts that mean "the runner infra hiccuped",
# never "the patch is wrong" -- ci-watch-loop.md case 2.
_TRANSIENT_CHECK_NAME_MARKERS = ("Initialize containers", "Set up job")
_TRANSIENT_LOG_MARKERS = ("Error response from daemon",)

_LOG_EXCERPT_LINES = 200

# `run_record.py`'s own `start --route` choices (run_record.py:1999). Nothing
# upstream of step 6 (`_ensure_run_record`) validates `route` -- unlike
# `risk`, which `_run_preflight_and_labels` refuses on at step 3 -- so an
# out-of-range route silently pushes and opens a PR before failing late with
# no run record to track it. Validated first, before step 1, so this is a
# clean, remote-untouched refusal like every other locally-checkable input
# error.
_VALID_ROUTES = frozenset("ABCDEFGHIJ")

_EXIT_LANDED = 0
_EXIT_REFUSED = 2
_EXIT_CODE_DEFECT = 3
_EXIT_CEILING = 4

# Cap on the detail quoted in `_refusal_line`'s one stderr line. The full detail
# stays in the JSON payload; this is the operator's first glance.
_MAX_REFUSAL_DETAIL_CHARS = 200


@dataclass(frozen=True)
class LandRequest:
    """Everything `land_pr()` needs to land one PR. See module docstring for
    the step each field feeds."""

    repo: str
    base_branch: str
    title: str
    summary: str
    route: str
    risk: str = "low"
    gates: list[str] = field(default_factory=list)
    run: str | None = None
    request_summary: str = ""
    spec_lineage: str = ""
    commit_message: str | None = None
    checkpoint: bool = False
    watch_timeout_s: int = 600
    session_id: str | None = None
    fold_ins: list[str] = field(default_factory=list)
    runner: Runner = subprocess.run


@dataclass(frozen=True)
class LandOutcome:
    """`outcome` is one of `landed`, `code_defect`, `review_threads_blocking`,
    `ceiling`, `refused`. See module docstring step 7 for how each arises."""

    outcome: str
    pr_url: str | None = None
    pr_number: int | None = None
    labels: list[str] = field(default_factory=list)
    run: str | None = None
    final_status: str | None = None
    merge_result: str | None = None
    failing_checks: list[str] = field(default_factory=list)
    log_excerpt: str | None = None
    patch_iteration: int = 0
    refused_step: str | None = None
    detail: str | None = None


def _git(repo: Path, runner: Runner, *args: str, timeout: int = 60):
    cmd = ["git", "-C", str(repo), *args]
    try:
        return runner(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=str(exc))


def _gh(
    repo: Path,
    runner: Runner,
    *args: str,
    timeout: int = 30,
    base_slug: str | None = None,
):
    """`gh` subprocess call -- routed through `pr_labels._run_gh_cmd()` (the
    AC's own named reuse target) so every call site here, including the
    CI-watch loop, gets its transient-TLS retry rather than a second,
    retry-less implementation of the same subprocess plumbing.

    `base_slug` (from `_push_target()`), when set, is appended as `-R
    <base_slug>`. A bare PR number or run id is resolved by `gh` against the
    checkout's default remote (`origin`); on a `remote.pushDefault=fork`
    checkout that is the upstream, whose same-numbered PR is a different,
    possibly long-merged, PR."""
    cmd = ["gh", *args, *(["-R", base_slug] if base_slug else [])]
    try:
        return pr_labels._run_gh_cmd(cmd, str(repo), runner, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=str(exc))


def _current_branch(repo: Path, runner: Runner) -> str | None:
    result = _git(repo, runner, "symbolic-ref", "--short", "HEAD")
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def render_pr_body(
    summary: str,
    route: str,
    epic_feature_spec: str,
    gate_evidence: str,
    risk: str,
    labels: Sequence[str],
    automerge_recommendation: str,
    fold_ins: Sequence[str] = (),
) -> str:
    """Standard PR body (routes.md's PR template, §"summary, route, spec
    lineage, pre-PR gate evidence, risk, labels, auto-merge recommendation")
    -- every `land_pr()`-opened PR carries the same sections regardless of
    caller, so a reviewer never has to guess which subset a given route
    included.

    `fold_ins` is the worker-fold-in-policy public declaration: pre-rendered
    entries, one per declared fold-in. The section always renders; with no
    entries it reads `none`."""
    label_line = ", ".join(labels) if labels else "(none)"
    fold_in_line = "\n".join(f"- {entry}" for entry in fold_ins) if fold_ins else "none"
    return (
        "## Summary\n"
        f"{summary}\n\n"
        "## Route\n"
        f"{route}\n\n"
        "## Epic / Feature / Specification\n"
        f"{epic_feature_spec}\n\n"
        "## Pre-PR Gate Evidence\n"
        f"{gate_evidence}\n\n"
        "## Risk Assessment\n"
        f"{risk}\n\n"
        "## Labels\n"
        f"{label_line}\n\n"
        "## Auto-Merge Recommendation\n"
        f"{automerge_recommendation}\n\n"
        "## Fold-in Fixes\n"
        f"{fold_in_line}\n"
    )


def _git_failure_detail(
    subcommand: str, result: subprocess.CompletedProcess[str]
) -> str:
    """`<subcommand> failed: <output>` -- quoting the failing subcommand's
    stderr (falling back to stdout), the composition `_push()` already uses
    for its own refusal detail. A failed subcommand that printed nothing
    still contributes a non-empty, cause-identifying detail, so all four
    `_commit_pending()` refusal causes stay distinguishable in
    `LandOutcome.detail`."""
    output = (result.stderr or result.stdout or "").strip()
    return f"{subcommand} failed: {output or '(no output)'}"


def _commit_pending(
    repo: Path, commit_message: str | None, runner: Runner
) -> tuple[str | None, str | None]:
    """Commit a dirty tree, or refuse (`("dirty_tree", detail)`) when no
    `commit_message` was supplied -- see module docstring step 1. Never
    touches a clean tree. Returns `(refused_step, detail)`, mirroring
    `_ensure_compile_markers`; `(None, None)` on success.

    All four refusal causes -- a failed `git status`, no `commit_message`
    supplied, a failed `git add`, a failed `git commit` -- keep the one
    documented `"dirty_tree"` step name and are told apart by the returned
    detail: the three git failures quote the failing subcommand's stderr,
    falling back to stdout, and a missing message names itself.

    Fails closed on a `git status` failure (transient `index.lock`
    contention, unreadable index, ...), matching `_ensure_compile_markers`'s
    documented "fails closed on every git failure" posture -- a failed
    status must not be read as "clean tree, nothing to do", since pending
    work would then silently never reach the PR (the PR #902 shape this step
    exists to close)."""
    status = _git(repo, runner, "status", "--porcelain")
    if status.returncode != 0:
        return "dirty_tree", _git_failure_detail("git status --porcelain", status)
    if not status.stdout.strip():
        return None, None
    if not commit_message:
        return (
            "dirty_tree",
            (
                "tree has uncommitted changes but no commit_message was supplied "
                "-- pass one so the pipeline commits them before pushing"
            ),
        )
    add = _git(repo, runner, "add", "-A")
    if add.returncode != 0:
        return "dirty_tree", _git_failure_detail("git add -A", add)
    commit = _git(repo, runner, "commit", "-m", commit_message)
    if commit.returncode != 0:
        return "dirty_tree", _git_failure_detail("git commit -m", commit)
    return None, None


def _ensure_compile_markers(
    repo: Path, base_branch: str, runner: Runner
) -> tuple[str | None, Any]:
    """Compile-marker gate -- see module docstring step 2. Returns
    `(refused_step, detail)`; `(None, None)` when nothing needed checking or
    every touched change carries a fresh marker.

    Fails closed on every git failure along the way: a failed `fetch` means
    `changed_change_dirs()`'s empty-list result (its documented behavior when
    the base ref can't be resolved) cannot be trusted as "nothing changed",
    and a failed `add`/`commit` of a freshly-written marker must not let the
    branch be pushed as if that marker were tracked."""
    fetch = _git(repo, runner, "fetch", "origin", base_branch)
    if fetch.returncode != 0:
        return "compile_marker", (
            f"git fetch origin {base_branch} failed: "
            f"{(fetch.stderr or fetch.stdout).strip()}"
        )

    dirs = check_compile_markers.changed_change_dirs(repo, f"origin/{base_branch}")
    if not dirs:
        return None, None

    for change_dir in dirs:
        compile_exit = conductor_compile.main([str(change_dir)])
        if compile_exit != 0:
            return "compile_marker", (
                f"conductor compile of {change_dir} failed with exit {compile_exit}"
            )

    results = [check_compile_markers.check_marker(d) for d in dirs]
    failing = [r for r in results if r["status"] != "ok"]
    if failing:
        return "compile_marker", failing

    marker_paths = [
        str(conductor_compile.marker_path(d).relative_to(repo)) for d in dirs
    ]
    add = _git(repo, runner, "add", "--", *marker_paths)
    if add.returncode != 0:
        return "compile_marker", (
            f"git add of compile marker(s) failed: {(add.stderr or add.stdout).strip()}"
        )
    staged = _git(repo, runner, "diff", "--cached", "--name-only", "--", *marker_paths)
    if staged.returncode == 0 and staged.stdout.strip():
        change_names = ", ".join(d.name for d in dirs)
        commit = _git(
            repo,
            runner,
            "commit",
            "-m",
            f"chore({change_names}): record compile marker",
        )
        if commit.returncode != 0:
            return "compile_marker", (
                f"commit of compile marker(s) failed: "
                f"{(commit.stderr or commit.stdout).strip()}"
            )
    return None, None


def _preflight_main(argv: list[str]) -> tuple[int, str]:
    """`preflight.main(argv)`, capturing whatever it printed to stdout and
    stderr. Returns `(exit_code, detail)`.

    `preflight.main()` can raise `SystemExit` rather than returning a code
    (argparse reports an invalid `--risk` choice that way) -- caught here,
    mirroring `_run_record_main`'s shape, so an invalid risk refuses cleanly
    instead of escaping as an uncaught `SystemExit` into
    `land_pr(LandRequest(...))`'s caller or `main()`'s exit-code/JSON
    contract. A string `SystemExit` code is kept as the detail; otherwise the
    detail is the captured stderr, falling back to the captured stdout when
    stderr is empty. The gate writes the common denial reason to stderr, so a
    stdout-only capture would lose it -- but a gate is free to write its
    failure to stdout, and a denial must carry it either way."""
    out = io.StringIO()
    err = io.StringIO()
    detail = ""
    try:
        with redirect_stdout(out), redirect_stderr(err):
            exit_code = preflight.main(argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            exit_code = exc.code
        elif exc.code:
            exit_code = 1
            detail = str(exc.code)
        else:
            exit_code = 0
    return exit_code, detail or err.getvalue().strip() or out.getvalue().strip()


def _run_preflight_and_labels(
    repo: Path,
    base_branch: str,
    risk: str,
    gates: Sequence[str],
    route: str,
    run_path: str | None,
) -> tuple[str | None, list[str], str | None]:
    """Preflight gate + labels -- see module docstring step 3. Returns
    `(refused_step, labels, detail)`, mirroring `_ensure_compile_markers`;
    labels are only meaningful when `refused_step` is None, and `detail`
    (None on success) carries the gate's own failure output on a refusal --
    whether the gate wrote it to stdout or to stderr.

    A `preflight.main()` exit of 0 does not guarantee a marker was written --
    `preflight._run()` has a real success path where tree state can't be
    recorded and it returns 0 without calling `write_marker()`. An unreadable
    marker is therefore refused (`"preflight"`), not read back as an empty,
    genuinely-no-labels-required pass.

    A marker's `state` must also match the CURRENT `preflight.tree_state()`
    before its labels are trusted -- mirrors `preflight.check()`'s own
    marker-freshness comparison (`if state is not None and marker is not
    None and marker.get("state") == state`), the same check the PreToolUse
    hook applies before honoring a marker's labels. Without it, a stale
    marker left on disk from an earlier preflight run in the same worktree
    (the normal condition after any prior run) is adopted verbatim -- the
    same stale-artifact shape step 2 already refuses for a stale *compile*
    marker, left open here for the *preflight* one. A refusal at either
    marker check carries its own cause-specific `detail`.

    The gate runs through `_preflight_main()`, whose in-process capture
    covers both streams and a `SystemExit` (argparse's invalid-`--risk`
    refusal) so the refusal detail is the gate's own output, never a bare
    `null`."""
    argv = ["run", "--repo", str(repo), "--risk", risk, "--target-branch", base_branch]
    if gates:
        argv += ["--gates", ",".join(gates)]
    if route:
        argv += ["--route", route]
    if run_path:
        argv += ["--run", run_path]
    exit_code, detail = _preflight_main(argv)
    if exit_code != 0:
        return "preflight", [], detail
    marker = preflight.read_marker(repo)
    if marker is None:
        return (
            "preflight",
            [],
            (
                "preflight gate passed but wrote no readable pass marker; cannot "
                "read back its labels"
            ),
        )
    state = preflight.tree_state(repo)
    if state is None or marker.get("state") != state:
        return (
            "preflight",
            [],
            (
                f"preflight pass marker is stale: marker state "
                f"{marker.get('state')!r} does not match current tree state {state!r}"
            ),
        )
    labels = list(marker.get("labels") or [])
    return None, labels, None


_GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$")


def _push_target(repo: Path, runner: Runner) -> tuple[str, str | None]:
    """Remote to push to, plus its GitHub `owner/repo` slug for `gh pr create
    -R`/`gh pr view -R`.

    Mirrors `workqueue/queue_triage.py`'s `_push_target()` (outside this
    task's declared scope to import from directly, so re-derived here
    against the same `git config`/`git remote` primitives rather than
    re-guessing the behavior). Honors `git config remote.pushDefault` -- the
    standard git knob for "I push to my fork, not upstream" -- and falls
    back to `("origin", None)` so `gh` infers the base repo from the local
    checkout the way an unconfigured caller always did. Without this,
    `land_pr()` always pushes to `origin`, which is what caused a real
    denied push in the incident `queue_triage._push_target()`'s docstring
    records (an `origin` that is the read-only upstream, with the fork
    configured as `remote.pushDefault`)."""
    cfg = _git(repo, runner, "config", "--get", "remote.pushDefault")
    remote = cfg.stdout.strip() if cfg.returncode == 0 else ""
    if not remote:
        return "origin", None
    url = _git(repo, runner, "remote", "get-url", remote)
    slug = None
    if url.returncode == 0:
        match = _GITHUB_SLUG_RE.search((url.stdout or "").strip())
        slug = match.group(1) if match else None
    return remote, slug


def _push(
    repo: Path,
    branch: str,
    remote: str,
    runner: Runner,
    detail_out: list[str] | None = None,
) -> str | None:
    """Push the branch -- see module docstring step 4. Returns a
    refused-step name on failure, else None.

    A git process failure (auth rejected, non-fast-forward, etc -- git ran
    and reported the push was rejected) is a genuine `"push"` refusal: the
    remote is provably untouched. A timeout or OSError mid-push cannot be
    classified the same way -- the server may have already accepted the ref
    update before the client's connection dropped, so the remote's state is
    unknown. That case returns `"push_ambiguous"` instead, so the caller can
    route it to `ceiling` (needs reconciliation) rather than a `refused`
    outcome that promises an untouched remote. On a genuine `"push"`
    refusal, git's own stderr (falling back to stdout) is appended to
    `detail_out` when the caller supplies one, so the caller never surfaces
    a bare `null` for a failure git already explained. A non-zero exit with
    nothing on either stream still appends a cause-identifying detail --
    a real `git push` can fail silently, and that must not degrade back to
    `detail=None`. Kept as an out-param rather than widening the return type
    so every existing caller/mock of this signature keeps working unchanged.

    Always pushes with an explicit `HEAD:<branch>` refspec rather than a
    bare `push`/`push -u remote branch`: a branch created via
    `git worktree add ... -b <branch> origin/dev` has its upstream tracking
    `origin/dev`, not `origin/<branch>`, so a bare `push` (which pushes to
    the configured upstream) would target the wrong remote branch. The
    explicit refspec pins the destination regardless of what upstream is
    configured."""
    cmd = ["git", "-C", str(repo), "push", "-u", remote, f"HEAD:{branch}"]
    try:
        result = runner(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return "push_ambiguous"
    if result.returncode == 0:
        return None
    if detail_out is not None:
        detail = (result.stderr or result.stdout or "").strip()
        detail_out.append(detail or f"git push to {remote} failed: (no output)")
    return "push"


def open_or_update_pull_request(
    repo: Path,
    base_branch: str,
    head_branch: str,
    title: str,
    body: str,
    risk: str,
    labels: Sequence[str] | None,
    route: str,
    runner: Runner,
    base_slug: str | None = None,
    gates: Sequence[str] = (),
) -> dict[str, Any]:
    """Find-or-create the PR -- see module docstring step 5. Returns
    `{"pr_url", "pr_number", "refused_step", "detail"}`; `pr_url`/`pr_number`
    are None only when `refused_step` is set.

    `labels` is the preflight pass marker's label set when the caller ran the
    gate (`land_pr()` step 3). A caller with no marker of its own -- the
    orchestrator's group-PR step, whose integration branch never runs
    `worktrail-preflight` -- passes `labels=None` plus `risk`/`gates`/`route`,
    and the labels are computed here with `pre_pr_gate.resolve_pr_labels()`,
    the same function the marker itself is written from. Either way the label
    computation and the create/update guard are one implementation
    (design.md D6); no caller assembles `--label` flags of its own.

    `base_slug` (from `_push_target()`), when set, is passed as `gh ... -R
    <slug>` on the lookup, create, and update (`pr edit`) calls below --
    without it, `gh` infers the target repo from the current checkout's
    default remote, which is wrong when `head_branch` was pushed to a
    non-default remote (a fork via `remote.pushDefault`; see
    `_push_target()`).

    Shared with `orchestrator/integrate.py`'s group-PR open/update step
    (design.md D6) -- this is the only place a `gh pr create` literal for a
    non-sandbox caller may appear (see
    `test_pr_creation_callsite_enforcement_coverage.py`)."""
    if labels is None:
        labels, _eligible, _reason = pre_pr_gate.resolve_pr_labels(
            repo, load_policy(repo), risk, list(gates), base_branch, route=route or None
        )
    view_args = ["pr", "view", head_branch, "--json", "url,number,state,labels"]
    if base_slug:
        view_args += ["-R", base_slug]
    view = _gh(repo, runner, *view_args)
    if view.returncode == 0:
        try:
            data = json.loads(view.stdout)
        except json.JSONDecodeError:
            data = {}
        if data.get("state") == "OPEN":
            pr_url = data.get("url")
            pr_number = data.get("number")
            # Ensure the preflight-computed risk/no-automerge labels land on
            # the existing PR via the shared helpers rather than a second
            # label-application implementation -- literal reuse of
            # `ensure_pr_risk_label()` exactly as the AC names it (unmodified
            # signature -- no `runner`), accepting that this one call falls
            # through to a live `subprocess.run` rather than editing
            # `pr_labels.py`, a file outside this task's declared scope.
            # The post-mutation verification below (which DOES use the
            # injected runner, via `_gh()`) is what actually confirms the
            # label landed, so this call's own live subprocess use has no
            # bearing on test isolation or correctness -- only on whether a
            # live `gh` binary is available when this branch executes.
            risk_label = next(
                (label for label in labels if label.startswith("go:risk-")), None
            )
            try:
                if risk_label is not None:
                    pr_labels.ensure_pr_risk_label(
                        str(repo), pr_url, risk_label.removeprefix("go:risk-")
                    )
                pr_labels.ensure_pr_no_automerge_label(
                    str(repo),
                    pr_url,
                    "go:no-automerge" not in labels,
                    runner=runner,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                # `pr_labels._run_gh_cmd()` does not catch these itself --
                # same reasoning as the `gh pr create` guard below: this
                # fires after `_push()` already succeeded, at exactly the
                # point the module docstring promises is reported as
                # `ceiling`, not raised out of `land_pr()` uncaught.
                return {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "refused_step": "pr_update",
                    "detail": f"label application failed for PR {pr_url}: {exc}",
                }
            # `gh pr edit --title/--body` (unlike `--add-label`) does not
            # touch classic-Projects fields, so the GraphQL-mutation failure
            # `_add_label()`/`pr_labels` avoid does not apply here.
            edit_args = [
                "pr",
                "edit",
                str(pr_number),
                "--title",
                title,
                "--body",
                body,
            ]
            if base_slug:
                edit_args += ["-R", base_slug]
            edit_result = _gh(repo, runner, *edit_args)
            # Every mutation above is fire-and-forget from a return-value
            # standpoint (the shared label helpers can't distinguish
            # "already correct" from "gh call failed" from their None
            # return), so verify the actual post-mutation label state
            # instead of trusting the calls succeeded (Requirement: labels
            # applied on create AND update; Requirement: standard PR body).
            verify = _gh(repo, runner, "pr", "view", pr_url, "--json", "labels")
            verified_labels: list[str] = []
            if verify.returncode == 0:
                try:
                    verified_labels = [
                        entry.get("name", "")
                        for entry in (json.loads(verify.stdout).get("labels") or [])
                    ]
                except json.JSONDecodeError:
                    verified_labels = []
            # `ensure_pr_risk_label()` is deliberately add-only: it leaves a
            # PRE-EXISTING, DIFFERENT go:risk-* label in place rather than
            # correcting it, so a mismatched (not missing) risk label is
            # distinguished from a genuine failure -- it is reported, not
            # silently accepted as `landed` (Requirement: labels applied on
            # update) and not treated identically to a real failure. Every
            # OTHER computed label (e.g. go:no-automerge, which its ensure_*
            # helper does guarantee when required) needs an exact match.
            wanted_risk = next(
                (label for label in labels if label.startswith("go:risk-")), None
            )
            wanted_other = [
                label for label in labels if not label.startswith("go:risk-")
            ]
            risk_mismatch: str | None = None
            missing = [label for label in wanted_other if label not in verified_labels]
            if wanted_risk is not None and wanted_risk not in verified_labels:
                if any(label.startswith("go:risk-") for label in verified_labels):
                    risk_mismatch = (
                        f"PR carries a different risk label than computed "
                        f"({wanted_risk!r} wanted, present: "
                        f"{[l for l in verified_labels if l.startswith('go:risk-')]!r}); "
                        "ensure_pr_risk_label() is add-only by contract and does "
                        "not correct an existing label"
                    )
                else:
                    missing.append(wanted_risk)
            if edit_result.returncode != 0 or missing:
                return {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "refused_step": "pr_update",
                    "detail": (
                        f"failed to update existing PR {pr_url}: gh pr edit "
                        f"exit={edit_result.returncode}, missing labels={missing}"
                    ),
                }
            if risk_mismatch is not None:
                return {
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "refused_step": "risk_label_mismatch",
                    "detail": risk_mismatch,
                }
            return {
                "pr_url": pr_url,
                "pr_number": pr_number,
                "refused_step": None,
                "detail": None,
            }

    cmd = [
        "gh",
        "pr",
        "create",
        "--base",
        base_branch,
        "--head",
        head_branch,
        "--title",
        title,
        "--body",
        body,
    ]
    if base_slug:
        cmd += ["-R", base_slug]
    for label in labels:
        cmd += ["--label", label]
    try:
        result = pr_labels._run_gh_cmd(cmd, str(repo), runner)
    except (OSError, subprocess.TimeoutExpired) as exc:
        # Unlike every other `gh` call in this module (routed through `_gh()`,
        # which catches exactly this), a raised exception here would escape
        # `open_or_update_pull_request()` uncaught -- at exactly the point the
        # module docstring promises is reported as `ceiling`, not raised:
        # `_push()` has already succeeded, so the branch is on the remote.
        return {
            "pr_url": None,
            "pr_number": None,
            "refused_step": "pr_create",
            "detail": f"gh pr create failed for branch {head_branch}: {exc}",
        }
    out = (
        (result.stdout or result.stderr).strip().splitlines()[-1]
        if (result.stdout or result.stderr)
        else "(no output)"
    )
    if result.returncode != 0 or not out.startswith("http"):
        return {
            "pr_url": None,
            "pr_number": None,
            "refused_step": "pr_create",
            "detail": f"gh pr create failed for branch {head_branch}: {out}",
        }

    number_result = _gh(repo, runner, "pr", "view", out, "--json", "number")
    pr_number = None
    if number_result.returncode == 0:
        try:
            pr_number = json.loads(number_result.stdout).get("number")
        except json.JSONDecodeError:
            pr_number = None
    return {
        "pr_url": out,
        "pr_number": pr_number,
        "refused_step": None,
        "detail": None,
    }


def _run_record_main(argv: list[str]) -> tuple[int, str, str]:
    """`run_record.main(argv)`, capturing whatever it printed to stdout and
    stderr. Returns `(exit_code, stdout, detail)`.

    `run_record.main()` can raise `SystemExit` rather than returning a code
    (e.g. via argparse, or an explicit `sys.exit("...")`) -- caught here so a
    run-record write failure always surfaces as a nonzero `exit_code` the
    caller can act on, never an uncaught exception that skips the outcome
    classification entirely (Requirement: run record is completed with a
    real state). A string `SystemExit` code (how `run_record` reports e.g.
    a scope-completeness gate refusal) is kept as `detail`; otherwise the
    detail is the captured stderr, falling back to the captured stdout when
    stderr is empty. `run_record` writes the common failure reason to
    stderr, so a stdout-only capture would lose it -- but it is free to
    write its failure to stdout, and a plain nonzero return reaches the
    same expression, so a failed write carries its message either way."""
    out = io.StringIO()
    err = io.StringIO()
    detail = ""
    try:
        with redirect_stdout(out), redirect_stderr(err):
            exit_code = run_record_module.main(argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            exit_code = exc.code
        elif exc.code:
            exit_code = 1
            detail = str(exc.code)
        else:
            exit_code = 0
    return (
        exit_code,
        out.getvalue(),
        detail or err.getvalue().strip() or out.getvalue().strip(),
    )


def _ensure_run_record(
    repo: Path,
    route: str,
    risk: str,
    request_summary: str,
    run_path: str | None,
) -> str | None:
    """Start a run record for a caller that has none -- see module docstring
    step 6. Returns the (possibly newly-started) run-record path, or None if
    starting one failed."""
    if run_path:
        return run_path
    argv = [
        "start",
        "--repo",
        str(repo),
        "--route",
        route,
        "--risk",
        risk,
        "--request",
        request_summary,
    ]
    exit_code, out, _ = _run_record_main(argv)
    if exit_code != 0:
        return None
    try:
        return json.loads(out.strip().splitlines()[-1]).get("path")
    except (json.JSONDecodeError, IndexError):
        return None


def _is_transient_check(name: str, log_excerpt: str) -> bool:
    if any(marker in name for marker in _TRANSIENT_CHECK_NAME_MARKERS):
        return True
    return any(marker in log_excerpt for marker in _TRANSIENT_LOG_MARKERS)


def _log_excerpt(
    repo: Path, runner: Runner, run_id: str, base_slug: str | None = None
) -> str:
    result = _gh(
        repo, runner, "run", "view", run_id, "--log-failed", base_slug=base_slug
    )
    if result.returncode != 0:
        return ""
    lines = result.stdout.splitlines()
    return "\n".join(lines[-_LOG_EXCERPT_LINES:])


def _checks_registered(
    repo: Path,
    pr_number: int,
    runner: Runner,
    base_slug: str | None = None,
    required_contexts: list[str] | None = None,
) -> bool | None:
    """Whether the checks the watch must observe exist for the PR yet.

    Without `required_contexts` (None or empty -- the branch has no required
    contexts configured, or they could not be resolved): `True` if `gh pr
    checks` succeeds (something is reported, pending or not). `False` only
    when `gh` explicitly reports none (the specific "no checks reported"
    message) -- a real, informative negative. `None` when the query failed
    for some OTHER reason (network/auth/malformed response): not informative
    either way, so the caller should proceed to the normal watch loop rather
    than waiting on a signal that isn't coming.

    With `required_contexts`, "registered" means every one of those contexts
    is among the reported check names. A reported set that is missing any of
    them is the same informative negative as "no checks reported": the checks
    that actually gate the merge have not shown up yet, so settling on what
    *is* reported would pass a PR whose required CI was never observed. An
    unparseable response is still `None`.
    """
    result = _gh(
        repo,
        runner,
        "pr",
        "checks",
        str(pr_number),
        "--json",
        "name",
        base_slug=base_slug,
    )
    if result.returncode == 0:
        if not required_contexts:
            return True
        try:
            rows = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(rows, list):
            return None
        reported = {str(r.get("name", "")) for r in rows if isinstance(r, dict)}
        return all(context in reported for context in required_contexts)
    if _NO_CHECKS_STDERR_MARKER in (result.stderr or "").lower():
        return False
    return None


def _watch_ci(
    repo: Path,
    pr_number: int,
    watch_timeout_s: int,
    runner: Runner,
    heartbeat: Callable[[], None] | None = None,
    base_slug: str | None = None,
    required_contexts: list[str] | None = None,
) -> dict[str, Any]:
    """CI watch -- ci-watch-loop.md cases 1/2/3/5, implemented in code (see
    module docstring step 7 / design.md D7). Returns `{"settled": bool,
    "failing_checks": [...], "log_excerpt": str, "budget_exhausted": bool}`.

    Gives "no checks reported yet" a separate grace period before entering
    the main watch loop below -- see `_NO_CHECKS_STDERR_MARKER`'s
    module-level comment. Its length scales with `watch_timeout_s` via
    `_no_checks_grace_attempts`. If checks still haven't registered once that
    grace period is spent, this is reported as `budget_exhausted` (->
    `ceiling`, needs reconciliation) -- NOT `settled: True` -- carrying an
    extra `"checks_unregistered": True` marker so the caller can tell it
    apart from the main watch loop's own budget exhaustion. Checks that are merely slow to
    register (a real, common race right after `gh pr create`) are
    indistinguishable from a genuinely CI-less repo/branch from inside this
    function; reporting the former as a clean pass would land a PR whose CI
    was never actually observed (Requirement: CI watch runs to a classified
    terminal outcome) -- the exact PR #902 shape this module exists to
    close. A human/retry (ceiling), not a guessed pass, is the safe default
    here.

    `heartbeat`, when given, is called once per poll/watch iteration so the
    ledger watcher stays fresh across a watch longer than one heartbeat
    window (each `gh pr checks --watch` re-issue may run `watch_timeout_s`).
    """
    settled_merged = {
        "settled": True,
        "failing_checks": [],
        "log_excerpt": "",
        "budget_exhausted": False,
    }

    for _ in range(_no_checks_grace_attempts(watch_timeout_s)):
        if heartbeat:
            heartbeat()
        if _pr_is_merged(repo, pr_number, runner, base_slug):
            return settled_merged
        registered = _checks_registered(
            repo, pr_number, runner, base_slug, required_contexts
        )
        if registered is not False:
            break
        time.sleep(_NO_CHECKS_POLL_INTERVAL_S)
    else:
        return {
            "settled": False,
            "failing_checks": [],
            "log_excerpt": "",
            "budget_exhausted": True,
            "checks_unregistered": True,
        }

    reruns = 0
    for _ in range(WATCH_REISSUE_MAX + 1):
        if heartbeat:
            heartbeat()
        # A MERGED PR is terminal regardless of what its check-runs still
        # report. Auto-merge can land a PR seconds after creation while a
        # stale check-run stays `pending` forever, and `gh pr checks --watch
        # --fail-fast` never returns on a pending check -- so without this
        # the loop burns every re-issue of the watch budget (15+ min on the
        # defaults) waiting on a merge that already happened. Observed on
        # sync PR #1272 (behindthedash/worktrail, 2026-09-19): merged 22s
        # after creation, `auto-merge` check-run pending indefinitely, run
        # go-20260918-212932 killed by hand after 15 min. Re-checked on every
        # re-poll, not just at entry, because the merge routinely lands
        # *during* a watch.
        if _pr_is_merged(repo, pr_number, runner, base_slug):
            return settled_merged
        watch = _gh(
            repo,
            runner,
            "pr",
            "checks",
            str(pr_number),
            "--watch",
            "--fail-fast",
            timeout=watch_timeout_s,
            base_slug=base_slug,
        )
        if watch.returncode == 0:
            # A clean watch exit only settles once the required contexts are
            # actually present. `gh pr checks --watch` exits 0 over whatever
            # subset is registered at the time, so a required context that has
            # not been created yet would otherwise read as a pass.
            if (
                _checks_registered(
                    repo, pr_number, runner, base_slug, required_contexts
                )
                is not False
            ):
                return {
                    "settled": True,
                    "failing_checks": [],
                    "log_excerpt": "",
                    "budget_exhausted": False,
                }
            continue

        checks = _gh(
            repo,
            runner,
            "pr",
            "checks",
            str(pr_number),
            "--json",
            "name,bucket,workflowRunId",
            base_slug=base_slug,
        )
        if checks.returncode != 0:
            continue
        try:
            rows = json.loads(checks.stdout)
        except json.JSONDecodeError:
            rows = []
        failing = [r for r in rows if r.get("bucket") == "fail"]
        if not failing:
            continue

        transient = []
        real = []
        for row in failing:
            run_id = str(row.get("workflowRunId") or "")
            excerpt = _log_excerpt(repo, runner, run_id, base_slug) if run_id else ""
            if _is_transient_check(row.get("name", ""), excerpt):
                transient.append(row)
            else:
                real.append((row, excerpt))

        if real:
            excerpt = real[0][1]
            return {
                "settled": False,
                "failing_checks": [r.get("name", "") for r, _ in real],
                "log_excerpt": excerpt,
                "budget_exhausted": False,
            }

        for row in transient:
            run_id = str(row.get("workflowRunId") or "")
            if run_id and reruns < TRANSIENT_RERUN_MAX:
                _gh(
                    repo,
                    runner,
                    "run",
                    "rerun",
                    run_id,
                    "--failed",
                    base_slug=base_slug,
                )
                reruns += 1

    return {
        "settled": False,
        "failing_checks": [],
        "log_excerpt": "",
        "budget_exhausted": True,
    }


def _pr_is_merged(
    repo: Path, pr_number: int, runner: Runner, base_slug: str | None = None
) -> bool:
    """Ceiling-exit re-check -- design.md D4. Returns True only when `gh pr
    view` succeeds, parses, and reports `state == "MERGED"`."""
    result = _gh(
        repo,
        runner,
        "pr",
        "view",
        str(pr_number),
        "--json",
        "state",
        base_slug=base_slug,
    )
    if result.returncode != 0:
        return False
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    return data.get("state") == "MERGED"


def _outstanding_required_contexts(
    status: dict[str, Any], required_contexts: list[str] | None
) -> list[str]:
    """The required contexts that have not reached a terminal result in
    `status["statusCheckRollup"]` yet -- either absent from the rollup, or
    present with no `conclusion` and a pending/queued/in-progress `state`.
    Names are normalised the way `_merge_state_guard` normalises them
    (`name` falling back to `context`)."""
    if not required_contexts:
        return []
    terminal: set[str] = set()
    nonterminal: set[str] = set()
    for entry in status.get("statusCheckRollup") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("context")
        if not name:
            continue
        conclusion = entry.get("conclusion")
        state = entry.get("state")
        if conclusion or (
            state and str(state).upper() not in _NONTERMINAL_CHECK_STATES
        ):
            terminal.add(name)
        else:
            nonterminal.add(name)
    # Duplicate names do occur -- `_merge_state_guard`'s CANCELLED/SUCCESS
    # rerun handling leaves a stale terminal entry beside the queued re-run
    # it triggered -- so a name counts as reported only when EVERY entry
    # carrying it is terminal.
    return [c for c in required_contexts if c not in terminal or c in nonterminal]


def _required_contexts_reported(
    status: dict[str, Any], required_contexts: list[str] | None
) -> bool:
    """Whether every required context has reported a terminal result.
    Vacuously `True` when there are no required contexts (None or empty):
    nothing is being waited on, so BLOCKED is classified as before."""
    return not _outstanding_required_contexts(status, required_contexts)


def _merge_state_guard(
    repo: Path, pr_number: int, runner: Runner, base_slug: str | None = None
) -> dict[str, Any]:
    """Merge-state guard -- design.md D7. Returns the settled `gh pr view`
    JSON payload (possibly after up to `MERGE_STATE_RERUN_MAX` reruns of a
    CANCELLED/SUCCESS same-name check pair)."""
    reruns = 0
    while True:
        status = _gh(
            repo,
            runner,
            "pr",
            "view",
            str(pr_number),
            "--json",
            "state,mergedAt,autoMergeRequest,headRefOid,mergeStateStatus,"
            "statusCheckRollup",
            base_slug=base_slug,
        )
        if status.returncode != 0:
            return {}
        try:
            data = json.loads(status.stdout)
        except json.JSONDecodeError:
            return {}
        if data.get("mergeStateStatus") != "BLOCKED" or reruns >= MERGE_STATE_RERUN_MAX:
            return data

        rollup = data.get("statusCheckRollup") or []
        by_name: dict[str, list[str]] = {}
        for entry in rollup:
            name = entry.get("name") or entry.get("context")
            state = entry.get("conclusion") or entry.get("state")
            if name:
                by_name.setdefault(name, []).append(state)
        pair_found = False
        for entry in rollup:
            name = entry.get("name") or entry.get("context")
            state = entry.get("conclusion") or entry.get("state")
            states = by_name.get(name, [])
            if state == "CANCELLED" and "SUCCESS" in states:
                database_id = entry.get("databaseId")
                if database_id:
                    _gh(
                        repo,
                        runner,
                        "run",
                        "rerun",
                        str(database_id),
                        base_slug=base_slug,
                    )
                    pair_found = True
        if not pair_found:
            return data
        reruns += 1


def _review_thread_gate(
    repo: Path,
    pr_number: int,
    run_path: str | None,
    runner: Runner,
    base_slug: str | None = None,
) -> dict[str, Any]:
    """Review-thread gate -- design.md D7. Thin pass-through to
    `check_review_threads.check`. `check()` otherwise derives `owner/name`
    from the `origin` remote, which on a fork checkout is the upstream, so
    the push-target `base_slug` is split and passed explicitly."""
    owner, name = base_slug.split("/", 1) if base_slug else (None, None)
    return check_review_threads.check(
        repo,
        pr_number,
        Path(run_path) if run_path else None,
        owner=owner,
        name=name,
        runner=runner,
    )


def _automerge_mechanism(status: dict[str, Any]) -> str:
    auto = status.get("autoMergeRequest")
    if not auto:
        return "no auto-merge armed"
    enabled_by = (auto.get("enabledBy") or {}).get("login", "unknown")
    method = auto.get("mergeMethod", "unknown")
    return f"auto-merge armed ({method}) by {enabled_by}"


def _finish_or_checkpoint(
    run_path: str,
    status_value: str,
    pr_url: str,
    merge_result: str,
    checkpoint: bool,
    pipeline_owns_record: bool = False,
    request_summary: str = "",
    scope_evidence: str = "",
) -> tuple[bool, str]:
    """Finish the run record, or (checkpoint mode, all-pass case only)
    append a decision instead -- design.md D7's checkpoint substitution.

    When the pipeline itself started the record (`pipeline_owns_record`,
    i.e. the caller passed `run=None` and step 6 started one), nobody else
    ever appends a scope-review entry to it, so `finish`'s scope-completeness
    gate would refuse an otherwise clean landing. The pipeline therefore
    records its own single `complete` scope-review item (the request summary,
    evidenced by the landed commit/branch/PR) before finishing -- non-
    checkpoint mode only, since checkpoint mode never finishes.

    Returns `(ok, detail)`: whether the write succeeded, plus whatever
    `run_record` reported on failure, so a caller reporting `outcome=
    "landed"` can downgrade instead of reporting success on a run record
    that was never actually completed (Requirement: run record is completed
    with a real state). A failed scope-review append fails exactly like a
    failed finish."""
    if checkpoint:
        exit_code, _, detail = _run_record_main(
            [
                "append",
                run_path,
                "decisions",
                f"{status_value}: {merge_result}",
            ]
        )
        return exit_code == 0, detail
    if pipeline_owns_record:
        exit_code, _, detail = _run_record_main(
            [
                "scope-review",
                run_path,
                "--item",
                request_summary,
                "--status",
                "complete",
                "--evidence",
                scope_evidence,
            ]
        )
        if exit_code != 0:
            return False, detail
    exit_code, _, detail = _run_record_main(
        [
            "finish",
            run_path,
            "--status",
            status_value,
            "--pr",
            pr_url,
            "--merge-result",
            merge_result,
        ]
    )
    return exit_code == 0, detail


def _register_pr(
    repo: Path, request: LandRequest, pr_url: str, branch: str | None
) -> str | None:
    """Register `pr_url` in the shared PR ledger. Returns an error detail on
    failure, None on success. Upsert semantics: a resumed or re-invoked
    landing re-registers the same URL into the same single entry."""
    try:
        pr_ledger.register(
            pr_url,
            repo,
            branch=branch,
            session_id=request.session_id,
            run_id=request.run,
            source="land_pr",
        )
    except (pr_ledger.LedgerError, OSError) as exc:
        return f"PR ledger registration failed for {pr_url}: {exc}"
    return None


def _ledger_heartbeat(pr_url: str) -> None:
    """Best-effort: a missed heartbeat only means the sweep may file a
    (deduplicated) recovery brief early; it never changes the outcome."""
    try:
        pr_ledger.heartbeat(pr_url)
    except (pr_ledger.LedgerError, OSError):
        pass


def _ledger_unwatch(pr_url: str) -> None:
    try:
        pr_ledger.unwatch(pr_url)
    except (pr_ledger.LedgerError, OSError):
        pass


def _resume_state(
    repo: Path, request: LandRequest, runner: Runner
) -> dict[str, Any] | None:
    """Step 0 -- see module docstring. Detect the "this commit is already
    pushed and already has a PR" shape, so a re-invocation after a crash or
    a timeout resumes at step 5 instead of re-running steps 1-4 against work
    that is already on the remote.

    Every probe declines (returns None) on anything less than an
    unambiguous hit -- nonzero exit, timeout/OSError (already folded into a
    nonzero exit by `_git()`/`_gh()`), or output that does not parse. A
    decline costs only the full pipeline running as it always did, whereas a
    false hit would skip the commit/compile-marker/preflight gates on work
    that never passed them."""
    status = _git(repo, runner, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        return None
    branch = _current_branch(repo, runner)
    if not branch:
        return None
    push_remote, base_slug = _push_target(repo, runner)
    ls_remote = _git(repo, runner, "ls-remote", push_remote, f"refs/heads/{branch}")
    if ls_remote.returncode != 0:
        return None
    remote_line = (ls_remote.stdout or "").strip().splitlines()
    if not remote_line:
        return None
    remote_sha = remote_line[0].split()[0] if remote_line[0].split() else ""
    head = _git(repo, runner, "rev-parse", "HEAD")
    if head.returncode != 0:
        return None
    head_sha = head.stdout.strip()
    if not head_sha or not remote_sha or remote_sha != head_sha:
        return None
    view_args = ["pr", "view", branch, "--json", "url,number,state"]
    if base_slug:
        view_args += ["-R", base_slug]
    view = _gh(repo, runner, *view_args)
    if view.returncode != 0:
        return None
    try:
        data = json.loads(view.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    pr_url = data.get("url")
    pr_number = data.get("number")
    state = data.get("state")
    if not pr_url or not pr_number or not state:
        return None
    return {
        "branch": branch,
        "base_slug": base_slug,
        "head_sha": head_sha,
        "pr_url": pr_url,
        "pr_number": pr_number,
        "state": state,
    }


def land_pr(request: LandRequest) -> LandOutcome:
    """Run the full pipeline for `request`. See module docstring for the
    ordered steps this composes."""
    repo = Path(request.repo).resolve()
    runner = request.runner

    if request.route not in _VALID_ROUTES:
        return LandOutcome(
            outcome="refused",
            refused_step="route",
            detail=f"route {request.route!r} is not one of {sorted(_VALID_ROUTES)}",
        )

    resume = _resume_state(repo, request, runner)
    if resume is not None:
        if resume["state"] == "MERGED":
            # Nothing left to gate, push, or watch: the work is on the base
            # branch already. Record it and finish, never reaching
            # `open_or_update_pull_request` (which would try to create a
            # second PR for a branch whose PR is closed-by-merge).
            run_path = _ensure_run_record(
                repo, request.route, request.risk, request.request_summary, request.run
            )
            if run_path is None:
                return LandOutcome(
                    outcome="ceiling",
                    pr_url=resume["pr_url"],
                    pr_number=resume["pr_number"],
                    final_status="failed_recoverable",
                    merge_result="run record could not be started; PR is already merged",
                    detail="run_record start failed",
                )
            _run_record_main(["set", run_path, "pull_request", resume["pr_url"]])
            merge_result = "pull request was already merged before this invocation"
            recorded, detail = _finish_or_checkpoint(
                run_path,
                "completed_and_merged",
                resume["pr_url"],
                merge_result,
                request.checkpoint,
                request.run is None,
                request.request_summary,
                f"{resume['head_sha']} on {resume['branch']} -> {resume['pr_url']}",
            )
            if not recorded:
                return LandOutcome(
                    outcome="ceiling",
                    pr_url=resume["pr_url"],
                    pr_number=resume["pr_number"],
                    run=run_path,
                    final_status="failed_recoverable",
                    merge_result="PR merged but run record could not be completed",
                    detail=detail,
                )
            return LandOutcome(
                outcome="landed",
                pr_url=resume["pr_url"],
                pr_number=resume["pr_number"],
                run=run_path,
                final_status="completed_and_merged",
                merge_result=merge_result,
            )
        if resume["state"] != "OPEN":
            # Closed without merging: re-opening or creating a replacement PR
            # is a human decision, not something this pipeline may make.
            return LandOutcome(
                outcome="ceiling",
                pr_url=resume["pr_url"],
                pr_number=resume["pr_number"],
                run=request.run,
                refused_step="pr_closed",
                detail=(
                    f"pull request {resume['pr_url']} for branch "
                    f"{resume['branch']} is CLOSED without being merged"
                ),
            )
        branch = resume["branch"]
        base_slug = resume["base_slug"]
        labels, _eligible, _reason = pre_pr_gate.resolve_pr_labels(
            repo,
            load_policy(repo),
            request.risk,
            list(request.gates),
            request.base_branch,
            route=request.route or None,
        )
        gate_evidence = (
            "worktrail-preflight run: not re-run -- the commit under this "
            "branch is already pushed and already has an open pull request "
            "(resumed run); the gate ran before that push"
        )
    else:
        refused, detail = _commit_pending(repo, request.commit_message, runner)
        if refused:
            return LandOutcome(outcome="refused", refused_step=refused, detail=detail)

        refused, detail = _ensure_compile_markers(repo, request.base_branch, runner)
        if refused:
            return LandOutcome(outcome="refused", refused_step=refused, detail=detail)

        refused, labels, detail = _run_preflight_and_labels(
            repo,
            request.base_branch,
            request.risk,
            request.gates,
            request.route,
            request.run,
        )
        if refused:
            return LandOutcome(outcome="refused", refused_step=refused, detail=detail)

        branch = _current_branch(repo, runner)
        if not branch:
            return LandOutcome(
                outcome="refused", refused_step="push", detail="no current branch"
            )
        push_remote, base_slug = _push_target(repo, runner)
        push_detail: list[str] = []
        refused = _push(repo, branch, push_remote, runner, push_detail)
        if refused == "push_ambiguous":
            # A timeout/OSError mid-push means the server may already have
            # accepted the ref update -- the remote's state cannot be trusted as
            # untouched, so this cannot be reported as `refused` (see `_push`
            # docstring). Needs reconciliation, not a clean retry.
            #
            # This fires before step 6 (`_ensure_run_record`), so only a
            # CALLER-supplied `request.run` names an existing record to finish
            # here -- `run=None` genuinely has nothing to finish yet (starting a
            # fresh one here just to immediately fail it would misrepresent a
            # run that never got past step 4).
            merge_result = "push timed out or errored; remote state unknown"
            if request.run:
                _run_record_main(
                    [
                        "finish",
                        request.run,
                        "--status",
                        "failed_recoverable",
                        "--merge-result",
                        merge_result,
                    ]
                )
            return LandOutcome(
                outcome="ceiling",
                run=request.run,
                refused_step=refused,
                final_status="failed_recoverable",
                merge_result=merge_result,
                detail="push result ambiguous -- verify remote branch state before retrying",
            )
        if refused:
            return LandOutcome(
                outcome="refused",
                refused_step=refused,
                detail=push_detail[0]
                if push_detail
                else f"git push to {push_remote} failed: (no output)",
            )
        gate_evidence = "worktrail-preflight run: PASS"

    body = render_pr_body(
        summary=request.summary,
        route=request.route,
        epic_feature_spec=request.spec_lineage or "none",
        gate_evidence=gate_evidence,
        risk=request.risk,
        labels=labels,
        automerge_recommendation="eligible"
        if "go:no-automerge" not in labels
        else "ineligible",
        fold_ins=request.fold_ins,
    )
    pr_result = open_or_update_pull_request(
        repo,
        request.base_branch,
        branch,
        request.title,
        body,
        request.risk,
        labels,
        request.route,
        runner,
        base_slug=base_slug,
    )
    if pr_result["refused_step"]:
        # Not `refused`: the branch is already pushed at this point, so the
        # remote is already mutated and a plain `refused` (which promises an
        # untouched remote) would misrepresent that -- see module docstring.
        #
        # `pr_url`/`pr_number` ARE populated on both failure modes here
        # (`pr_update`, `risk_label_mismatch`) -- the PR was found OPEN (or
        # just created) on the remote, so a caller (e.g. task 2.1's
        # claim+close-on-any-outcome-with-a-pr_url path) must not lose track
        # of it. Same caller-supplied-run-only finishing rule as
        # `push_ambiguous` above -- this also fires before step 6.
        #
        # The PR is open on the remote, so it is registered in the ledger
        # here too: the sweep, not this returning process, is what will
        # notice it later. A ledger failure is folded into the detail --
        # the outcome is already a ceiling.
        detail = pr_result["detail"]
        if pr_result["pr_url"]:
            ledger_err = _register_pr(repo, request, pr_result["pr_url"], branch)
            if ledger_err:
                detail = f"{detail}; {ledger_err}"
        if request.run:
            _run_record_main(
                [
                    "finish",
                    request.run,
                    "--status",
                    "failed_recoverable",
                    "--pr",
                    pr_result["pr_url"] or "",
                    "--merge-result",
                    detail or "",
                ]
            )
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_result["pr_url"],
            pr_number=pr_result["pr_number"],
            labels=labels,
            run=request.run,
            refused_step=pr_result["refused_step"],
            final_status="failed_recoverable",
            merge_result=detail,
            detail=detail,
        )
    pr_url = pr_result["pr_url"]
    pr_number = pr_result["pr_number"]

    # Step 5b: durable ledger registration, before the run record and before
    # the watch -- the PR exists on the remote from this point on, and the
    # sweep must be able to find it even if nothing below ever runs.
    ledger_err = _register_pr(repo, request, pr_url, branch)
    if ledger_err:
        # The ledger write failed, so the run record is the only place left
        # that can name this open PR: start one for a pipeline-owned landing
        # (`run=None`) rather than leaving the PR recorded nowhere, write the
        # URL into it, and finish it as recoverable. A refused finish (the
        # pipeline-owned record has no scope-review entry, so the gate may
        # decline) is folded into the detail -- the outcome is already a
        # ceiling, and the started record still carries `pull_request`.
        detail = ledger_err
        failed_run = _ensure_run_record(
            repo, request.route, request.risk, request.request_summary, request.run
        )
        if failed_run:
            _run_record_main(["set", failed_run, "pull_request", pr_url])
            finish_exit, _, finish_detail = _run_record_main(
                [
                    "finish",
                    failed_run,
                    "--status",
                    "failed_recoverable",
                    "--pr",
                    pr_url or "",
                    "--merge-result",
                    ledger_err,
                ]
            )
            if finish_exit != 0 and finish_detail:
                detail = f"{detail}; run record not finished: {finish_detail}"
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=failed_run or request.run,
            refused_step="pr_ledger",
            final_status="failed_recoverable",
            merge_result="PR open but not registered in the PR ledger",
            detail=detail,
        )

    run_path = _ensure_run_record(
        repo, request.route, request.risk, request.request_summary, request.run
    )
    if run_path is None:
        # The branch is pushed and the PR is open, but no run record exists
        # to track it -- can't complete a run record that was never created
        # (Requirement: run record is completed with a real state), so this
        # can't be reported as `landed`.
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            final_status="failed_recoverable",
            merge_result="run record could not be started; PR is open but unrecorded",
            detail="run_record start failed",
        )
    pipeline_owns_record = request.run is None and run_path is not None
    head = _git(repo, runner, "rev-parse", "HEAD")
    head_sha = head.stdout.strip() if head.returncode == 0 else "HEAD"
    scope_evidence = f"{head_sha} on {branch} -> {pr_url}"
    set_exit, _, _ = _run_record_main(["set", run_path, "pull_request", pr_url])
    if set_exit != 0:
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="failed_recoverable",
            merge_result="run record failed to record the opened PR",
            detail="run_record set pull_request failed",
        )

    required_contexts = (
        automerge_preflight.required_status_check_contexts(
            base_slug, request.base_branch, runner
        )
        if base_slug
        else None
    )

    if pr_number:
        _ledger_heartbeat(pr_url)
        try:
            watch = _watch_ci(
                repo,
                pr_number,
                request.watch_timeout_s,
                runner,
                heartbeat=lambda: _ledger_heartbeat(pr_url),
                base_slug=base_slug,
                required_contexts=required_contexts,
            )
        finally:
            _ledger_unwatch(pr_url)
    else:
        watch = {
            "settled": False,
            "failing_checks": [],
            "log_excerpt": "",
            "budget_exhausted": True,
        }

    if (
        watch["budget_exhausted"]
        and pr_number
        and _pr_is_merged(repo, pr_number, runner, base_slug)
    ):
        watch = {
            "settled": True,
            "failing_checks": [],
            "log_excerpt": "",
            "budget_exhausted": False,
        }

    if watch["budget_exhausted"]:
        budget_merge_result = (
            "required checks never registered at watch budget"
            if watch.get("checks_unregistered")
            else "checks still pending at watch budget"
        )
        if run_path:
            _run_record_main(
                [
                    "finish",
                    run_path,
                    "--status",
                    "failed_recoverable",
                    "--pr",
                    pr_url or "",
                    "--merge-result",
                    budget_merge_result,
                ]
            )
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="failed_recoverable",
            merge_result=budget_merge_result,
        )

    if not watch["settled"]:
        current_iteration = 0
        if run_path:
            record = _load_run_record(Path(run_path))
            current_iteration = int(record.get("ci_patch_iterations") or 0)
        next_iteration = current_iteration + 1
        if next_iteration >= CI_PATCH_ITERATION_CEILING:
            merge_result = (
                f"code defect ceiling reached after {current_iteration} patch "
                "iteration(s)"
            )
            if run_path:
                _run_record_main(
                    [
                        "finish",
                        run_path,
                        "--status",
                        "failed_recoverable",
                        "--pr",
                        pr_url or "",
                        "--merge-result",
                        merge_result,
                    ]
                )
            return LandOutcome(
                outcome="ceiling",
                pr_url=pr_url,
                pr_number=pr_number,
                labels=labels,
                run=run_path,
                final_status="failed_recoverable",
                merge_result=merge_result,
                failing_checks=watch["failing_checks"],
                log_excerpt=watch["log_excerpt"],
                patch_iteration=current_iteration,
            )
        if run_path:
            _run_record_main(
                ["set", run_path, "ci_patch_iterations", str(next_iteration)]
            )
        return LandOutcome(
            outcome="code_defect",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            failing_checks=watch["failing_checks"],
            log_excerpt=watch["log_excerpt"],
            patch_iteration=next_iteration,
        )

    status = _merge_state_guard(repo, pr_number, runner, base_slug)

    # A BLOCKED merge state means "a required check failed" OR "a required
    # check has not reported yet". Only the first is a product decision, so
    # re-poll the guard while the required contexts are still outstanding.
    blocked_polls = 0
    while status.get(
        "mergeStateStatus"
    ) == "BLOCKED" and not _required_contexts_reported(status, required_contexts):
        if blocked_polls >= BLOCKED_REQUIRED_CONTEXT_POLL_MAX:
            outstanding = _outstanding_required_contexts(status, required_contexts)
            merge_result = (
                "merge state BLOCKED with required contexts still unreported after "
                f"{BLOCKED_REQUIRED_CONTEXT_POLL_MAX} polls: " + ", ".join(outstanding)
            )
            _run_record_main(
                [
                    "finish",
                    run_path,
                    "--status",
                    "failed_recoverable",
                    "--pr",
                    pr_url or "",
                    "--merge-result",
                    merge_result,
                ]
            )
            return LandOutcome(
                outcome="ceiling",
                pr_url=pr_url,
                pr_number=pr_number,
                labels=labels,
                run=run_path,
                final_status="failed_recoverable",
                merge_result=merge_result,
            )
        time.sleep(_NO_CHECKS_POLL_INTERVAL_S)
        status = _merge_state_guard(repo, pr_number, runner, base_slug)
        blocked_polls += 1

    if not status:
        # `_merge_state_guard()` returns `{}` when `gh pr view` failed or
        # returned unparseable data -- an unavailable guard is not a passed
        # guard (Requirement: merge-state guard before completion), so this
        # cannot fall through to `landed`.
        merge_result = "merge-state guard unavailable (gh pr view failed or returned malformed data)"
        _run_record_main(
            [
                "finish",
                run_path,
                "--status",
                "failed_recoverable",
                "--pr",
                pr_url or "",
                "--merge-result",
                merge_result,
            ]
        )
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="failed_recoverable",
            merge_result=merge_result,
        )

    # The review-thread gate must run before ANY completion path, including
    # an already-merged PR (design.md D7: "merge-state guard and
    # review-thread gate before completion" is unconditional) -- checking
    # `state == "MERGED"` first would let a merged PR with unaddressed
    # review threads complete without ever calling this gate.
    threads = _review_thread_gate(repo, pr_number, run_path, runner, base_slug)
    if threads.get("blocking"):
        return LandOutcome(
            outcome="review_threads_blocking",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            detail=json.dumps(threads.get("unaddressed") or []),
        )

    if status.get("state") == "MERGED":
        merge_result = "merged externally"
        recorded, detail = _finish_or_checkpoint(
            run_path,
            "completed_and_merged",
            pr_url,
            merge_result,
            request.checkpoint,
            pipeline_owns_record,
            request.request_summary,
            scope_evidence,
        )
        if not recorded:
            return LandOutcome(
                outcome="ceiling",
                pr_url=pr_url,
                pr_number=pr_number,
                labels=labels,
                run=run_path,
                final_status="failed_recoverable",
                merge_result="PR merged but run record could not be completed",
                detail=detail,
            )
        return LandOutcome(
            outcome="landed",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="completed_and_merged",
            merge_result=merge_result,
        )

    if not threads.get("checked"):
        # `check_review_threads.check()` documents `checked: false` as "no
        # signal" for its prose-driven caller (ci-watch-loop.md), which
        # proceeds rather than blocking every PR-owning route forever. This
        # code-enforced pipeline holds itself to a stricter bar: an
        # unavailable review-thread gate is not a passed gate (Requirement:
        # review-thread gate before completion), so it cannot complete here.
        merge_result = (
            "review-thread gate unavailable (gh unauthenticated/missing or "
            "malformed response)"
        )
        _run_record_main(
            [
                "finish",
                run_path,
                "--status",
                "failed_recoverable",
                "--pr",
                pr_url or "",
                "--merge-result",
                merge_result,
            ]
        )
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="failed_recoverable",
            merge_result=merge_result,
        )

    if status.get("mergeStateStatus") == "BLOCKED":
        merge_result = "blocked on branch protection after merge-state guard and review-thread gate"
        recorded, detail = _finish_or_checkpoint(
            run_path,
            "blocked_product_decision",
            pr_url,
            merge_result,
            False,
            pipeline_owns_record,
            request.request_summary,
            scope_evidence,
        )
        if not recorded:
            return LandOutcome(
                outcome="ceiling",
                pr_url=pr_url,
                pr_number=pr_number,
                labels=labels,
                run=run_path,
                final_status="failed_recoverable",
                merge_result="PR blocked but run record could not be completed",
                detail=detail,
            )
        return LandOutcome(
            outcome="landed",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="blocked_product_decision",
            merge_result=merge_result,
        )

    merge_result = _automerge_mechanism(status)
    recorded, detail = _finish_or_checkpoint(
        run_path,
        "completed_pr_open",
        pr_url,
        merge_result,
        request.checkpoint,
        pipeline_owns_record,
        request.request_summary,
        scope_evidence,
    )
    if not recorded:
        return LandOutcome(
            outcome="ceiling",
            pr_url=pr_url,
            pr_number=pr_number,
            labels=labels,
            run=run_path,
            final_status="failed_recoverable",
            merge_result="PR open but run record could not be completed",
            detail=detail,
        )
    return LandOutcome(
        outcome="landed",
        pr_url=pr_url,
        pr_number=pr_number,
        labels=labels,
        run=run_path,
        final_status="completed_pr_open",
        merge_result=merge_result,
    )


def _outcome_exit_code(outcome: str) -> int:
    return {
        "landed": _EXIT_LANDED,
        "refused": _EXIT_REFUSED,
        "code_defect": _EXIT_CODE_DEFECT,
        "review_threads_blocking": _EXIT_CODE_DEFECT,
        "ceiling": _EXIT_CEILING,
    }.get(outcome, 1)


def _refusal_line(outcome: LandOutcome) -> str:
    """One human-readable line for a refused outcome, written to stderr.

    The JSON payload on stdout stays the machine contract (`--json` is
    required); this line is for the operator reading the terminal, who
    otherwise gets a JSON blob and has to read this module to interpret it --
    the shape two live refusals in run go-20261003-153531 (PR #1402) each
    required, and the refusal is the single most common landing failure
    (brief 20261003-204324).
    """
    line = f"REFUSED at {outcome.refused_step}"
    detail = next(
        (ln.strip() for ln in (outcome.detail or "").splitlines() if ln.strip()), ""
    )
    if not detail:
        return line
    if len(detail) > _MAX_REFUSAL_DETAIL_CHARS:
        detail = detail[:_MAX_REFUSAL_DETAIL_CHARS].rstrip() + "..."
    return f"{line}: {detail}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--base", required=True, dest="base_branch")
    ap.add_argument("--title", required=True)
    summary_group = ap.add_mutually_exclusive_group(required=True)
    summary_group.add_argument("--summary")
    summary_group.add_argument("--summary-file")
    ap.add_argument("--run", default=None)
    ap.add_argument("--route", required=True)
    ap.add_argument("--spec-lineage", default="", dest="spec_lineage")
    ap.add_argument("--risk", default="low")
    ap.add_argument("--gates", default="")
    ap.add_argument("--commit-message", default=None)
    ap.add_argument(
        "--fold-in",
        action="append",
        default=[],
        dest="fold_ins",
        help=(
            "Pre-rendered fold-in entry to declare on the PR body's "
            "'## Fold-in Fixes' section; repeat for multiple entries "
            "(worker-fold-in-policy)"
        ),
    )
    ap.add_argument("--checkpoint", action="store_true")
    ap.add_argument("--watch-timeout", type=int, default=600, dest="watch_timeout_s")
    ap.add_argument(
        "--session-id",
        default=None,
        dest="session_id",
        help="opening session id recorded in the PR ledger (Stop-hook ownership)",
    )
    ap.add_argument("--json", action="store_true", required=True)
    args = ap.parse_args(argv)

    summary = args.summary
    if args.summary_file:
        summary = Path(args.summary_file).read_text(encoding="utf-8")

    request = LandRequest(
        repo=args.repo,
        base_branch=args.base_branch,
        title=args.title,
        summary=summary,
        route=args.route,
        risk=args.risk,
        gates=[g for g in args.gates.split(",") if g],
        run=args.run,
        request_summary=summary,
        spec_lineage=args.spec_lineage,
        commit_message=args.commit_message,
        checkpoint=args.checkpoint,
        watch_timeout_s=args.watch_timeout_s,
        session_id=args.session_id,
        fold_ins=args.fold_ins,
    )
    outcome = land_pr(request)
    if outcome.outcome == "refused":
        print(_refusal_line(outcome), file=sys.stderr)
    payload = {
        "outcome": outcome.outcome,
        "pr_url": outcome.pr_url,
        "pr_number": outcome.pr_number,
        "labels": outcome.labels,
        "run": outcome.run,
        "final_status": outcome.final_status,
        "merge_result": outcome.merge_result,
        "failing_checks": outcome.failing_checks,
        "log_excerpt": outcome.log_excerpt,
        "patch_iteration": outcome.patch_iteration,
        "refused_step": outcome.refused_step,
        "detail": outcome.detail,
    }
    print(json.dumps(payload))
    return _outcome_exit_code(outcome.outcome)


if __name__ == "__main__":
    sys.exit(main())
