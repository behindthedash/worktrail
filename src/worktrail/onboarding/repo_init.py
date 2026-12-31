"""worktrail-repo-init -- bootstrap or migrate a repo onto the workspace's
repo-standards doctrine (~/rules/CLAUDE.repo.md): an AGENTS.md/CLAUDE.md split,
a dev/prd (or dev/stg/prd) branch model, GitHub rulesets, an OpenSpec scaffold,
and a seeded .worktrail/policy.yaml.

Two subcommands, mirroring devops's ruleset-fleet-rollout.py's propose/apply
split so branch protection and the default-branch change are never made from
an unmerged PR:

  propose  Write the generated files into --repo, which the caller is expected
           to already have checked out as a clean worktree (this tool does not
           create worktrees, commit, push, or open the PR -- that is the
           calling skill's job, same as every other worktrail CLI). Safe to
           re-run; already-present files are left alone -- write-if-absent,
           never regenerate-in-place. `propose`'s JSON/text result carries a
           `drift` list (see `compute_drift`) reporting which already-present,
           worktrail-owned files no longer match what today's template would
           produce; this is report-only and never auto-applied -- the caller
           (a human reading the CLI output, or an agent presenting the list
           via a per-file question) decides whether to delete and regenerate
           each one. Files meant for hand-editing or owned by a third-party
           tool are out of scope for drift (see `compute_drift`'s docstring).
  apply    Run once that PR has merged: create `dev` (and `stg` for a 3-branch
           model) from the current default branch's tip SHA, rename the
           current default branch to `prd`, set `dev` as the new GitHub
           default branch, enable "delete branch on merge", live-apply
           and verify the committed rulesets (same PUT-then-reverify idiom as
           ruleset-fleet-rollout.py), idempotently create/update the
           `dependencies` default label, and -- if the auto-merge workflow was
           scaffolded -- idempotently create/update the go:risk-*/
           go:no-automerge labels it depends on. Also creates the missing
           release-notes App credentials (`RELEASE_NOTES_APP_ID` variable and
           `RELEASE_NOTES_APP_PRIVATE_KEY` secret) when supplied via
           `--release-notes-app-id` / `--release-notes-app-private-key-file`
           (or `$RELEASE_NOTES_APP_ID` /
           `$RELEASE_NOTES_APP_PRIVATE_KEY_FILE`).

`propose` deliberately never auto-populates `required_status_checks` from CI
discovery -- it reports discovered CI job display names (from
`.github/workflows/*.yml`) for a human to review, since not every job should
gate every branch (informational jobs, matrix jobs, etc.). A repo with no CI
gets a ruleset with zero required checks, not a copy-pasted list that would
deadlock every future PR. The one scoped exception: when the same `propose`
run newly writes the openspec-validate workflow (see
OPENSPEC_VALIDATE_JOB_NAME) alongside a *fresh* `protect-<branch>.json`, that
one job is seeded as the ruleset's sole required check -- see
`build_ruleset_for_branch` and `patch_ruleset_required_check`.

Usage:
  worktrail-repo-init propose --repo /path/to/repo [--branch-model 2|3|main] [--check] [--json]
  worktrail-repo-init apply --repo /path/to/repo [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from ..router.policy import POLICY_RELPATH, has_policy_file
from .dependabot_manifest_check_template import (
    DEPENDABOT_MANIFEST_CHECK_PY,
    DEPENDABOT_MANIFEST_CHECK_REQUIREMENTS_TXT,
)
from .gitleaks_template import CHECK_GITLEAKS_SIGNAL_INTEGRITY_PY
from .pull_requests_doc_template import (
    AGENTS_MD_PR_SECTION,
    MERGE_METHODS_MARKER,
    PROMOTION_SECTION,
    PROMOTION_SECTION_MARKER,
    PULL_REQUESTS_DOC_TEMPLATE,
)
from .rulesets_drift_guard_template import RULESETS_REQUIREMENTS_TXT, RULESETS_SYNC_PY

OPENSPEC_PACKAGE = "@fission-ai/openspec@latest"


# --------------------------------------------------------------------------
# AGENTS.md / CLAUDE.md split
# --------------------------------------------------------------------------


def split_claude_md(repo: Path) -> tuple[bool, str | None]:
    """Move CLAUDE.md's real content into AGENTS.md, replacing CLAUDE.md with
    the `@AGENTS.md` import line (the repo-standards doctrine's single-
    source-of-truth pattern). Returns (changed, warning)."""
    claude_md = repo / "CLAUDE.md"
    agents_md = repo / "AGENTS.md"
    if (
        claude_md.is_file()
        and claude_md.read_text(encoding="utf-8").strip() == "@AGENTS.md"
    ):
        return False, None
    if agents_md.is_file():
        return False, (
            "AGENTS.md already exists and CLAUDE.md is not yet '@AGENTS.md' -- "
            "left both alone, resolve by hand"
        )
    if claude_md.is_file():
        agents_md.write_text(claude_md.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        agents_md.write_text(f"# {resolve_repo_display_name(repo)}\n", encoding="utf-8")
    claude_md.write_text("@AGENTS.md\n", encoding="utf-8")
    return True, None


# --------------------------------------------------------------------------
# CI job discovery (reporting only -- never auto-required)
# --------------------------------------------------------------------------


def discover_ci_checks(repo: Path) -> list[str]:
    """Job display names from `.github/workflows/*.yml` -- a
    `required_status_checks` `context` must be the job's `name:` (falling
    back to its id when `name:` is absent, matching GitHub's own default
    display), never the workflow filename."""
    workflows_dir = repo / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return []
    checks: list[str] = []
    for wf in sorted(workflows_dir.glob("*.yml")) + sorted(
        workflows_dir.glob("*.yaml")
    ):
        try:
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict):
            continue
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            name = job.get("name") if isinstance(job, dict) else None
            checks.append(name if isinstance(name, str) and name.strip() else job_id)
    return checks


PRE_COMMIT_CMD_BY_LINTER = {
    "ruff": "ruff check . --fix && ruff format .",
    "oxlint": "npx oxlint --fix .",
    "prettier": "npx prettier --write .",
}


def detect_pre_commit_cmd(repo: Path) -> str | None:
    """Scan `.github/workflows/*.yml|yaml` `run:` step lines for a known lint
    tool invocation (design D7) and return the `pre_commit_cmd` policy value
    that formats/lints the same way locally. Detected tools are joined with
    `&&` in `PRE_COMMIT_CMD_BY_LINTER` order (ruff, oxlint, prettier); `None`
    when no `run:` line mentions any of them."""
    workflows_dir = repo / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return None
    text = ""
    for wf in sorted(workflows_dir.glob("*.yml")) + sorted(
        workflows_dir.glob("*.yaml")
    ):
        try:
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict):
            continue
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    text += step["run"] + "\n"
    detected = [cmd for tool, cmd in PRE_COMMIT_CMD_BY_LINTER.items() if tool in text]
    return " && ".join(detected) if detected else None


# --------------------------------------------------------------------------
# Ruleset generation
# --------------------------------------------------------------------------


def _pull_request_rule(allowed_merge_methods: list[str]) -> dict[str, Any]:
    return {
        "type": "pull_request",
        "parameters": {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews_on_push": False,
            "required_reviewers": [],
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_review_thread_resolution": True,
            "allowed_merge_methods": allowed_merge_methods,
        },
    }


def build_ruleset(
    name: str,
    branch: str,
    allowed_merge_methods: list[str],
    required_status_checks: list[str],
    linear_history: bool = False,
) -> dict[str, Any]:
    rules: list[dict[str, Any]] = [
        _pull_request_rule(allowed_merge_methods),
        {"type": "non_fast_forward"},
    ]
    if linear_history:
        rules.append({"type": "required_linear_history"})
    rules.append({"type": "deletion"})
    if required_status_checks:
        rules.append(
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": False,
                    "required_status_checks": [
                        {"context": c} for c in required_status_checks
                    ],
                },
            }
        )
    return {
        "name": name,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {
            "ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}
        },
        "rules": rules,
    }


# Single source of truth for "which merge method does this branch allow".
# `build_ruleset_for_branch()` writes it into the ruleset's
# allowed_merge_methods and `build_automerge_workflow()` renders the matching
# `gh pr merge --auto --<method>` arm, so the two can never disagree. They
# used to: the workflow hard-coded "squash only when base.ref == 'dev'", while
# the trunk model's protect-main.json is squash-only, so `--branch-model main`
# rendered an auto-merge step that armed `--merge` against a branch that
# forbids merge commits and could therefore never arm at all (brief
# 20260918-213220 member 1; worked around by hand in aspens PR #18).
SQUASH_ONLY_BRANCHES = ("dev", "main")


def merge_method_for_branch(branch: str) -> str:
    """The one merge method `branch`'s ruleset allows: squash for an
    integration/trunk base, merge for a promotion base (stg/prd), where a
    squash would discard the individual commits being promoted."""
    return "squash" if branch in SQUASH_ONLY_BRANCHES else "merge"


def build_ruleset_for_branch(
    branch: str,
    branch_model: str,
    extra_required_status_checks: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """branch_model "2" = dev/prd (GGB pattern); "3" = dev/stg/prd (datalena
    pattern, dev is squash + required_linear_history); "main" = trunk-only
    (a single protected `main`, squash + required_linear_history).

    extra_required_status_checks, when given, are the only entries ever placed
    in the generated ruleset's required_status_checks -- callers pass a job
    name only when generating a *fresh* ruleset file in the same `propose` run
    that also newly writes the workflow that job belongs to (see
    REQUIRED_CHECK_JOB_NAMES). Nothing from `state["ci_jobs_discovered"]` is
    ever passed in here; `propose` still deliberately never auto-populates
    required_status_checks from CI discovery otherwise. A bare string is
    accepted for the single-name callers that predate the sequence form."""
    if extra_required_status_checks is None:
        checks: list[str] = []
    elif isinstance(extra_required_status_checks, str):
        checks = [extra_required_status_checks]
    else:
        checks = [c for c in extra_required_status_checks if c]
    if branch == "main":
        return build_ruleset(
            "protect-main",
            "main",
            [merge_method_for_branch("main")],
            checks,
            linear_history=True,
        )
    if branch == "dev":
        return build_ruleset(
            "protect-dev",
            "dev",
            [merge_method_for_branch("dev")],
            checks,
            linear_history=(branch_model == "3"),
        )
    if branch == "stg":
        return build_ruleset(
            "protect-stg", "stg", [merge_method_for_branch("stg")], checks
        )
    if branch == "prd":
        return build_ruleset(
            "protect-prd", "prd", [merge_method_for_branch("prd")], checks
        )
    raise ValueError(f"unknown branch {branch!r}")


def branches_for_model(branch_model: str) -> list[str]:
    if branch_model == "main":
        return ["main"]
    return ["dev", "stg", "prd"] if branch_model == "3" else ["dev", "prd"]


def _ruleset_structural_view(ruleset: dict[str, Any]) -> dict[str, Any]:
    """`ruleset` with any `required_status_checks` rule removed entirely, so
    drift detection can compare merge methods, review-thread resolution, and
    linear-history policy independent of the required-check list -- operators
    are expected to grow that list over time via `discover_ci_checks()`'s own
    human-review flow, so its presence/contents is never drift."""
    view = json.loads(json.dumps(ruleset))
    view["rules"] = [
        r for r in view.get("rules", []) if r.get("type") != "required_status_checks"
    ]
    return view


def patch_ruleset_required_check(path: Path, job_name: str) -> bool:
    """In-place patch for an *existing* `protect-<branch>.json`: locate (or
    create) the `required_status_checks` rule and append
    `{"context": job_name}` only if no entry with that context is already
    present. Everything else in the file -- other rules, key order, other
    required_status_checks entries -- is left untouched. Returns True if the
    file was changed (and thus rewritten), False on a no-op."""
    data = json.loads(path.read_text(encoding="utf-8"))
    rules = data.setdefault("rules", [])
    rsc_rule = next(
        (r for r in rules if r.get("type") == "required_status_checks"), None
    )
    if rsc_rule is None:
        rsc_rule = {
            "type": "required_status_checks",
            "parameters": {
                "strict_required_status_checks_policy": False,
                "do_not_enforce_on_create": False,
                "required_status_checks": [],
            },
        }
        rules.append(rsc_rule)
    checks = rsc_rule.setdefault("parameters", {}).setdefault(
        "required_status_checks", []
    )
    if any(c.get("context") == job_name for c in checks):
        return False
    checks.append({"context": job_name})
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


# --------------------------------------------------------------------------
# Auto-merge workflow
# --------------------------------------------------------------------------

AUTOMERGE_WORKFLOW_RELPATH = ".github/workflows/worktrail-auto-merge.yml"

# --------------------------------------------------------------------------
# Rulesets drift guard workflow
# --------------------------------------------------------------------------

RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH = ".github/workflows/rulesets_drift_guard.yml"
RULESETS_SCRIPT_DIR_RELPATH = "scripts/ci/rulesets"
RULESETS_SYNC_SCRIPT_RELPATH = f"{RULESETS_SCRIPT_DIR_RELPATH}/rulesets_sync.py"
RULESETS_REQUIREMENTS_RELPATH = f"{RULESETS_SCRIPT_DIR_RELPATH}/requirements.txt"

# --------------------------------------------------------------------------
# Gitleaks secrets scan
# --------------------------------------------------------------------------

GITLEAKS_WORKFLOW_RELPATH = ".github/workflows/gitleaks.yml"
GITLEAKS_SCRIPT_RELPATH = "scripts/ci/check_gitleaks_signal_integrity.py"
# The job display name, which is also the `required_status_checks` context --
# defined once so `discover_ci_checks()` and the ruleset entry can never drift
# (same reason OPENSPEC_VALIDATE_JOB_NAME exists).
GITLEAKS_PR_DIFF_JOB_NAME = "gitleaks-pr-diff"
GITLEAKS_VERSION = "8.21.2"


def build_gitleaks_workflow(branches: list[str]) -> str:
    """A "CI: Secrets Scanning (gitleaks)" workflow with two jobs.

    `gitleaks-pr-diff` runs on every pull request targeting a protected
    branch and scans only the commits that PR introduces. It deliberately
    carries NO `paths`/`paths-ignore` filter and no change-detection gate:
    a leaked secret must block merge, so this is a required status check,
    and a required check that a docs-only diff skips never reports a status
    at all and deadlocks the merge.

    `gitleaks-full-history` is reachable only via `workflow_dispatch` -- a
    one-time triage pass over a repo's existing history, never a per-PR cost
    and never required.

    Both jobs pipe the scan through the vendored
    `check_gitleaks_signal_integrity.py`, not `continue-on-error`: gitleaks
    reports "no leaks found" identically for a clean scan and for a scan whose
    range covered zero commits, so without that step a degenerate range passes
    exactly like a real clean run.

    Mirrors the reference implementation in datalena's
    `.github/workflows/gitleaks.yml`; cross-repo `workflow_call` reuse is
    unavailable on this GitHub plan, so every repo carries its own copy."""
    branches_yaml = "[" + ", ".join(branches) + "]"
    return f"""\
name: 'CI: Secrets Scanning (gitleaks)'

on:
  workflow_dispatch: {{}}
  pull_request:
    branches: {branches_yaml}
    types:
      - opened
      - synchronize
      - reopened
      - ready_for_review

env:
  GITLEAKS_VERSION: '{GITLEAKS_VERSION}'

jobs:
  # One-time/manual full-history scan. Not attached to any trigger that runs
  # automatically per-push or per-PR -- invoke it once via workflow_dispatch to
  # triage a repo's existing history.
  gitleaks-full-history:
    if: github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    concurrency:
      group: gitleaks-full-history-${{{{ github.ref }}}}
      cancel-in-progress: true
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v7.0.1
        with:
          fetch-depth: 0
          clean: false

      - name: Install gitleaks
        run: |
          set -euo pipefail
          curl -sSL -o gitleaks.tar.gz \\
            "https://github.com/gitleaks/gitleaks/releases/download/v${{GITLEAKS_VERSION}}/gitleaks_${{GITLEAKS_VERSION}}_linux_x64.tar.gz"
          tar -xzf gitleaks.tar.gz gitleaks
          sudo install -m 0755 gitleaks /usr/local/bin/gitleaks
          gitleaks version

      - name: Scan full git history
        run: |
          set -euo pipefail
          gitleaks detect \\
            --source . \\
            --report-format sarif \\
            --report-path gitleaks-full-history.sarif \\
            --redact \\
            --verbose 2>&1 | tee gitleaks-full-history.log

      - name: Assert gitleaks signal integrity (full-history)
        # Not continue-on-error: fails the job when the scan covered zero
        # commits rather than silently reporting "no leaks found" identically
        # to a genuine clean scan of real history.
        if: always()
        run: |
          python3 {GITLEAKS_SCRIPT_RELPATH} \\
            --log gitleaks-full-history.log \\
            --min-commits 1

      - name: Upload full-history report
        if: always()
        uses: actions/upload-artifact@v7.0.1
        with:
          name: gitleaks-full-history-report
          path: gitleaks-full-history.sarif
          if-no-files-found: ignore

  # Per-PR diff scan: only the commits the PR introduces, so it stays fast and
  # runs on every push to a PR branch. No paths filter by design -- this is a
  # required check, and a required check a docs-only diff skips never reports.
  gitleaks-pr-diff:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    concurrency:
      group: gitleaks-pr-diff-${{{{ github.event.pull_request.number }}}}
      cancel-in-progress: true
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v7.0.1
        with:
          fetch-depth: 0
          clean: false

      - name: Install gitleaks
        run: |
          set -euo pipefail
          curl -sSL -o gitleaks.tar.gz \\
            "https://github.com/gitleaks/gitleaks/releases/download/v${{GITLEAKS_VERSION}}/gitleaks_${{GITLEAKS_VERSION}}_linux_x64.tar.gz"
          tar -xzf gitleaks.tar.gz gitleaks
          sudo install -m 0755 gitleaks /usr/local/bin/gitleaks
          gitleaks version

      - name: Scan PR diff
        run: |
          set -euo pipefail
          gitleaks detect \\
            --source . \\
            --log-opts="${{{{ github.event.pull_request.base.sha }}}}..${{{{ github.event.pull_request.head.sha }}}}" \\
            --report-format sarif \\
            --report-path gitleaks-pr-diff.sarif \\
            --redact \\
            --verbose 2>&1 | tee gitleaks-pr-diff.log

      - name: Assert gitleaks signal integrity (PR diff)
        # Not continue-on-error: fails the job when the diff range covered zero
        # commits (e.g. a degenerate base/head pairing) rather than silently
        # reporting "no leaks found" identically to a genuine clean diff.
        if: always()
        run: |
          python3 {GITLEAKS_SCRIPT_RELPATH} \\
            --log gitleaks-pr-diff.log \\
            --min-commits 1 \\
            --range "${{{{ github.event.pull_request.base.sha }}}}..${{{{ github.event.pull_request.head.sha }}}}"

      - name: Upload PR diff report
        if: always()
        uses: actions/upload-artifact@v7.0.1
        with:
          name: gitleaks-pr-diff-report
          path: gitleaks-pr-diff.sarif
          if-no-files-found: ignore
"""


# --------------------------------------------------------------------------
# Dependabot manifest check
# --------------------------------------------------------------------------

DEPENDABOT_CHECK_WORKFLOW_RELPATH = ".github/workflows/dependabot_manifest_check.yml"
DEPENDABOT_CHECK_SCRIPT_DIR_RELPATH = "scripts/ci/dependabot"
DEPENDABOT_CHECK_SCRIPT_RELPATH = (
    f"{DEPENDABOT_CHECK_SCRIPT_DIR_RELPATH}/test_dependabot_config.py"
)
DEPENDABOT_CHECK_REQUIREMENTS_RELPATH = (
    f"{DEPENDABOT_CHECK_SCRIPT_DIR_RELPATH}/requirements.txt"
)
DEPENDABOT_CHECK_JOB_NAME = "Dependabot manifest check"


def build_dependabot_manifest_check_workflow(branches: list[str]) -> str:
    """A "CI: Dependabot Manifest Check" workflow targeting the repo's actual
    branch model, running the vendored `test_dependabot_config.py`
    (dependabot_manifest_check_template) against `.github/dependabot.yml`.

    Deliberately has no `paths` filter (design D4): a broken entry can be
    introduced without ever touching `dependabot.yml` itself -- moving or
    deleting the manifest file an existing entry's `directory` points at is
    enough to silently stop Dependabot-Updates for that entry, and that
    diff would never trigger a `paths`-filtered run. Running unconditionally
    on every pull request is the only way to catch that case.

    The check only reads files already present in the checkout -- it makes
    no GitHub API calls, so unlike `build_rulesets_drift_guard_workflow` it
    needs no minted token and no elevated permissions beyond the default
    `permissions: contents: read`."""
    branches_yaml = "[" + ", ".join(branches) + "]"
    return f"""\
name: "CI: Dependabot Manifest Check"

on:
  pull_request:
    branches: {branches_yaml}
  workflow_dispatch: {{}}

concurrency:
  group: dependabot-manifest-check-${{{{ github.event.pull_request.number || github.ref }}}}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  dependabot-manifest-check:
    name: {DEPENDABOT_CHECK_JOB_NAME}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7

      - name: Setup Python
        uses: actions/setup-python@v7
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: python -m pip install -r {DEPENDABOT_CHECK_REQUIREMENTS_RELPATH}

      - name: Check dependabot.yml manifests
        run: python {DEPENDABOT_CHECK_SCRIPT_RELPATH}
"""


# Every branch the generated workflow arms explicitly, across all three branch
# models (`branches_for_model()`). A base not listed here falls through to the
# `*)` default (merge), which is what an unprotected/ad-hoc base gets today.
_AUTOMERGE_ARM_BRANCHES = ("dev", "main", "stg", "prd")

_AUTOMERGE_WORKFLOW = """\
name: "CI: Auto-merge on open"
on:
  pull_request:
    types: [opened, reopened, ready_for_review, labeled, unlabeled]

# A `labeled` run must never cancel an in-flight opened/reopened/ready_for_review
# run for the same PR -- a cancelled run of a required check stays on the head
# SHA and blocks the merge/auto-merge even after a newer run succeeds. The label
# name is included too: a PR opened with two `gh pr create --label` flags fires
# two separate `labeled` events that would otherwise share one group and cancel
# each other.
concurrency:
  group: worktrail-auto-merge-${{ github.event.pull_request.number }}-${{ github.event.action }}-${{ github.event.label.name || '' }}
  cancel-in-progress: true

jobs:
  auto-merge:
    # Never attempt auto-merge on a draft PR -- GitHub rejects it.
    if: ${{ !github.event.pull_request.draft }}
    runs-on: ubuntu-latest
    permissions:
      pull-requests: write
      contents: write
    steps:
      - name: Check automerge eligibility
        id: check-automerge
        run: |
          labels=$(gh pr view "${{ github.event.pull_request.number }}" \\
            --json labels --jq '.labels[].name' -R "${{ github.repository }}")
          eligible="false"
          if echo "$labels" | grep -qE "^go:risk-(low|medium)$" \\
              && ! echo "$labels" | grep -q "^go:no-automerge$"; then
            eligible="true"
          fi
          echo "eligible=$eligible" >> "$GITHUB_OUTPUT"
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}

      # Native GitHub auto-merge persists once armed regardless of later label
      # changes -- disarming on every ineligible re-check is what actually
      # stops a merge that an earlier, more permissive trigger already armed.
      # `|| true` because disarming a PR that was never armed is a no-op.
      - name: Disarm on ineligible
        if: steps.check-automerge.outputs.eligible != 'true'
        run: gh pr merge --disable-auto "${{ github.event.pull_request.number }}" -R "${{ github.repository }}" || true
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}

      - name: Arm auto-merge
        if: steps.check-automerge.outputs.eligible == 'true'
        run: |
          # Merge method per base branch, matching each branch's ruleset
          # allowed_merge_methods (repo_init.merge_method_for_branch()).
          # Arming a method the ruleset forbids never arms at all.
          case "${{ github.event.pull_request.base.ref }}" in
__ARM_CASES__
            *) gh pr merge --auto --merge "${{ github.event.pull_request.number }}" -R "${{ github.repository }}" ;;
          esac
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
"""


def build_automerge_workflow() -> str:
    """A portable, drop-in "CI: Auto-merge on open" workflow: arms/disarms
    GitHub-native auto-merge based on the go:risk-low/go:risk-medium /
    go:no-automerge labels worktrail-go itself applies (policy.py's
    automerge_labels()). Matches the convention already used by
    datalena/GGB/worktrail's own .github/workflows/auto-merge.yml, but
    inlined here with no external ci/scripts/automerge_eligibility.sh
    dependency.

    The per-base merge method is rendered from `merge_method_for_branch()` --
    the same function `build_ruleset_for_branch()` uses for each branch's
    `allowed_merge_methods` -- so the workflow can never arm a method the
    ruleset forbids. `test_arm_step_merge_method_matches_the_rulesets`
    asserts that agreement for every branch in every model.

    Inert until something applies a go:risk-* label -- a repo not using
    worktrail-go's classifier for its PRs never has this fire."""
    arm_cases = "\n".join(
        f"            {branch}) gh pr merge --auto --{merge_method_for_branch(branch)}"
        ' "${{ github.event.pull_request.number }}" -R "${{ github.repository }}" ;;'
        for branch in _AUTOMERGE_ARM_BRANCHES
    )
    return _AUTOMERGE_WORKFLOW.replace("__ARM_CASES__", arm_cases)


# Colors/descriptions match the live label sets already in use on
# behindthedash/gracefully-giving-back and behindthedash/datalena (checked via
# `gh label list --search "go:"` -- both repos agree on this scheme).
AUTOMERGE_LABELS: list[dict[str, str]] = [
    {"name": "go:risk-low", "color": "0e8a16", "description": "GO v2: low risk tier"},
    {
        "name": "go:risk-medium",
        "color": "fbca04",
        "description": "GO v2: medium risk tier",
    },
    {"name": "go:risk-high", "color": "d93f0b", "description": "GO v2: high risk tier"},
    {
        "name": "go:risk-critical",
        "color": "b60205",
        "description": "GO v2: critical risk tier",
    },
    {
        "name": "go:no-automerge",
        "color": "5319e7",
        "description": "GO v2: not eligible for auto-merge",
    },
]


# Repo-wide labels seeded into every onboarded repo, independent of the
# auto-merge workflow. `dependencies` matches GitHub's default Dependabot
# label (same color/description as the live fleet repos); without it
# pre-existing, Dependabot's dependency-update PRs arrive unlabeled.
REPO_DEFAULT_LABELS: list[dict[str, str]] = [
    {
        "name": "dependencies",
        "color": "0366d6",
        "description": "Pull requests that update a dependency file",
    },
]


def _ensure_labels(gh_repo: str, labels: list[dict[str, str]]) -> dict[str, str]:
    """Create or update each label in `labels` in place via `gh label create
    --force` (a single create-or-update call, so unlike apply_ruleset()'s
    PUT-then-reverify there is no separate existence check needed here)."""
    result: dict[str, str] = {}
    for label in labels:
        p = _run(
            [
                "gh",
                "label",
                "create",
                label["name"],
                "--force",
                "--color",
                label["color"],
                "--description",
                label["description"],
                "--repo",
                gh_repo,
            ]
        )
        result[label["name"]] = (
            "ok" if p.returncode == 0 else f"FAILED: {p.stderr.strip()}"
        )
    return result


def ensure_automerge_labels(gh_repo: str) -> dict[str, str]:
    """Idempotently create (or update in place) the go:risk-*/go:no-automerge
    labels the generated auto-merge workflow (build_automerge_workflow())
    depends on.

    Without these labels pre-existing, ensure_pr_risk_label()/
    ensure_pr_no_automerge_label() (router/pr_labels.py) log a stderr warning
    and silently no-op on a freshly onboarded repo -- PRs never get labeled at
    all until an operator notices and creates the labels by hand."""
    return _ensure_labels(gh_repo, AUTOMERGE_LABELS)


def ensure_repo_default_labels(gh_repo: str) -> dict[str, str]:
    """Idempotently create (or update in place) the repo-wide default labels
    (currently `dependencies` for Dependabot)."""
    return _ensure_labels(gh_repo, REPO_DEFAULT_LABELS)


# --------------------------------------------------------------------------
# PR labels doc (agent-facing instructions for the go:risk-* labels)
# --------------------------------------------------------------------------

PULL_REQUESTS_DOC_RELPATH = "docs/engineering/pull-requests.md"

# A tool-managed AGENTS.md block opener, e.g. `<!-- aspens:start -->`. The
# doctrine keeps these at the end of the file, so the PR section goes before the
# first one rather than after it.
_TOOL_BLOCK_START_RE = re.compile(r"^<!--\s*\S+:start\s*-->\s*$", re.MULTILINE)


def build_pull_requests_doc(branches: list[str]) -> str:
    """The agent-facing `docs/engineering/pull-requests.md`, rendered for one
    branch model. The per-branch merge method comes from
    `merge_method_for_branch()` -- the same function the rulesets and the
    auto-merge workflow use -- and the promotion-PR rule appears only when the
    model has a branch other than `dev`/`main` to promote into."""
    merge_methods = "\n".join(
        f"- `{branch}`: {merge_method_for_branch(branch)}" for branch in branches
    )
    promoted = [b for b in branches if b not in SQUASH_ONLY_BRANCHES]
    promotion = (
        PROMOTION_SECTION.replace(
            "__PROMOTED__", " and ".join(f"`{b}`" for b in promoted)
        )
        if promoted
        else ""
    )
    return PULL_REQUESTS_DOC_TEMPLATE.replace(
        PROMOTION_SECTION_MARKER, promotion
    ).replace(MERGE_METHODS_MARKER, merge_methods)


def ensure_agents_md_pr_pointer(repo: Path) -> tuple[bool, str | None]:
    """Add a "Pull requests" section pointing at the PR labels doc to
    AGENTS.md, before the first tool-managed block (or at the end when there is
    none). A no-op when AGENTS.md already mentions the doc path, so a re-run or
    a hand-written pointer is never duplicated. Returns (changed, warning)."""
    agents_md = repo / "AGENTS.md"
    if not agents_md.is_file():
        return False, (
            f"AGENTS.md not found -- {PULL_REQUESTS_DOC_RELPATH} was not linked "
            "from it; add a pointer by hand"
        )
    text = agents_md.read_text(encoding="utf-8")
    if PULL_REQUESTS_DOC_RELPATH in text:
        return False, None
    match = _TOOL_BLOCK_START_RE.search(text)
    if match:
        head, tail = text[: match.start()], text[match.start() :]
        text = head + AGENTS_MD_PR_SECTION + "\n" + tail
    else:
        text = text.rstrip("\n") + "\n\n" + AGENTS_MD_PR_SECTION
    agents_md.write_text(text, encoding="utf-8")
    return True, None


def build_rulesets_drift_guard_workflow(branches: list[str]) -> str:
    """A "CI: Rulesets Drift Guard" workflow targeting the repo's actual
    branch model: `--check`s committed `.github/rulesets/*.json` against
    live GitHub rulesets on a PR touching them (plus a weekly schedule, to
    catch out-of-band UI edits) and `--apply`s them on push to a protected
    branch, using vendored `rulesets_sync.py` (rulesets_drift_guard_template).

    Reading/writing live rulesets needs repository Administration
    read/write, a GitHub App installation permission that cannot be granted
    to the default GITHUB_TOKEN via the workflow-level `permissions:` block
    -- so this mints a token from the same fleet-wide App already used for
    release-notes automation (`vars.RELEASE_NOTES_APP_ID` /
    `secrets.RELEASE_NOTES_APP_PRIVATE_KEY`), matching this repo's own
    .github/workflows/rulesets_drift_guard.yml. A repo where that App is not
    yet installed/configured must not fail CI over it: the token-mint step
    and every rulesets-check/apply step are gated on
    `vars.RELEASE_NOTES_APP_ID` (respectively the minted token) being
    non-empty, so they report `skipped`, not `failure`."""
    branches_yaml = "[" + ", ".join(branches) + "]"
    return f"""\
name: 'CI: Rulesets Drift Guard'

on:
  pull_request:
    branches: {branches_yaml}
    paths:
      - '.github/rulesets/**'
      - '{RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH}'
      - '{RULESETS_SCRIPT_DIR_RELPATH}/**'
  push:
    branches: {branches_yaml}
    paths:
      - '.github/rulesets/**'
  workflow_dispatch: {{}}
  schedule:
    # Weekly drift check to catch out-of-band GitHub UI edits.
    - cron: '0 9 * * 1'

concurrency:
  group: rulesets-drift-guard-${{{{ github.event.pull_request.number || github.ref }}}}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  rulesets-check:
    name: Rulesets drift guard
    runs-on: ubuntu-latest
    env:
      RULESETS_APP_ID: ${{{{ vars.RELEASE_NOTES_APP_ID }}}}
      RULESETS_APP_PRIVATE_KEY: ${{{{ secrets.RELEASE_NOTES_APP_PRIVATE_KEY }}}}
    steps:
      - uses: actions/checkout@v7

      - name: Setup Python
        uses: actions/setup-python@v7
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: python -m pip install -r {RULESETS_SCRIPT_DIR_RELPATH}/requirements.txt

      # Reading/writing live rulesets requires repository Administration,
      # a GitHub App installation permission -- it cannot be granted to the
      # default GITHUB_TOKEN via the workflow-level `permissions:` block.
      # Mint a token from the fleet-wide App already installed for bot
      # automation instead.
      - name: Generate rulesets-check bot token
        id: app-token
        if: ${{{{ env.RULESETS_APP_ID != '' && env.RULESETS_APP_PRIVATE_KEY != '' }}}}
        uses: actions/create-github-app-token@v3
        with:
          client-id: ${{{{ env.RULESETS_APP_ID }}}}
          private-key: ${{{{ env.RULESETS_APP_PRIVATE_KEY }}}}

      - name: Check committed rulesets against live GitHub rulesets
        if: ${{{{ github.event_name != 'push' && steps.app-token.outputs.token != '' }}}}
        env:
          GITHUB_TOKEN: ${{{{ steps.app-token.outputs.token }}}}
        run: python {RULESETS_SCRIPT_DIR_RELPATH}/rulesets_sync.py --check

      - name: Apply committed rulesets to live GitHub rulesets
        if: ${{{{ github.event_name == 'push' && steps.app-token.outputs.token != '' }}}}
        env:
          GITHUB_TOKEN: ${{{{ steps.app-token.outputs.token }}}}
        run: python {RULESETS_SCRIPT_DIR_RELPATH}/rulesets_sync.py --apply

      - name: Note skipped run due to missing App credentials
        if: ${{{{ always() && (env.RULESETS_APP_ID == '' || env.RULESETS_APP_PRIVATE_KEY == '') }}}}
        run: echo "::notice::Rulesets drift guard skipped -- install the release-notes GitHub App and set vars.RELEASE_NOTES_APP_ID / secrets.RELEASE_NOTES_APP_PRIVATE_KEY to enable it."
"""


# --------------------------------------------------------------------------
# OpenSpec validate workflow
# --------------------------------------------------------------------------

OPENSPEC_VALIDATE_WORKFLOW_RELPATH = ".github/workflows/worktrail-openspec-validate.yml"

# _OPENSPEC_VALIDATE_WORKFLOW sets no job-level `name:` on `openspec-validate`,
# so GitHub's own default display -- and discover_ci_checks()'s name-or-id
# fallback -- both resolve to the job id itself. Keeping that string as a
# constant here, instead of re-typing it at each required_status_checks call
# site, is what keeps discover_ci_checks() and the ruleset entry from ever
# drifting apart.
OPENSPEC_VALIDATE_JOB_NAME = "openspec-validate"

# The ONLY job names `propose` may ever put in a ruleset's
# required_status_checks, and only when it writes that job's workflow in the
# same run. Everything `discover_ci_checks()` finds stays informational.
REQUIRED_CHECK_JOB_NAMES = (OPENSPEC_VALIDATE_JOB_NAME, GITLEAKS_PR_DIFF_JOB_NAME)

_OPENSPEC_VALIDATE_WORKFLOW = """\
name: "CI: OpenSpec validate"
on:
  pull_request:
    paths:
      - "openspec/**"

jobs:
  openspec-validate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      # Unpinned @latest: OpenSpec has no stable major yet and this workflow
      # is meant to be a portable drop-in with no repo-local lockfile to keep
      # current -- the tradeoff is a validate rule that can shift under a repo
      # without warning if OpenSpec ships a breaking release, in exchange for
      # never going stale on an old CLI version.
      - name: openspec validate --all --strict
        run: npx --yes @fission-ai/openspec@latest validate --all --strict
"""


def build_openspec_validate_workflow() -> str:
    """A portable, drop-in "CI: OpenSpec validate" workflow: paths-filtered
    to `openspec/**` so it only runs on PRs that touch the spec tree, running
    `openspec validate --all --strict` via the same unpinned
    `@fission-ai/openspec@latest` CLI this module's own `init_openspec()`
    uses (see OPENSPEC_PACKAGE) -- kept as an inline literal here rather than
    templated from that constant so the workflow stays copy-pasteable on its
    own, matching build_automerge_workflow()'s shape."""
    return _OPENSPEC_VALIDATE_WORKFLOW


# --------------------------------------------------------------------------
# .worktrail/policy.yaml seed
# --------------------------------------------------------------------------


def default_policy_yaml(
    repo_name: str, *, enable_aspens: bool = False, pre_commit_cmd: str | None = None
) -> str:
    header = (
        f"# {repo_name} -- worktrail-go policy.\n"
        "# See worktrail's src/worktrail/router/policy.py DEFAULTS for the full\n"
        "# schema. Every key is optional and defaults to a safe, do-nothing value\n"
        "# until this repo opts in explicitly (e.g. pre_pr_cmd for the pre-PR test\n"
        "# gate, automerge for GitHub-native auto-merge eligibility).\n"
    )
    if pre_commit_cmd:
        header += f'pre_commit_cmd: "{pre_commit_cmd}"\n'
    # The fleet-wide default since devops PRs #510/#511 (~/rules/CLAUDE.repo.md
    # section 3): green PRs rated low or medium merge without a human, `high`
    # stays human-gated. Seeded rather than left to a hand-edit, because a
    # commented-out default makes the auto-merge workflow this same run
    # scaffolds inert. `medium` is a ceiling, not a suggestion -- policy.py
    # never treats high/critical as eligible whatever this file says, and
    # clamps an invalid max_risk to low.
    header += "automerge:\n  enabled: true\n  max_risk: medium\n"
    if not enable_aspens:
        return header
    return header + "add_ons:\n  aspens: {}\n"


# --------------------------------------------------------------------------
# Aspens add-on (opt-in)
# --------------------------------------------------------------------------


def enable_aspens(repo: Path) -> tuple[bool, str | None]:
    """Opt a repo into the `aspens` add-on at bootstrap time: install the CLI
    if needed and run its one-time `aspens doc init`
    (`AspensAddOn.install()`/`.configure()`), so a freshly onboarded repo
    doesn't wait for its first orchestrated task to get configured.
    Deliberately never runs `AddOn.run()` (`aspens doc sync`) -- that's a
    per-task concern (`worktrail.addons.runner`'s stage-and-commit path), not
    a bootstrap one.

    Returns (configured, warning). `configured` is True only if
    `.aspens.json` now exists -- `AspensAddOn.configure()` swallows subprocess
    failures silently (best-effort priming, matching its own posture), so
    file existence is the only reliable postcondition available here."""
    if (repo / ".aspens.json").is_file():
        return False, None
    from ..addons.aspens import AspensAddOn
    from ..addons.runner import ADDON_TIMEOUT_DEFAULT, AddOnContext

    ctx = AddOnContext(
        worktree=repo, repo=repo, config={}, timeout=ADDON_TIMEOUT_DEFAULT
    )
    addon = AspensAddOn()
    addon.install(ctx)
    addon.configure(ctx)
    if (repo / ".aspens.json").is_file():
        return True, None
    return False, (
        "aspens doc init did not produce .aspens.json -- the aspens CLI may not be "
        "installed/reachable; run `aspens doc init` by hand once it is"
    )


# --------------------------------------------------------------------------
# GitNexus add-on (opt-in)
# --------------------------------------------------------------------------


def enable_gitnexus(repo: Path) -> tuple[bool, str | None]:
    """Opt a repo into a GitNexus index at bootstrap time: run
    `gitnexus analyze --embeddings --index-only` so a freshly onboarded repo
    doesn't wait for its first orchestrated task to get indexed.
    `--index-only` deliberately skips AGENTS.md/skills file injection --
    bootstrap only wants the index, not a second copy of files this repo
    already manages.

    Returns (configured, warning). `configured` is True only if `.gitnexus/`
    now exists -- the subprocess call is swallowed on timeout or launch
    failure (best-effort indexing, matching `enable_aspens`'s posture), so
    directory existence, not the return code, is the only reliable
    postcondition available here."""
    if (repo / ".gitnexus").is_dir():
        return False, None
    try:
        _run(["gitnexus", "analyze", "--embeddings", "--index-only", str(repo)])
    except (subprocess.TimeoutExpired, OSError):
        pass
    if (repo / ".gitnexus").is_dir():
        return True, None
    return False, (
        "gitnexus analyze did not produce .gitnexus/ -- the gitnexus CLI may not be "
        "installed/reachable; run `gitnexus analyze --embeddings --index-only` by hand "
        "once it is"
    )


# --------------------------------------------------------------------------
# Machine-wide routing.yaml (D3 fail-closed mitigation)
# --------------------------------------------------------------------------


def ensure_routing_config() -> tuple[bool, str | None]:
    """Bootstrap the machine-wide `routing.yaml` (see `routing_cli.STARTER_ROUTING_YAML`)
    if this machine doesn't already have one -- write-if-absent, matching every other
    propose step; never overwrites an operator's existing file. Without this, a
    freshly onboarded machine can walk through `propose`/`apply` successfully and
    still fail at the very first orchestrator spawn, since
    `default_model_for_agent()` requires a `routing.yaml` to resolve a default model
    and names `worktrail-routing --init` in that error. Unlike `enable_aspens`/
    `enable_gitnexus` this isn't gated behind an opt-in flag -- it's the fail-closed
    mitigation itself, not an add-on. Returns (changed, warning)."""
    from ..router.routing_cli import STARTER_ROUTING_YAML, _routing_file_path

    path = _routing_file_path()
    if path.exists():
        return False, None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STARTER_ROUTING_YAML, encoding="utf-8")
    return True, None


# --------------------------------------------------------------------------
# OpenSpec scaffold
# --------------------------------------------------------------------------


def init_openspec(repo: Path) -> tuple[bool, str | None]:
    """`openspec init --tools none` -- just the openspec/{config.yaml,specs/,
    changes/} scaffold. Deliberately `--tools none`: worktrail's own plugin
    already bundles the OpenSpec Claude Code integration (commands/opsx/*.md,
    skills/openspec-*), lightly edited from upstream's generated output (see
    this repo's own AGENTS.md) -- running `--tools claude` per onboarded repo
    would generate a second, un-vetted copy that conflicts with it. Returns
    (changed, warning)."""
    if (repo / "openspec" / "config.yaml").is_file():
        return False, None
    proc = _run(
        [
            "npx",
            "--yes",
            OPENSPEC_PACKAGE,
            "init",
            "--tools",
            "none",
            "--no-animation",
            str(repo),
        ],
    )
    if proc.returncode != 0:
        return (
            False,
            f"openspec init failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )
    return True, None


# --------------------------------------------------------------------------
# gh / git helpers
# --------------------------------------------------------------------------


def _run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
    kw.setdefault("check", False)
    return subprocess.run(cmd, capture_output=True, text=True, **kw)  # noqa: PLW1510 -- check defaulted via setdefault above


def resolve_gh_repo(repo: Path) -> str | None:
    p = _run(["git", "-C", str(repo), "remote", "get-url", "origin"])
    if p.returncode != 0:
        return None
    url = p.stdout.strip()
    if "github.com" not in url:
        return None
    return url.rstrip("/").removesuffix(".git").split("github.com", 1)[-1].lstrip(":/")


def resolve_repo_display_name(repo: Path) -> str:
    """The repo's own name (from `owner/repo` on `origin`), not the directory
    basename `--repo` was invoked with -- a worktree checkout conventionally
    lives at `<repo>-worktrees/<branch>/`, so `repo.name` there is the branch
    name, not the repo name."""
    gh_repo = resolve_gh_repo(repo)
    if gh_repo and "/" in gh_repo:
        return gh_repo.split("/", 1)[1]
    return repo.name


def _gh_raw(args: list[str]) -> str | None:
    p = _run(["gh", *args])
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def current_default_branch(gh_repo: str) -> str | None:
    return _gh_raw(["api", f"repos/{gh_repo}", "-q", ".default_branch"])


def branch_sha(gh_repo: str, branch: str) -> str | None:
    return _gh_raw(["api", f"repos/{gh_repo}/branches/{branch}", "-q", ".commit.sha"])


def branch_exists(gh_repo: str, branch: str) -> bool:
    return _run(["gh", "api", f"repos/{gh_repo}/branches/{branch}"]).returncode == 0


def create_branch(gh_repo: str, branch: str, sha: str) -> bool:
    p = _run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{gh_repo}/git/refs",
            "-f",
            f"ref=refs/heads/{branch}",
            "-f",
            f"sha={sha}",
        ]
    )
    return p.returncode == 0


def rename_branch(gh_repo: str, old: str, new: str) -> bool:
    p = _run(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{gh_repo}/branches/{old}/rename",
            "-f",
            f"new_name={new}",
        ]
    )
    return p.returncode == 0


def set_default_branch(gh_repo: str, branch: str) -> bool:
    p = _run(
        [
            "gh",
            "api",
            "--method",
            "PATCH",
            f"repos/{gh_repo}",
            "-f",
            f"default_branch={branch}",
        ]
    )
    return p.returncode == 0


def get_delete_branch_on_merge(gh_repo: str) -> bool | None:
    raw = _gh_raw(["api", f"repos/{gh_repo}", "-q", ".delete_branch_on_merge"])
    if raw is None:
        return None
    return raw.strip().lower() == "true"


def set_delete_branch_on_merge(gh_repo: str) -> bool:
    p = _run(
        [
            "gh",
            "api",
            "--method",
            "PATCH",
            f"repos/{gh_repo}",
            "-f",
            "delete_branch_on_merge=true",
        ]
    )
    return p.returncode == 0


def _list_live_rulesets(gh_repo: str) -> list[dict[str, Any]]:
    p = _run(["gh", "api", f"repos/{gh_repo}/rulesets"])
    if p.returncode != 0:
        return []
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def apply_ruleset(gh_repo: str, ruleset: dict[str, Any]) -> tuple[bool, str]:
    """PUT-then-reverify, mirroring ruleset-fleet-rollout.py's live-apply
    idiom: create if no live ruleset shares this name, else update in place,
    then re-fetch to confirm it actually landed."""
    live = _list_live_rulesets(gh_repo)
    existing = next((r for r in live if r.get("name") == ruleset.get("name")), None)
    payload = json.dumps(ruleset)
    if existing:
        action, args = (
            "updated",
            [
                "api",
                "--method",
                "PUT",
                f"repos/{gh_repo}/rulesets/{existing['id']}",
                "--input",
                "-",
            ],
        )
    else:
        action, args = (
            "created",
            [
                "api",
                "--method",
                "POST",
                f"repos/{gh_repo}/rulesets",
                "--input",
                "-",
            ],
        )
    p = _run(["gh", *args], input=payload)
    if p.returncode != 0:
        return False, f"{action} FAILED: {p.stderr.strip()}"
    live_after = _list_live_rulesets(gh_repo)
    match = next((r for r in live_after if r.get("name") == ruleset.get("name")), None)
    if not match:
        return (
            False,
            f"{action} succeeded but re-fetch found no ruleset named {ruleset.get('name')!r}",
        )
    return True, f"{action} and verified live"


def _gh_json_names(args: list[str]) -> list[str]:
    p = _run(["gh", *args])
    if p.returncode != 0:
        return []
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [item.get("name") for item in data if isinstance(item, dict)]


RELEASE_NOTES_APP_ID_VAR = "RELEASE_NOTES_APP_ID"
RELEASE_NOTES_APP_PRIVATE_KEY_SECRET = "RELEASE_NOTES_APP_PRIVATE_KEY"


def app_credential_state(gh_repo: str) -> dict[str, bool]:
    """Which of the two release-notes App credentials already exist on the repo."""
    variable_names = _gh_json_names(
        ["variable", "list", "--json", "name", "-R", gh_repo]
    )
    secret_names = _gh_json_names(["secret", "list", "--json", "name", "-R", gh_repo])
    return {
        "variable": RELEASE_NOTES_APP_ID_VAR in variable_names,
        "secret": RELEASE_NOTES_APP_PRIVATE_KEY_SECRET in secret_names,
    }


def app_credentials_configured(gh_repo: str) -> bool:
    """True only if both `RELEASE_NOTES_APP_ID` (a repo variable) and
    `RELEASE_NOTES_APP_PRIVATE_KEY` (a repo secret) are present -- the two
    credentials the rulesets drift-guard workflow's App-token mint step needs."""
    state = app_credential_state(gh_repo)
    return state["variable"] and state["secret"]


def provision_app_credentials(
    gh_repo: str,
    *,
    app_id: str | None = None,
    private_key_file: str | None = None,
) -> dict[str, str]:
    """Set whichever release-notes App credential is missing on the repo.

    Only a value supplied by the caller is written: `app_id` for the
    `RELEASE_NOTES_APP_ID` variable and the contents of `private_key_file`
    for the `RELEASE_NOTES_APP_PRIVATE_KEY` secret (fed via stdin so the key
    never appears in argv or output). Never echoes the key material."""
    state = app_credential_state(gh_repo)
    result: dict[str, str] = {}
    if state["variable"]:
        result["variable"] = "already set"
    elif app_id:
        p = _run(
            [
                "gh",
                "variable",
                "set",
                RELEASE_NOTES_APP_ID_VAR,
                "-R",
                gh_repo,
                "--body",
                app_id,
            ]
        )
        result["variable"] = (
            "ok" if p.returncode == 0 else f"FAILED: {p.stderr.strip()}"
        )
    else:
        result["variable"] = (
            f"missing (pass --release-notes-app-id or set ${RELEASE_NOTES_APP_ID_VAR})"
        )

    if state["secret"]:
        result["secret"] = "already set"
    elif private_key_file:
        try:
            private_key = (
                Path(private_key_file).expanduser().read_text(encoding="utf-8")
            )
        except OSError as exc:
            result["secret"] = f"FAILED to read private key file: {exc}"
        else:
            p = _run(
                [
                    "gh",
                    "secret",
                    "set",
                    RELEASE_NOTES_APP_PRIVATE_KEY_SECRET,
                    "-R",
                    gh_repo,
                ],
                input=private_key,
            )
            result["secret"] = (
                "ok" if p.returncode == 0 else f"FAILED: {p.stderr.strip()}"
            )
    else:
        result["secret"] = (
            "missing (pass --release-notes-app-private-key-file or set "
            "$RELEASE_NOTES_APP_PRIVATE_KEY_FILE)"
        )
    return result


# --------------------------------------------------------------------------
# propose
# --------------------------------------------------------------------------


def detect_state(repo: Path) -> dict[str, Any]:
    claude_md = repo / "CLAUDE.md"
    already_split = (
        claude_md.is_file()
        and claude_md.read_text(encoding="utf-8").strip() == "@AGENTS.md"
    )
    rulesets_dir = repo / ".github" / "rulesets"
    existing_rulesets = (
        sorted(p.name for p in rulesets_dir.glob("*.json"))
        if rulesets_dir.is_dir()
        else []
    )
    policy_exists = has_policy_file(repo)
    from ..router.routing_cli import _routing_file_path

    return {
        "claude_md_already_split": already_split,
        "agents_md_exists": (repo / "AGENTS.md").is_file(),
        "existing_rulesets": existing_rulesets,
        "policy_file_exists": policy_exists,
        "routing_config_exists": _routing_file_path().exists(),
        "openspec_initialized": (repo / "openspec" / "config.yaml").is_file(),
        "automerge_workflow_exists": (repo / AUTOMERGE_WORKFLOW_RELPATH).is_file(),
        "rulesets_drift_guard_exists": (
            repo / RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH
        ).is_file(),
        "rulesets_sync_script_exists": (repo / RULESETS_SYNC_SCRIPT_RELPATH).is_file(),
        "rulesets_requirements_exists": (
            repo / RULESETS_REQUIREMENTS_RELPATH
        ).is_file(),
        "openspec_validate_workflow_exists": (
            repo / OPENSPEC_VALIDATE_WORKFLOW_RELPATH
        ).is_file(),
        "dependabot_manifest_check_workflow_exists": (
            repo / DEPENDABOT_CHECK_WORKFLOW_RELPATH
        ).is_file(),
        "dependabot_manifest_check_script_exists": (
            repo / DEPENDABOT_CHECK_SCRIPT_RELPATH
        ).is_file(),
        "dependabot_manifest_check_requirements_exists": (
            repo / DEPENDABOT_CHECK_REQUIREMENTS_RELPATH
        ).is_file(),
        "pull_requests_doc_exists": (repo / PULL_REQUESTS_DOC_RELPATH).is_file(),
        "agents_md_links_pull_requests_doc": (
            (repo / "AGENTS.md").is_file()
            and PULL_REQUESTS_DOC_RELPATH
            in (repo / "AGENTS.md").read_text(encoding="utf-8")
        ),
        "gitleaks_workflow_exists": (repo / GITLEAKS_WORKFLOW_RELPATH).is_file(),
        "gitleaks_script_exists": (repo / GITLEAKS_SCRIPT_RELPATH).is_file(),
        "ci_jobs_discovered": discover_ci_checks(repo),
    }


def _content_drift(
    repo: Path, relpath: str, current_content: str
) -> dict[str, str] | None:
    on_disk = (repo / relpath).read_text(encoding="utf-8")
    if on_disk == current_content:
        return None
    return {
        "path": relpath,
        "detail": "content differs from what today's template would generate -- delete "
        "the file and re-run propose to regenerate it",
    }


def _ruleset_drift(repo: Path, branch: str, branch_model: str) -> dict[str, str] | None:
    relpath = f".github/rulesets/protect-{branch}.json"
    try:
        on_disk = json.loads((repo / relpath).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    baseline = build_ruleset_for_branch(branch, branch_model)
    if _ruleset_structural_view(on_disk) == _ruleset_structural_view(baseline):
        return None
    return {
        "path": relpath,
        "detail": "ruleset structure (merge methods, review-thread resolution, linear "
        "history) differs from today's template -- required_status_checks is "
        "intentionally excluded from this comparison since operators are "
        "expected to grow it over time; review the rest by hand",
    }


def compute_drift(
    repo: Path,
    state: dict[str, Any],
    branches: list[str],
    branch_model: str,
) -> list[dict[str, str]]:
    """Report-only: files `propose` owns and skips when already present,
    whose on-disk content no longer matches what today's generator would
    produce. Never auto-applied and `propose` never regenerates a file on
    its own account of this -- a human (or an agent on their behalf,
    presenting this list via a per-file question) decides whether to
    upgrade. Only worktrail-owned templates are checked; files meant for
    hand-editing (`.worktrail/policy.yaml`, `CLAUDE.md`/`AGENTS.md`) and
    third-party-tool state (`openspec/`, `.aspens.json`, `.gitnexus/`) are
    out of scope -- there is no single "current" content to diff them
    against."""
    drift: list[dict[str, str]] = []
    for branch in branches:
        if f"protect-{branch}.json" in state["existing_rulesets"]:
            found = _ruleset_drift(repo, branch, branch_model)
            if found:
                drift.append(found)
    if state["rulesets_sync_script_exists"]:
        found = _content_drift(repo, RULESETS_SYNC_SCRIPT_RELPATH, RULESETS_SYNC_PY)
        if found:
            drift.append(found)
    if state["rulesets_requirements_exists"]:
        found = _content_drift(
            repo, RULESETS_REQUIREMENTS_RELPATH, RULESETS_REQUIREMENTS_TXT
        )
        if found:
            drift.append(found)
    if state["rulesets_drift_guard_exists"]:
        found = _content_drift(
            repo,
            RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH,
            build_rulesets_drift_guard_workflow(branches),
        )
        if found:
            drift.append(found)
    if state["automerge_workflow_exists"]:
        found = _content_drift(
            repo, AUTOMERGE_WORKFLOW_RELPATH, build_automerge_workflow()
        )
        if found:
            drift.append(found)
    if state["openspec_validate_workflow_exists"]:
        found = _content_drift(
            repo, OPENSPEC_VALIDATE_WORKFLOW_RELPATH, build_openspec_validate_workflow()
        )
        if found:
            drift.append(found)
    return drift


def cmd_propose(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        print(f"error: {repo} is not a directory", file=sys.stderr)
        return 1

    state = detect_state(repo)
    if args.check:
        check_branches = branches_for_model(args.branch_model)
        check_result = dict(
            state, drift=compute_drift(repo, state, check_branches, args.branch_model)
        )
        print(json.dumps(check_result, indent=2) if args.as_json else check_result)
        return 0

    written: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []

    changed, warn = split_claude_md(repo)
    if warn:
        warnings.append(warn)
    elif changed:
        written += ["AGENTS.md", "CLAUDE.md"]
    else:
        skipped.append("CLAUDE.md/AGENTS.md (already split)")

    branches = branches_for_model(args.branch_model)
    rulesets_dir = repo / ".github" / "rulesets"
    # A job name earns a required_status_checks entry only when THIS run
    # writes the workflow it belongs to -- a workflow that was already there
    # was either already required or deliberately left informational, and
    # re-running `propose` must never grow the list either way.
    newly_written_checks = [
        name
        for name, already_present in (
            (
                OPENSPEC_VALIDATE_JOB_NAME,
                state["openspec_validate_workflow_exists"],
            ),
            (GITLEAKS_PR_DIFF_JOB_NAME, state["gitleaks_workflow_exists"]),
        )
        if not already_present
    ]
    required_check_configured = bool(newly_written_checks)
    for branch in branches:
        path = rulesets_dir / f"protect-{branch}.json"
        if path.is_file():
            patched = [
                name
                for name in newly_written_checks
                if patch_ruleset_required_check(path, name)
            ]
            if patched:
                written.append(
                    f"{path.relative_to(repo)} (patched: added "
                    f"{', '.join(patched)} to required_status_checks)"
                )
            else:
                skipped.append(str(path.relative_to(repo)))
            continue
        rulesets_dir.mkdir(parents=True, exist_ok=True)
        ruleset = build_ruleset_for_branch(
            branch, args.branch_model, newly_written_checks
        )
        path.write_text(json.dumps(ruleset, indent=2) + "\n", encoding="utf-8")
        written.append(str(path.relative_to(repo)))

    sync_script_path = repo / RULESETS_SYNC_SCRIPT_RELPATH
    if state["rulesets_sync_script_exists"]:
        skipped.append(f"{RULESETS_SYNC_SCRIPT_RELPATH} (already exists)")
    else:
        sync_script_path.parent.mkdir(parents=True, exist_ok=True)
        sync_script_path.write_text(RULESETS_SYNC_PY, encoding="utf-8")
        written.append(str(sync_script_path.relative_to(repo)))

    requirements_path = repo / RULESETS_REQUIREMENTS_RELPATH
    if state["rulesets_requirements_exists"]:
        skipped.append(f"{RULESETS_REQUIREMENTS_RELPATH} (already exists)")
    else:
        requirements_path.parent.mkdir(parents=True, exist_ok=True)
        requirements_path.write_text(RULESETS_REQUIREMENTS_TXT, encoding="utf-8")
        written.append(str(requirements_path.relative_to(repo)))

    drift_guard_path = repo / RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH
    if state["rulesets_drift_guard_exists"]:
        skipped.append(f"{RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH} (already exists)")
    else:
        drift_guard_path.parent.mkdir(parents=True, exist_ok=True)
        drift_guard_path.write_text(
            build_rulesets_drift_guard_workflow(branches), encoding="utf-8"
        )
        written.append(str(drift_guard_path.relative_to(repo)))

    dependabot_check_script_path = repo / DEPENDABOT_CHECK_SCRIPT_RELPATH
    if state["dependabot_manifest_check_script_exists"]:
        skipped.append(f"{DEPENDABOT_CHECK_SCRIPT_RELPATH} (already exists)")
    else:
        dependabot_check_script_path.parent.mkdir(parents=True, exist_ok=True)
        dependabot_check_script_path.write_text(
            DEPENDABOT_MANIFEST_CHECK_PY, encoding="utf-8"
        )
        written.append(str(dependabot_check_script_path.relative_to(repo)))

    dependabot_check_requirements_path = repo / DEPENDABOT_CHECK_REQUIREMENTS_RELPATH
    if state["dependabot_manifest_check_requirements_exists"]:
        skipped.append(f"{DEPENDABOT_CHECK_REQUIREMENTS_RELPATH} (already exists)")
    else:
        dependabot_check_requirements_path.parent.mkdir(parents=True, exist_ok=True)
        dependabot_check_requirements_path.write_text(
            DEPENDABOT_MANIFEST_CHECK_REQUIREMENTS_TXT, encoding="utf-8"
        )
        written.append(str(dependabot_check_requirements_path.relative_to(repo)))

    dependabot_check_workflow_path = repo / DEPENDABOT_CHECK_WORKFLOW_RELPATH
    if state["dependabot_manifest_check_workflow_exists"]:
        skipped.append(f"{DEPENDABOT_CHECK_WORKFLOW_RELPATH} (already exists)")
    else:
        dependabot_check_workflow_path.parent.mkdir(parents=True, exist_ok=True)
        dependabot_check_workflow_path.write_text(
            build_dependabot_manifest_check_workflow(branches), encoding="utf-8"
        )
        written.append(str(dependabot_check_workflow_path.relative_to(repo)))

    policy_path = repo / POLICY_RELPATH
    if state["policy_file_exists"]:
        skipped.append(f"{POLICY_RELPATH} (or a legacy policy filename) already exists")
    else:
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(
            default_policy_yaml(
                resolve_repo_display_name(repo),
                enable_aspens=args.with_aspens,
                pre_commit_cmd=detect_pre_commit_cmd(repo),
            ),
            encoding="utf-8",
        )
        written.append(str(policy_path.relative_to(repo)))

    changed, warn = ensure_routing_config()
    if warn:
        warnings.append(warn)
    elif changed:
        written.append(
            "routing.yaml (machine-wide, worktrail-routing --init -- run "
            "`worktrail-routing --check` to validate)"
        )
    else:
        skipped.append("routing.yaml (machine-wide, already exists)")

    if args.with_aspens:
        configured, warn = enable_aspens(repo)
        if warn:
            warnings.append(warn)
        elif configured:
            written.append(".aspens.json (aspens doc init)")
        else:
            skipped.append(".aspens.json (already configured)")

    if args.with_gitnexus:
        indexed, warn = enable_gitnexus(repo)
        if warn:
            warnings.append(warn)
        elif indexed:
            written.append(".gitnexus/ (gitnexus analyze)")
        else:
            skipped.append(".gitnexus/ (already indexed)")

    if state["openspec_initialized"]:
        skipped.append("openspec/config.yaml (already initialized)")
    else:
        ok, warn = init_openspec(repo)
        if warn:
            warnings.append(warn)
        elif ok:
            written.append("openspec/ (config.yaml, specs/, changes/)")

    automerge_path = repo / AUTOMERGE_WORKFLOW_RELPATH
    if state["automerge_workflow_exists"]:
        skipped.append(f"{AUTOMERGE_WORKFLOW_RELPATH} (already exists)")
    else:
        automerge_path.parent.mkdir(parents=True, exist_ok=True)
        automerge_path.write_text(build_automerge_workflow(), encoding="utf-8")
        written.append(str(automerge_path.relative_to(repo)))
        if not state["ci_jobs_discovered"] and not required_check_configured:
            warnings.append(
                "No CI jobs discovered and no required_status_checks configured -- the "
                "auto-merge workflow just written will merge any go:risk-low/medium-labeled "
                "PR with nothing else to gate it. Add required checks to "
                ".github/rulesets/*.json before applying risk labels to real PRs."
            )

    pr_doc_path = repo / PULL_REQUESTS_DOC_RELPATH
    if state["pull_requests_doc_exists"]:
        skipped.append(f"{PULL_REQUESTS_DOC_RELPATH} (already exists)")
    else:
        pr_doc_path.parent.mkdir(parents=True, exist_ok=True)
        pr_doc_path.write_text(build_pull_requests_doc(branches), encoding="utf-8")
        written.append(str(pr_doc_path.relative_to(repo)))

    changed, warn = ensure_agents_md_pr_pointer(repo)
    if warn:
        warnings.append(warn)
    elif changed:
        written.append(f"AGENTS.md (linked {PULL_REQUESTS_DOC_RELPATH})")
    else:
        skipped.append(f"AGENTS.md (already links {PULL_REQUESTS_DOC_RELPATH})")

    openspec_validate_path = repo / OPENSPEC_VALIDATE_WORKFLOW_RELPATH
    if state["openspec_validate_workflow_exists"]:
        skipped.append(f"{OPENSPEC_VALIDATE_WORKFLOW_RELPATH} (already exists)")
    else:
        openspec_validate_path.parent.mkdir(parents=True, exist_ok=True)
        openspec_validate_path.write_text(
            build_openspec_validate_workflow(), encoding="utf-8"
        )
        written.append(str(openspec_validate_path.relative_to(repo)))

    gitleaks_path = repo / GITLEAKS_WORKFLOW_RELPATH
    if state["gitleaks_workflow_exists"]:
        skipped.append(f"{GITLEAKS_WORKFLOW_RELPATH} (already exists)")
    else:
        gitleaks_path.parent.mkdir(parents=True, exist_ok=True)
        gitleaks_path.write_text(build_gitleaks_workflow(branches), encoding="utf-8")
        written.append(str(gitleaks_path.relative_to(repo)))

    gitleaks_script_path = repo / GITLEAKS_SCRIPT_RELPATH
    if state["gitleaks_script_exists"]:
        skipped.append(f"{GITLEAKS_SCRIPT_RELPATH} (already exists)")
    else:
        gitleaks_script_path.parent.mkdir(parents=True, exist_ok=True)
        gitleaks_script_path.write_text(
            CHECK_GITLEAKS_SIGNAL_INTEGRITY_PY, encoding="utf-8"
        )
        written.append(str(gitleaks_script_path.relative_to(repo)))

    drift = compute_drift(repo, state, branches, args.branch_model)

    result = {
        "repo": str(repo),
        "branch_model": args.branch_model,
        "written": written,
        "skipped": skipped,
        "warnings": warnings,
        "ci_jobs_discovered": state["ci_jobs_discovered"],
        "drift": drift,
    }
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"=== {repo} (branch model: {args.branch_model}) ===")
        for w in written:
            print(f"  wrote: {w}")
        for s in skipped:
            print(f"  skipped: {s}")
        for w in warnings:
            print(f"  warning: {w}")
        if drift:
            print(
                "  Drift found (skipped files that no longer match today's template --"
            )
            print(
                "  never auto-upgraded; review each and decide whether to regenerate):"
            )
            for d in drift:
                print(f"    - {d['path']}: {d['detail']}")
        if state["ci_jobs_discovered"]:
            print(
                "  CI jobs discovered (NOT auto-required -- review and add the ones that"
            )
            print(
                "  should gate merges to .github/rulesets/*.json before opening the PR):"
            )
            for c in state["ci_jobs_discovered"]:
                print(f"    - {c}")
        print()
        print(
            "Next: review the diff, commit, push, and open a PR. Run `apply` once it merges."
        )
    return 0


# --------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------


def cmd_apply(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    rulesets_dir = repo / ".github" / "rulesets"
    ruleset_files = (
        sorted(rulesets_dir.glob("protect-*.json")) if rulesets_dir.is_dir() else []
    )
    declared = {f.stem.removeprefix("protect-") for f in ruleset_files}
    if "main" in declared and declared & {"dev", "prd"}:
        print(
            f"error: {rulesets_dir} declares protect-main.json alongside "
            "protect-dev.json/protect-prd.json -- a repo is either main-only or "
            "dev/prd, not both",
            file=sys.stderr,
        )
        return 1
    if declared == {"main"}:
        branch_model = "main"
    elif {"dev", "prd"} <= declared:
        branch_model = "3" if "stg" in declared else "2"
    else:
        print(
            f"error: expected protect-dev.json and protect-prd.json (or a lone "
            f"protect-main.json) under {rulesets_dir} "
            "-- run `propose` first and merge its PR",
            file=sys.stderr,
        )
        return 1

    gh_repo = resolve_gh_repo(repo)
    if not gh_repo:
        print(
            "error: could not resolve GitHub owner/repo from `git remote get-url origin`",
            file=sys.stderr,
        )
        return 1

    result: dict[str, Any] = {
        "repo": gh_repo,
        "branch_model": branch_model,
        "branches": {},
        "rulesets": {},
        "warnings": [],
    }

    current_default = current_default_branch(gh_repo)
    if current_default is None:
        print(
            f"error: could not read the current default branch for {gh_repo}",
            file=sys.stderr,
        )
        return 1

    if branch_model == "main":
        # Trunk-only: no branch is ever created, renamed, or flipped. Fail
        # closed if the repo's default is not already `main`.
        if current_default != "main":
            print(
                f"error: branch model is main-only but the default branch of "
                f"{gh_repo} is '{current_default}', not 'main' -- apply never "
                "migrates branches; rename it to main first",
                file=sys.stderr,
            )
            return 1
        result["default_branch"] = "already main"
    elif current_default in ("dev", "prd"):
        # Idempotent re-run: either the whole migration already succeeded
        # (default is 'dev') or it's mid-way (renamed to 'prd' but the
        # default flip below hasn't landed yet). Either way `current_default`
        # is no longer the pre-migration branch name -- renaming it to 'prd'
        # here would rename 'dev' itself.
        result["warnings"].append(
            f"default branch is already '{current_default}' -- branch setup looks "
            "already done, skipping create/rename"
        )
    else:
        base_sha = branch_sha(gh_repo, current_default)
        if base_sha is None:
            print(
                f"error: could not read the tip SHA of '{current_default}'",
                file=sys.stderr,
            )
            return 1
        for branch in ["dev", "stg"] if branch_model == "3" else ["dev"]:
            if branch_exists(gh_repo, branch):
                result["branches"][branch] = "already existed"
                continue
            ok = create_branch(gh_repo, branch, base_sha)
            result["branches"][branch] = "created" if ok else "FAILED to create"
        ok = rename_branch(gh_repo, current_default, "prd")
        result["branches"][current_default] = (
            "renamed to prd" if ok else "FAILED to rename to prd"
        )

    if branch_model != "main":
        new_default = current_default_branch(gh_repo)
        if new_default == "dev":
            result["default_branch"] = "already dev"
        else:
            ok = set_default_branch(gh_repo, "dev")
            result["default_branch"] = "set to dev" if ok else "FAILED to set to dev"

    if get_delete_branch_on_merge(gh_repo):
        result["delete_branch_on_merge"] = "already enabled"
    else:
        ok = set_delete_branch_on_merge(gh_repo)
        result["delete_branch_on_merge"] = "enabled" if ok else "FAILED to enable"

    rulesets_failed = False
    for f in ruleset_files:
        try:
            ruleset = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            result["rulesets"][f.name] = f"FAILED to parse: {exc}"
            rulesets_failed = True
            continue
        ok, detail = apply_ruleset(gh_repo, ruleset)
        result["rulesets"][f.name] = detail
        if not ok:
            rulesets_failed = True

    result["labels"] = ensure_repo_default_labels(gh_repo)
    if (repo / AUTOMERGE_WORKFLOW_RELPATH).is_file():
        result["labels"].update(ensure_automerge_labels(gh_repo))
    labels_failed = any("FAILED" in status for status in result["labels"].values())

    credentials_failed = False
    if not app_credentials_configured(gh_repo):
        app_id = getattr(args, "release_notes_app_id", None)
        key_file = getattr(args, "release_notes_app_private_key_file", None)
        app_id = app_id if isinstance(app_id, str) and app_id else None
        key_file = key_file if isinstance(key_file, str) and key_file else None
        if app_id or key_file:
            result["app_credentials"] = provision_app_credentials(
                gh_repo, app_id=app_id, private_key_file=key_file
            )
            credentials_failed = any(
                "FAILED" in status for status in result["app_credentials"].values()
            )
        if not app_credentials_configured(gh_repo):
            result["warnings"].append(
                "rulesets drift-guard workflow will skip -- install the release-notes GitHub App "
                "on this repo and set the RELEASE_NOTES_APP_ID variable / "
                "RELEASE_NOTES_APP_PRIVATE_KEY secret to enable it"
            )

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"=== {gh_repo} ===")
        for branch, status in result["branches"].items():
            print(f"  branch {branch}: {status}")
        print(f"  default branch: {result['default_branch']}")
        print(f"  delete branch on merge: {result['delete_branch_on_merge']}")
        for name, status in result["rulesets"].items():
            print(f"  ruleset {name}: {status}")
        for name, status in result.get("labels", {}).items():
            print(f"  label {name}: {status}")
        for name, status in result.get("app_credentials", {}).items():
            print(f"  app credential {name}: {status}")
        for w in result["warnings"]:
            print(f"  warning: {w}")
        if branch_model != "main":
            print()
            print("Manual follow-up:")
            print(
                "  - retarget any other open PRs from the old default branch onto dev"
            )
            print("  - local clones: git fetch origin && git switch dev")

    failed = (
        any("FAILED" in str(v) for v in result["branches"].values())
        or "FAILED" in str(result.get("default_branch", ""))
        or "FAILED" in str(result.get("delete_branch_on_merge", ""))
        or rulesets_failed
        or labels_failed
        or credentials_failed
    )
    return 1 if failed else 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    subs = parser.add_subparsers(dest="command", required=True)

    propose_p = subs.add_parser(
        "propose",
        help="write AGENTS.md/CLAUDE.md, .github/rulesets/*.json, .worktrail/policy.yaml, "
        "an OpenSpec scaffold, and an auto-merge workflow into --repo",
    )
    propose_p.add_argument("--repo", required=True)
    propose_p.add_argument(
        "--branch-model",
        choices=("2", "3", "main"),
        default="2",
        help="2 = dev/prd (default -- use unless the repo has a real staging environment "
        "to gate against); 3 = dev/stg/prd; main = trunk-only (protect main, "
        "apply never creates/renames branches)",
    )
    propose_p.add_argument(
        "--check", action="store_true", help="report current state only; write nothing"
    )
    propose_p.add_argument(
        "--with-aspens",
        action="store_true",
        help="opt into the aspens skill-doc-sync add-on: declares add_ons.aspens in the "
        "seeded policy file and runs `aspens doc init` now instead of waiting for the "
        "repo's first orchestrated task",
    )
    propose_p.add_argument(
        "--with-gitnexus",
        action="store_true",
        help="opt into bootstrap GitNexus indexing: runs `gitnexus analyze --embeddings "
        "--index-only` now instead of waiting for the repo's first orchestrated task",
    )
    propose_p.add_argument("--json", action="store_true", dest="as_json")

    apply_p = subs.add_parser(
        "apply",
        help="after propose's PR merges: create branches, rename to prd, set the default "
        "branch to dev, enable delete-branch-on-merge, live-apply and verify the "
        "committed rulesets",
    )
    apply_p.add_argument("--repo", required=True)
    apply_p.add_argument(
        "--release-notes-app-id",
        default=os.environ.get("RELEASE_NOTES_APP_ID"),
        help="GitHub App client ID used to create the missing RELEASE_NOTES_APP_ID "
        "repo variable (default: $RELEASE_NOTES_APP_ID)",
    )
    apply_p.add_argument(
        "--release-notes-app-private-key-file",
        default=os.environ.get("RELEASE_NOTES_APP_PRIVATE_KEY_FILE"),
        help="path to the GitHub App private key PEM used to create the missing "
        "RELEASE_NOTES_APP_PRIVATE_KEY repo secret (default: "
        "$RELEASE_NOTES_APP_PRIVATE_KEY_FILE)",
    )
    apply_p.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)
    if args.command == "propose":
        return cmd_propose(args)
    if args.command == "apply":
        return cmd_apply(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
