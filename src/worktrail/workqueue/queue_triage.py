#!/usr/bin/env python3.14
"""Queue triage: repo-scoped dedup/staleness evaluation of the work queue.

Recommended cadence: monthly, or pre-drain weekly -- not nightly. A full
evaluation pass spawns one agent per repo group and costs on the order of
1M tokens over a non-trivial queue, while queue churn between runs is slow
enough that a tighter cadence would mostly re-spend tokens re-judging
briefs just reviewed.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..orchestrator.live import WorktreeAddError, bootstrap_worktree
from ..router import brief_probes, overlap_check
from ..router.dashboard import _resolve_repo_dir
from ..router.land_pr import LandRequest, land_pr
from ..shared.brief_frontmatter import read_frontmatter, split_frontmatter
from ..shared.homedir import worktrail_home
from . import decisions, dependency_freshness, premise_check, repo_inference
from .repo_inference import InferenceResult
from .score_candidates import _overlap_coefficient, _tokenize
from .slug import fallback_slugify
from .work_queue import (
    _awaiting_decision_info,
    _remove_fm_field,
    _set_fm_fields,
    claim,
    done,
    picked_dir,
    queue_dir,
    release,
    resolve,
)

logger = logging.getLogger(__name__)

_FOCUS_BODY_RE = re.compile(r"^##\s+Focus\s*$\r?\n(.+)$", re.MULTILINE)

NO_REPO_KEY = "__none__"


@contextmanager
def _evaluator_worktree(cwd: str | Path):
    """Give an evaluator a linked worktree when its checkout is canonical.

    Headless Codex workers are guarded against running in a canonical checkout.
    Evaluators only inspect repo state, but still need a valid linked-worktree
    cwd to launch. Existing worktrees are already isolated and pass through.
    """
    repo_root = Path(cwd).resolve()
    git_entry = repo_root / ".git"
    if git_entry.is_file():
        try:
            gitdir_line = git_entry.read_text(encoding="utf-8").strip()
            gitdir_value = gitdir_line.removeprefix("gitdir: ")
            gitdir = Path(gitdir_value)
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            is_linked_worktree = (gitdir / "commondir").is_file()
        except OSError:
            yield str(cwd)
            return
    else:
        is_linked_worktree = False

    if is_linked_worktree or not git_entry.is_dir():
        yield str(cwd)
        return

    has_head = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if has_head.returncode != 0:
        yield str(cwd)
        return

    from ..orchestrator.worktree import default_worktree_base

    worktree_base = default_worktree_base(repo_root)
    worktree_base.mkdir(parents=True, exist_ok=True)
    worktree = worktree_base / f".triage-evaluator-{uuid.uuid4().hex}"
    added = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(worktree)],
        check=False,
        capture_output=True,
        text=True,
    )
    if added.returncode != 0:
        detail = (added.stderr or added.stdout).strip()
        raise WorktreeAddError(f"triage evaluator worktree creation failed: {detail}")

    try:
        yield str(worktree)
    finally:
        removed = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "worktree",
                "remove",
                "--force",
                str(worktree),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if removed.returncode != 0:
            detail = (removed.stderr or removed.stdout).strip()
            logger.warning(
                "triage evaluator worktree cleanup failed for %s: %s", worktree, detail
            )


def _claim_or_reclaim_stale(brief_id: str, by: str) -> dict:
    """`claim()`, retried once after releasing a provably-dead owner's claim.

    An `already-claimed` result is only actionable if the caller can tell a
    live concurrent run from a claim abandoned mid-apply. `claim_liveness()`
    answers that from the pid/host the claim stamped, and only ever says
    "dead" on positive evidence. On dead, this force-releases and re-claims
    once; on anything else it returns the original result with a `detail`
    the caller can surface verbatim instead of asserting a concurrent run
    that may not exist (brief 20260918-180921).
    """
    res = claim(brief_id, by=by)
    if res["status"] != "already-claimed":
        return res
    liveness = res.get("owner_liveness", "unknown")
    if liveness != "dead":
        res = dict(res)
        res["detail"] = (
            "brief is already actioned by a concurrent triage run"
            if liveness == "live"
            else (
                "brief is already in picked/ and its owner's liveness cannot be "
                "determined (no claimed-by-pid, or claimed on another host). If no "
                f"run holds it, release it with: worktrail-work-queue release --by "
                f"{by} {brief_id}"
            )
        )
        return res
    path = res.get("path")
    released = release(brief_id, by=by, force=True)
    if released["status"] != "released":
        res = dict(res)
        res["detail"] = (
            f"brief's owner process is gone (stale claim at {path}) but releasing it "
            f"failed: {released.get('error') or released['status']}"
        )
        return res
    retry = claim(brief_id, by=by)
    if retry["status"] == "claimed":
        retry = dict(retry)
        retry["reclaimed_stale"] = True
        return retry
    retry = dict(retry)
    retry["detail"] = (
        "reclaimed a stale claim but the follow-up claim did not succeed: "
        f"{retry['status']}"
    )
    return retry


class BriefOwned(Exception):
    """A brief sits in `picked/` under another claimant (design D4)."""

    def __init__(self, brief_id: str, claimed_by: str | None, claimed_at: str | None):
        self.brief_id = brief_id
        self.claimed_by = claimed_by
        self.claimed_at = claimed_at
        super().__init__(
            f"{brief_id} owned by {claimed_by or '?'} (claimed-at {claimed_at or '?'})"
        )


class BriefMissing(Exception):
    """A brief id resolves in neither `queue/` nor `picked/`."""


class EmptyBrief(Exception):
    """A brief has no focus text to evaluate, or cannot be read (design D3)."""

    def __init__(self, brief_id: str, reason: str):
        self.brief_id = brief_id
        self.reason = reason
        super().__init__(f"{brief_id} ({reason})")


# The `question` a repo-less brief's `needs-decision` verdict files (both the
# evaluator prompt's own instruction, per D2/D8, and this module's own
# escalation matrix, per D5) -- a fixed string so `consume_repo_decision()`
# can recognize which answered decisions it owns without inspecting anything
# beyond the question text itself.
REPO_ASSIGNMENT_QUESTION = "Which repo should this brief target?"

# A re-home directive inside a free-form decision answer ("Re-home to the
# devops repo", "move it to worktrail") -- what `consume_repo_decision()`
# looks for when the answered question is *not* `REPO_ASSIGNMENT_QUESTION`.
# Group 1 is the repo name token, resolved via `_resolve_repo_dir()`.
_REHOME_DIRECTIVE_RE = re.compile(
    r"\b(?:re-?home|move|retarget|reassign)\b[^.\n]*?\bto\s+(?:the\s+)?"
    r"([A-Za-z0-9][A-Za-z0-9._/~-]*)(?:\s+repo\b)?",
    re.IGNORECASE,
)

# Tier the evaluator worker spawns under (design D3): routing, not this
# caller, owns the harness/model choice for a given tier.
DEFAULT_TIER = "t2-build"

VALID_VERDICT_TYPES = {
    "keep",
    "stale-close",
    "needs-update",
    "duplicate-of",
    "fold-into-change",
    "propose-change",
    "work-directly",
    "needs-decision",
}

# `propose-change`'s `proposed_change_name` must be a valid OpenSpec change id:
# lowercase alphanumerics separated by single hyphens, no leading/trailing/
# doubled hyphen.
_KEBAB_CASE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_TRIAGE_HEADING_RE = re.compile(r"^##\s+Triage\s+(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)

_NON_GOALS_MARKER_RE = re.compile(
    r"(?:"
    r"^##\s+Non-Goals\s*$|"
    r"^\*\*(?:Non-Goals|Out of scope)\:\*\*|"
    r"^-\s+\*\*(?:Non-goals|Out of scope)\*\*:"
    r")"
    r".*?(?=^ {0,3}#{1,6}(?:\s|$)|\Z)",
    re.MULTILINE | re.DOTALL,
)

# `work-directly` requires evidence citing a specific test, check, or command
# (per the evaluator prompt's step 2b) rather than evidence that only restates
# the brief's description. Matches one of the common reproduction vocabulary
# words/tool names the prompt's own examples use ("reproduces via pytest ...",
# "confirmed via make lint") -- deliberately permissive about *which*
# command/test/check is cited, but every alternative requires an actual named
# tool or verb, never a bare backtick-quoted span on its own (that would also
# match a file path or brief id with no command content at all) and never the
# bare English words "command" or "check", since prose can use those words
# while denying or merely discussing a reproduction reference (e.g. "no
# command needed" or "we should check whether this is still relevant"). `gh`/
# `git` count only with a known read/verify subcommand ("gh repo view", "git
# log") so prose like "git history" or "gh workflow" alone does not qualify;
# `grep`/`rg` count only with a flag ("grep -rn foo") so the bare verb "grep
# for it" does not. An inline interpreter invocation (`python3 -c '...'`,
# `python -m json.tool`) is a reproduction in its own right, but only with the
# `-c`/`-m` flag present: the bare interpreter name shows up in ordinary prose
# ("the python side of this", "a python 3.10 feature"), exactly as `grep`/`git`
# do, so the flag is what distinguishes a run command from a mention.
_REPRODUCTION_EVIDENCE_RE = re.compile(
    r"\bpytest\b"
    r"|\btests?/"
    r"|\bmake\s+\w+"
    r"|\bnpm\s+(?:run|test)\b"
    r"|\byarn\s+(?:run|test)\b"
    r"|\bgo\s+test\b"
    r"|\bcargo\s+test\b"
    r"|\bunittest\b"
    r"|\b(?:lint|mypy|ruff|tsc)\b"
    r"|\bgh\s+(?:pr|repo|api|run|issue|release)\b"
    r"|\bgit\s+(?:log|status|show|diff|grep|ls-files|rev-parse|branch|cherry|blame|worktree|fetch)\b"
    r"|\b(?:grep|rg)\s+-"
    r"|\b(?:python3?|py)\s+-[cm]\b"
    r"|\breproduces?\s+via\b"
    r"|\breproduced\s+via\b"
    r"|\bconfirmed\s+via\b",
    re.IGNORECASE,
)

# Codifies the 2026-07-31 pilot's lessons (see design.md's "Evaluator prompt
# template" decision): repo-fetch-first, a bounded per-brief tool-call budget,
# a memory check before raising a false alarm, and fail-open-to-`keep` on any
# undecidable case. One spawn per repo group, so `{repo}`/`{briefs}` describe
# a whole group, not a single brief. Kept as a module-level constant (not a
# file) so `tests/workqueue/test_queue_triage.py` can assert on it directly,
# matching how `drain.py` keeps `PROMPT` as an importable constant.
#
# `{briefs}` (built by `evaluate_group()`) carries each brief's 2.1-ranked
# fold/propose candidates inline, so the fold-into-change/propose-change/
# work-directly/needs-decision rules below can be stated once per group
# rather than duplicated per brief.
EVALUATOR_PROMPT_TEMPLATE = """\
You are triaging work-queue briefs for the repo group `{repo}` for staleness, \
duplication, and whether they belong folded into or proposed as an OpenSpec \
change. Evaluate ONLY the briefs listed below; do not scan the queue for \
others. This is a read-only evaluation: do not modify files, create commits, \
or open pull requests.

Mechanical premise check: each brief below also carries a deterministic \
premise check run before you were spawned (a quoted claim/path/command from \
its focus, confirmed or refuted against this repo's checkout). Treat a \
CONFIRMED entry as already-cited evidence -- you do not need to re-derive it \
yourself.

For every `stale-close`, include `failure_coverage`: one entry per independently \
reported failure in that brief's focus, with `failure` copied verbatim from one \
focus item and `evidence` resolving that specific failure. If any reported \
failure lacks coverage, use `keep`.

Dependency freshness (checked before you were spawned; one line per tracked \
npm package root, comparing `node_modules/` against `package-lock.json`):
{dependency_freshness}
Output from a root whose status is `stale` or `unknown` is NOT evidence: a \
stale or half-installed tree fails for reasons that say nothing about the \
brief. Do not use test/build output from such a root to justify \
`stale-close`, `needs-update`, `work-directly`, or a claim that "no candidate \
fits". Prefer `keep`, citing the affected root and its mismatches as the \
reason the check was inconclusive.

Briefs in this group (each with its ranked candidate target changes, if any):
{briefs}

Step 1 — repo check (do this first, before judging any brief):
Run `gh repo view --json isArchived,name -- {repo}` (skip this step if `{repo}` \
is `{no_repo_key}` — these briefs are cross-cutting and have no target repo). \
If the repo is confirmed archived or renamed away, every brief in this group is \
`stale-close` on that fact alone — no further per-brief evidence is required. \
If the check fails or is inconclusive (network error, ambiguous name, etc.), \
proceed to step 2 for every brief as normal.

Step 2 — per-brief evaluation:
For each brief above, spend at most 3-4 tool calls (e.g. `git log`, `gh pr list \
--search`, `grep`) confirming or refuting the brief's premise. Cite the specific \
PR, commit, or file you found as evidence — a verdict without cited evidence is \
invalid.

Step 2a — fold vs. propose vs. decide:
Each brief above lists its ranked candidate target changes (from the repo's \
active OpenSpec changes), if any were found. `fold-into-change` may only name \
`target_change` as one of *that brief's own* listed candidate ids — never a \
change that wasn't presented to you, even a plausible-looking one. A \
`fold-into-change` must also set `target_quote`: at least 12 characters copied \
*verbatim* from that candidate change's own `proposal.md`/`tasks.md`, which you \
must open and read first. Do not infer it from the candidate summary or score \
shown above, and do not restate the brief's own focus text -- apply re-checks \
the quote against those two files and refuses the fold if it is not found. If \
none of the listed candidates are a good fit but the brief still clearly belongs in \
this repo, use `propose-change` with a `target_repo` and a kebab-case \
`proposed_change_name` instead. If `{repo}` is `{no_repo_key}` (no target \
repo), `fold-into-change` is never valid for these briefs. {propose_target_rule} \
If the brief needs to land somewhere but none of these repos fit, or you \
cannot tell which one does, use `needs-decision` with a `question` asking \
which repo it belongs to, rather than guessing a target. A brief that \
lists a `Human decision` line above has that question settled by a human: \
treat the answer as binding, and never re-ask it via `needs-decision`.

Step 2b — work-directly requires reproduction evidence:
Use `work-directly` only when your evidence cites a specific test, check, or \
command that reproduces or confirms the brief's premise as directly \
actionable right now, naming the command itself (e.g. "reproduces via pytest \
tests/foo -k bar", "confirmed via `make lint`", "confirmed via `gh repo view`", \
"confirmed via `grep -rn foo src/`"). Evidence that only restates the brief's \
description, or says you "read" or "inspected" a file or log without naming a \
command, is not sufficient — apply will downgrade a `work-directly` verdict \
lacking one to `keep`, so prefer `keep` yourself when you don't have it. A \
CONFIRMED entry from a brief's mechanical premise check above counts as \
reproduction evidence on its own — cite it directly rather than re-running \
the same check yourself.

A `work-directly` verdict may also carry a `refuted_span`: one claim in the \
brief's own focus text your evidence refutes, copied *verbatim* from the focus \
text as shown above, optionally with a `corrected_span` giving the text that \
should replace it (omit it to simply drop the claim). Use this to correct a \
single wrong claim while still seeding the brief as directly actionable - a \
span covering the whole focus text is not a correction, and will downgrade the \
verdict to `keep` instead. `judgment_reason` stays `needs-update`-only: never \
set it on a `work-directly` verdict.

Step 2c — needs-update requires a mechanical-vs-judgment classification:
When your verdict is `needs-update`, say which kind of update it needs. If the \
correction is mechanical — a specific, quotable claim the brief makes that your \
cited code/paths refute, or a stale/archived target reference — set \
`refuted_span` to that claim copied *verbatim* from the brief's own focus text \
as shown above, plus an optional `corrected_span` with the text that should \
replace it (omit it to simply drop the refuted claim). If instead resolving the \
brief needs a genuine human call — an ambiguous claim priority, conflicting \
requirements, a scope or policy decision — set `judgment_reason` explaining what \
must be decided, and no `refuted_span`. Never set both, and never set a \
`refuted_span` you cannot quote verbatim from the focus text above.

For a `keep` verdict, set `blocked_on` to a single line when the brief is valid
but blocked by something other than a queue-brief prerequisite (for example, a
dependency in another repo, an upstream PR or branch that must land, or an
out-of-band operator action) and it cannot be given a date. Never use it for a
queue-brief prerequisite. Echo the brief's current `blocked-on:` value when the
blocker is still unresolved or you cannot verify it cleared; use an empty string
only when evidence shows it cleared.

Step 3 — memory check before raising an alarm:
Before flagging anything you observe as a live operational concern, check \
{memory_index} for whether it already documents the same state as expected or \
known. If it does, that is not new evidence of staleness or a problem — treat \
it as confirming the brief's premise rather than refuting it.

Step 4 — fail open:
If evidence is inconclusive after steps 1-3, do not guess: verdict `keep` and \
record what you checked and why it was inconclusive as the evidence.

For each brief, output one JSON object with exactly these fields (omit fields \
that don't apply to your chosen verdict, or set them null):
{{"brief_id": "...", "verdict": "keep|stale-close|needs-update|duplicate-of|\
fold-into-change|propose-change|work-directly|needs-decision", "duplicate_of": \
"<brief-id or null>", "target_change": "<one of the brief's listed candidate \
ids, for fold-into-change only>", "target_quote": "<>=12 characters copied \
verbatim from that candidate change's own proposal.md/tasks.md, for \
fold-into-change only>", "target_repo": "<repo, for propose-change \
only>", "proposed_change_name": "<kebab-case id, for propose-change only>", \
"question": "<for needs-decision only>", "refuted_span": "<verbatim span of \
the brief's focus text your evidence refutes, for a mechanical needs-update or \
a correcting work-directly>", "corrected_span": "<optional replacement for \
refuted_span, for a mechanical needs-update or a correcting work-directly>", \
"judgment_reason": "<what a human must decide, for a judgment needs-update \
only>", "blocked_on": "<single-line external blocker for keep; empty only when \
evidence shows it cleared>", "evidence": "<cited PR/commit/file/\
test, or why inconclusive for a fail-open keep>", "confidence": \
"high|medium|low", "failure_coverage": [{{"failure": "verbatim focus item", \
"evidence": "evidence resolving this failure"}}]}}
"""


# 3.2's `propose-change` apply action spawns a second, separate agent (after
# `openspec new change` has scaffolded the change directory) to author the
# actual proposal/design/specs/tasks content -- the triage evaluator prompt
# above only ever *decides* a brief deserves its own change, it never drafts
# one. Kept as a module-level constant for the same reason
# `EVALUATOR_PROMPT_TEMPLATE` is: `tests/workqueue/test_queue_triage.py` can
# assert on it directly.
PROPOSE_CHANGE_PROMPT_TEMPLATE = """\
You are authoring a new OpenSpec change for the repo `{repo}`, proposed as \
`{proposed_change_name}` by queue-triage from work-queue brief `{brief_id}`.

The change directory already exists at \
`openspec/changes/{proposed_change_name}/` (scaffolded via `openspec new \
change {proposed_change_name}`). Write its `proposal.md`, `design.md` (only \
if the change is complex enough to warrant one), the delta spec(s) under \
`specs/`, and `tasks.md` -- follow this repo's own OpenSpec conventions \
(inspect a couple of existing changes under `openspec/changes/` for the \
expected shape if unsure).

Brief evidence (why this change is being proposed):
{evidence}

When you are done, the change must pass BOTH of these before finishing --
run each yourself and fix any reported problem:
1. `openspec validate {proposed_change_name} --strict`
2. `worktrail-compile openspec/changes/{proposed_change_name}` -- this \
checks `tasks.md` for problems `openspec validate` does not catch, such as \
a same-file task chain or a task touching `src/` with no corresponding \
`tests/` task; fix `tasks.md` and re-run until it passes.
Do not `git commit` or `git push`; that is handled by the caller once \
you're done.
"""


def group_queue_by_repo(
    repos_root: str | Path | None = None,
) -> tuple[dict[str, list[Path]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Group every brief in `queue_dir()` by its frontmatter `repo:` value.

    A brief with no `repo` field, or a null/empty one, first runs a pre-pass
    (design D2/D8) before falling into the single `"__none__"` group: an
    answered repo-assignment decision is consumed via
    `consume_repo_decision()`, and failing that, `repo_inference.infer_repo()`
    is tried against the brief's focus text. Either path that resolves a repo
    stamps it onto the brief (`_write_repo_inference()`) and uses it as this
    brief's group key instead of `"__none__"`. A brief already carrying a
    `repo:` value is never re-inferred, but an answered decision whose answer
    carries a re-home directive is still consumed for it: on success the brief
    is regrouped under its new repo in this same call, anything else leaves it
    in its existing group (never reported as `unresolvable`).

    In either branch, whenever `consume_repo_decision()` returns `None` the
    brief's answered decision (if any) is consumed as free-form guidance via
    `consume_answered_guidance()` instead -- noted on the brief and archived,
    but joining neither `inferred` nor `unresolvable`. A repo-less brief only
    falls through to `infer_repo()` after both consumers have declined.

    Returns `(groups, inferred, unresolvable)`: `inferred` is one entry per
    brief the pre-pass resolved this call (decision or inference alike),
    `unresolvable` is one entry per brief whose answered repo-assignment
    decision's answer could not be resolved to a known checkout (left
    completely untouched, for the caller to report).
    """
    groups: dict[str, list[Path]] = {}
    inferred: list[dict[str, Any]] = []
    unresolvable: list[dict[str, Any]] = []
    d = queue_dir()
    if not d.is_dir():
        return groups, inferred, unresolvable
    for path in sorted(f for f in d.iterdir() if f.is_file() and f.suffix == ".md"):
        fm = read_frontmatter(path)
        repo = fm.get("repo")
        key = repo.strip() if isinstance(repo, str) and repo.strip() else NO_REPO_KEY
        if key == NO_REPO_KEY:
            decision_outcome = consume_repo_decision(path, repos_root)
            if decision_outcome is not None:
                if decision_outcome.get("resolved"):
                    key = decision_outcome["repo"]
                    inferred.append(decision_outcome)
                else:
                    unresolvable.append(decision_outcome)
            else:
                consume_answered_guidance(path)
                result = repo_inference.infer_repo(_brief_focus(path), repos_root)
                if result.repo:
                    _write_repo_inference(path, result)
                    key = result.repo
                    inferred.append(
                        {"path": path, "repo": result.repo, "rule": result.rule}
                    )
        else:
            decision_outcome = consume_repo_decision(path, repos_root)
            if decision_outcome is None:
                consume_answered_guidance(path)
            elif decision_outcome.get("resolved"):
                key = decision_outcome["repo"]
                inferred.append(decision_outcome)
        groups.setdefault(key, []).append(path)
    return groups, inferred, unresolvable


@dataclass
class TriageNote:
    """One `## Triage <date>` section, as parsed by `triage_history()`.

    `verdict` is the section's first non-blank line's `verdict: <x>` value, or
    `"legacy"` when the section predates that convention (e.g. a plain-text
    `_apply_needs_update()`/`_apply_work_directly()` note) or has no non-blank
    line at all. `keep_count` is the section's `keep-count: <n>` line, parsed
    as an int, or `None` when the section carries none (every verdict but
    `keep`).
    """

    date: datetime.date
    verdict: str
    keep_count: int | None = None


_TRIAGE_VERDICT_LINE_RE = re.compile(r"^verdict:\s*(\S.*?)\s*$")
_TRIAGE_KEEP_COUNT_LINE_RE = re.compile(r"^keep-count:\s*(\d+)\s*$")


def triage_history(path: Path) -> list[TriageNote]:
    """Every `## Triage <date>` section in `path`'s body, oldest first.

    Shares `is_recently_triaged()`'s lenient error handling: an unreadable
    file or a body with no `## Triage` sections returns `[]` rather than
    raising, and a section whose heading date fails to parse is skipped
    rather than aborting the whole scan.
    """
    try:
        content = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    _, body = split_frontmatter(content)

    headings = list(_TRIAGE_HEADING_RE.finditer(body))
    notes: list[TriageNote] = []
    for i, m in enumerate(headings):
        try:
            date = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        start = m.end()
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        section = body[start:end]

        verdict = "legacy"
        for line in section.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            vm = _TRIAGE_VERDICT_LINE_RE.match(stripped)
            if vm:
                verdict = vm.group(1)
            break

        keep_count: int | None = None
        for line in section.splitlines():
            km = _TRIAGE_KEEP_COUNT_LINE_RE.match(line.strip())
            if km:
                keep_count = int(km.group(1))
                break

        notes.append(TriageNote(date=date, verdict=verdict, keep_count=keep_count))
    return notes


def consecutive_keep_count(path: Path) -> int:
    """Length of the trailing run of `verdict: keep` notes in `path`'s `triage_history()`.

    Reads back to back with `_apply_keep()`'s writes: each new `keep` note's
    `keep-count:` is this count plus one, so a subsequent run's escalation
    check (4.2) can read the streak straight off the file.
    """
    count = 0
    for note in reversed(triage_history(path)):
        if note.verdict != "keep":
            break
        count += 1
    return count


# `## Triage` notes that record queue-time bookkeeping rather than an
# evaluator's outcome: they never count toward `is_recently_triaged()`.
_NON_TRIAGE_VERDICTS = frozenset({"repo-inferred", "decision-answered"})


def is_recently_triaged(path: Path, within_days: int) -> bool:
    """True if `path`'s most recent triage-outcome ``## Triage`` section is within `within_days`.

    Lenient like the rest of this module's date handling (`work_queue._is_not_yet_due`,
    `_recently_released_info`): an unreadable file, a body with no `## Triage` section, or
    every such section carrying an unparsable date all fall through to False rather than
    raising, since a dedup check that can't confirm recency must not block a brief from
    being evaluated. Per design D2, a `verdict: repo-inferred` note (queue-time repo
    inference, not a triage outcome) never counts toward this window on its own, and
    neither does a `verdict: decision-answered` note (`consume_answered_guidance()`'s
    record of a human answer, which exists precisely so the brief *is* re-evaluated).
    """
    dates = [
        n.date for n in triage_history(path) if n.verdict not in _NON_TRIAGE_VERDICTS
    ]
    if not dates:
        return False

    most_recent = max(dates)
    age_days = (datetime.date.today() - most_recent).days
    return age_days <= within_days


def has_unresolved_decision(path: Path) -> bool:
    """True if `path` carries an `awaiting-decision:` link still `open` or `answered`.

    Mirrors `work_queue._awaiting_decision_info()`'s own reading (already used by
    `claim()`'s warnings and `list_queue()`'s `blocked` flag): `resolved` (a human
    answered and the answer was consumed) and no link at all both read as "not
    unresolved". Per design D8 ("needs-decision ... reuses ... the existing
    'awaiting decision' skip"), a brief still genuinely waiting on a human must not
    be re-evaluated by a later `evaluate` run before that answer lands.
    """
    return _awaiting_decision_info(path)["decision_status"] in ("open", "answered")


_DEFAULT_TRIAGE_KEEP_LIMIT = 2
_DEFAULT_TRIAGE_MAX_QUEUE_AGE_DAYS = 14


def _escalation_limits(repo: str | None) -> tuple[int, int]:
    """`(triage_keep_limit, triage_max_queue_age_days)` for `repo`, per design D5.

    Read via `router.policy.load_policy(Path(repo))`, mirroring `_repo_wip_cap()`
    (a plain `.get(..., default)` read works whether or not either key has a
    formal schema entry). `repo` falsy/`NO_REPO_KEY` -- a repo-less brief has no
    policy file to read -- and a non-int policy value both fall back to this
    module's defaults (2 keeps, 14 days).
    """
    keep_limit, max_age = _DEFAULT_TRIAGE_KEEP_LIMIT, _DEFAULT_TRIAGE_MAX_QUEUE_AGE_DAYS
    if not repo or repo == NO_REPO_KEY:
        return keep_limit, max_age

    from ..router import policy as policy_mod

    policy = policy_mod.load_policy(Path(repo))
    configured_keep_limit = policy.get("triage_keep_limit", keep_limit)
    configured_max_age = policy.get("triage_max_queue_age_days", max_age)
    if isinstance(configured_keep_limit, int) and not isinstance(
        configured_keep_limit, bool
    ):
        keep_limit = configured_keep_limit
    if isinstance(configured_max_age, int) and not isinstance(configured_max_age, bool):
        max_age = configured_max_age
    return keep_limit, max_age


def escalation_due(path: Path, repo: str | None) -> str | None:
    """`"keep-limit"`, `"queue-age"`, or `None` -- whether `path` is due for escalation.

    Per design D5: a brief whose trailing `keep` streak
    (`consecutive_keep_count()`) has reached `repo`'s `triage_keep_limit` is due
    on `"keep-limit"`; otherwise a brief whose `created` frontmatter age has
    reached `triage_max_queue_age_days` is due on `"queue-age"` -- checked in
    that order, since a brief already at its keep limit is escalated for that
    reason regardless of how old it also happens to be. Neither condition met
    (or `created` missing/unparsable) returns `None`.
    """
    keep_limit, max_age = _escalation_limits(repo)
    if consecutive_keep_count(path) >= keep_limit:
        return "keep-limit"

    created = read_frontmatter(path).get("created")
    if created:
        try:
            created_date = datetime.date.fromisoformat(str(created)[:10])
        except ValueError:
            created_date = None
        if created_date is not None:
            age_days = (datetime.date.today() - created_date).days
            if age_days >= max_age:
                return "queue-age"
    return None


def _work_directly_accepted(v: Verdict) -> bool:
    """True if `v` has reproduction evidence for `work-directly`, per design D6.

    Accepted on either half alone: the evidence text itself citing a specific
    test/check/command (`_REPRODUCTION_EVIDENCE_RE`), or `v.premise_check`
    carrying at least one `confirmed` entry (2.x's mechanical premise check --
    a confirmed needle is itself a reproduced claim, even when the evaluator's
    own prose evidence doesn't separately name a command). Used identically by
    `_apply_work_directly()` (apply-time) and `_preview_verdict()` (preview), so
    a `--confirm` run and its own preview never disagree about which
    `work-directly` verdicts would be downgraded.
    """
    if _REPRODUCTION_EVIDENCE_RE.search(v.evidence or ""):
        return True
    return any(p.get("confirmed") for p in (v.premise_check or []))


_BRIEF_ID_TIMESTAMP_RE = re.compile(r"^\d{8}-\d{6}-")


def _kebab_from_brief_id(brief_id: str) -> str:
    """A valid `_KEBAB_CASE_RE` change-name slug derived from `brief_id`.

    Strips the `create_handoff.create()`-authored `YYYYMMDD-HHMMSS-` timestamp
    prefix first; the remainder is already a kebab-case slug for a normally
    authored brief id and is used as-is. Falls back to
    `slug.fallback_slugify()` for anything else (a hand-authored or malformed
    id) so `escalate()`'s `propose-change` verdict always carries a
    `_KEBAB_CASE_RE`-valid `proposed_change_name`.
    """
    stripped = _BRIEF_ID_TIMESTAMP_RE.sub("", brief_id)
    if _KEBAB_CASE_RE.fullmatch(stripped):
        return stripped
    return fallback_slugify(stripped, default="escalated-brief")


def escalate(
    v: Verdict, path: Path, repo: str | None, candidates: list[str]
) -> Verdict:
    """Apply the design D5 escalation matrix to `v`, if it is due.

    Only rewrites a verdict that would otherwise resolve to `keep` at apply
    time and whose brief is due (`escalation_due()` is not `None`) -- any
    other verdict is returned unchanged, since escalation exists only to break
    a brief out of an indefinite keep streak or queue-age staleness, never to
    override an evaluator's own non-`keep` decision. On a due `keep`:

    1. `repo` falsy/`NO_REPO_KEY`: `needs-decision` with `REPO_ASSIGNMENT_QUESTION`
       -- there is no repo to propose/fold/work against.
    2. `_work_directly_accepted(v)`: `work-directly` -- the brief's own evidence
       or premise check already reproduces its premise, so escalation converts
       the stalled keep straight into direct work rather than more process.
    3. `repo`'s WIP cap (re-read via `_propose_change_wip_cap_status()`, an
       apply-time-fresh check, matching `_propose_change_over_cap()`) is not at
       or over: `propose-change`, with `proposed_change_name` derived from the
       brief id (`_kebab_from_brief_id()`).
    4. Over cap with `candidates`: `fold-into-change` into `candidates[0]`
       (`target_change = "<repo>:change:<candidates[0]>"`, distinguishing an
       escalation-driven fold from an evaluator-decided one).
    5. Over cap with no `candidates`: `needs-decision` -- there is nothing
       automatic left to try.

    `duplicate_of`/`target_repo`/`question` etc. are set only for the rows that
    need them; every other Verdict field (`evidence`, `confidence`, `repo`,
    `premise_check`, `dependency_freshness`) is carried over from `v` unchanged, with `escalation` set
    to the triggering reason (`"keep-limit"`/`"queue-age"`) for `write_report()`.
    """
    if v.verdict != "keep":
        return v
    reason = escalation_due(path, repo)
    if reason is None:
        return v

    carried = {
        "brief_id": v.brief_id,
        "evidence": v.evidence,
        "confidence": v.confidence,
        "repo": v.repo,
        "premise_check": v.premise_check,
        "dependency_freshness": v.dependency_freshness,
        "escalation": reason,
    }

    if not repo or repo == NO_REPO_KEY:
        return Verdict(
            **carried,
            verdict="needs-decision",
            duplicate_of=None,
            question=REPO_ASSIGNMENT_QUESTION,
        )

    if _work_directly_accepted(v):
        return Verdict(**carried, verdict="work-directly", duplicate_of=None)

    cap_probe = Verdict(
        brief_id=v.brief_id,
        verdict="propose-change",
        duplicate_of=None,
        evidence=v.evidence,
        repo=repo,
    )
    _repo, cap, count = _propose_change_wip_cap_status(cap_probe)
    over_cap = cap > 0 and count >= cap
    if not over_cap:
        return Verdict(
            **carried,
            verdict="propose-change",
            duplicate_of=None,
            target_repo=repo,
            proposed_change_name=_kebab_from_brief_id(v.brief_id),
        )

    if candidates:
        return Verdict(
            **carried,
            verdict="fold-into-change",
            duplicate_of=None,
            target_change=f"{repo}:change:{candidates[0]}",
        )

    return Verdict(
        **carried,
        verdict="needs-decision",
        duplicate_of=None,
        question=(
            f"Brief '{v.brief_id}' is escalation-due ({reason}) and repo "
            f"'{repo}' is at its WIP cap with no fold candidates to offer -- "
            "how should this proceed?"
        ),
    )


def inventory(
    within_days: int,
    repos_root: str | Path | None = None,
    exclude_repos: Collection[str] = (),
) -> tuple[
    dict[str, list[Path]],
    list[Path],
    list[Path],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Compose `group_queue_by_repo()` + `is_recently_triaged()` into an evaluation set.

    Briefs whose most recent `## Triage` section falls within `within_days` fail the
    dedup check and are excluded from the returned groups (so 2.x never re-evaluates
    them) but collected into `skipped` for report visibility -- unless the brief is
    escalation-due (`escalation_due()`, design D5): a due brief bypasses the dedup
    window entirely, since a keep streak or queue-age past the escalation threshold
    must not keep hiding behind a recent triage note. A brief with an unresolved
    pending decision (`has_unresolved_decision()`) is likewise excluded from the
    groups, but -- unlike a dedup skip -- is not added to `skipped`: it isn't a
    triage outcome to report on, it's simply not ready to be re-judged yet, and will
    resurface on its own once a human answers. A group left empty by filtering is
    dropped entirely rather than kept as an empty bucket.

    A due brief with no target repo (`NO_REPO_KEY`) has no evaluator group to be
    spawned against in the first place -- it is pulled out into
    `escalate_without_evaluator` instead of `groups[NO_REPO_KEY]`, for the caller
    to verdict directly via the escalation matrix (`escalate()`) without spending
    an evaluator spawn on a brief that can only ever resolve to `needs-decision`.

    Returns `(groups, skipped, escalate_without_evaluator, inferred, unresolvable)`
    -- the last two passed straight through from `group_queue_by_repo()`'s own
    repo-inference/decision-consumption pre-pass.

    `exclude_repos` names repos the operator has excluded from unattended
    draining (`routing.drain.exclude_repos`); every group whose repo key
    matches one by basename is dropped outright, so the drain's triage pre-pass
    never spawns an evaluator against a repo it must not touch. `NO_REPO_KEY`
    is not a repo and is never matched, and a group left empty is dropped by
    the existing filter below regardless.
    """
    skipped: list[Path] = []
    groups: dict[str, list[Path]] = {}
    escalate_without_evaluator: list[Path] = []
    all_groups, inferred, unresolvable = group_queue_by_repo(repos_root)
    excluded = {str(name) for name in exclude_repos}
    for key, paths in all_groups.items():
        if key != NO_REPO_KEY and excluded and Path(key).name in excluded:
            continue
        kept: list[Path] = []
        for path in paths:
            due = escalation_due(path, None if key == NO_REPO_KEY else key) is not None
            if has_unresolved_decision(path):
                continue
            if is_recently_triaged(path, within_days) and not due:
                skipped.append(path)
            elif key == NO_REPO_KEY and due:
                escalate_without_evaluator.append(path)
            else:
                kept.append(path)
        if kept:
            groups[key] = kept
    return groups, skipped, escalate_without_evaluator, inferred, unresolvable


def _brief_focus(path: Path) -> str:
    """Frontmatter `focus:`, falling back to the first line of a `## Focus` body section.

    Mirrors `work_queue._focus_of()` (not imported directly -- that helper is
    private to `work_queue.py`) so a brief authored before `focus:` frontmatter
    existed still surfaces something for the evaluator prompt.
    """
    fm = read_frontmatter(path)
    if fm.get("focus"):
        return str(fm["focus"])
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = _FOCUS_BODY_RE.search(content)
    return m.group(1).strip() if m else ""


def brief_focus_strict(path: Path) -> str:
    """`_brief_focus()` that raises `EmptyBrief` instead of returning `''` (design D3).

    Raises on an unreadable path (`OSError`) and on a brief with neither a
    `focus:` frontmatter field nor a `## Focus` body section.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EmptyBrief(path.stem, f"unreadable: {exc}") from exc
    fm, _ = split_frontmatter(content)
    if fm.get("focus"):
        return str(fm["focus"])
    m = _FOCUS_BODY_RE.search(content)
    focus = m.group(1).strip() if m else ""
    if not focus:
        raise EmptyBrief(path.stem, "no focus: frontmatter and no ## Focus section")
    return focus


def brief_claim_holder(brief_id: str) -> tuple[Path, str | None, str | None] | None:
    """Resolve `brief_id` and report who holds it, if anyone.

    Returns `None` when the id resolves in neither `queue/` nor `picked/`;
    otherwise `(path, claimed_by, claimed_at)`, where both fields are `None`
    for a `queue/` brief and the frontmatter `claimed-by`/`claimed-at` for a
    `picked/` one. A `status: done` brief still in `picked/` reports as owned
    too -- anything under `picked/` is somebody's, not the caller's.
    """
    path = _resolve_brief_path(brief_id)
    if path is None:
        return None
    if path.parent != picked_dir():
        return path, None, None
    fm = read_frontmatter(path)
    claimed_by = fm.get("claimed-by")
    claimed_at = fm.get("claimed-at")
    # PyYAML parses an unquoted ISO-8601 `claimed-at:` into a `datetime`;
    # `.isoformat()` restores the stamp `claim()` wrote.
    if hasattr(claimed_at, "isoformat"):
        claimed_at = claimed_at.isoformat()
    return (
        path,
        str(claimed_by) if claimed_by is not None else None,
        str(claimed_at) if claimed_at is not None else None,
    )


def _brief_created(path: Path) -> str:
    created = read_frontmatter(path).get("created")
    return str(created) if created else "unknown"


def _write_repo_inference(path: Path, result: InferenceResult) -> None:
    """Stamp `repo:` and append a `verdict: repo-inferred` note for `result`.

    Shared by `group_queue_by_repo()`'s two pre-pass sources (`repo_inference`
    rule-based inference and `consume_repo_decision()`'s decision-answer
    resolution, `result.rule == "decision"`) -- both boil down to "a repo was
    determined for this brief outside evaluation", recorded the same way.
    Shares `_apply_keep()`'s in-place `## Triage <date>` append shape;
    `is_recently_triaged()` already excludes `verdict: repo-inferred` notes
    from its dedup window, per design D2. An existing `repo:` value is
    replaced in place (a re-home), never duplicated.
    """
    _set_fm_fields(path, {"repo": result.repo})
    run_date = datetime.date.today().isoformat()
    content = path.read_text(encoding="utf-8")
    path.write_text(
        content.rstrip("\n")
        + f"\n\n## Triage {run_date}\n\nverdict: repo-inferred\nrule: {result.rule}"
        f"\n\nrepo inferred as {result.repo} via rule {result.rule!r}\n",
        encoding="utf-8",
    )


def consume_repo_decision(
    path: Path, repos_root: str | Path | None = None
) -> dict[str, Any] | None:
    """Consume `path`'s answered repo-assignment decision, if it has one (design D8).

    Returns `None` when `path` carries no `awaiting-decision` link or the
    linked decision is not (yet) answered -- there is nothing for this
    function to do, and the brief falls through to
    `repo_inference.infer_repo()` instead.

    A question other than `REPO_ASSIGNMENT_QUESTION` is consumed only when its
    free-form answer carries a re-home directive (`_REHOME_DIRECTIVE_RE`)
    naming a repo that resolves; no directive, or one that does not resolve,
    returns `None` with brief and decision untouched. A directive that does
    resolve is stamped/noted/archived exactly like the canonical path below,
    overwriting any existing `repo:`.

    For the canonical question, resolves the answer text to an on-disk checkout via
    `dashboard._resolve_repo_dir()`. On success, stamps `repo:` and appends the
    `repo-inferred` note (`_write_repo_inference()`, `rule="decision"`),
    archives the decision record (`decisions.resolve_decision()`), and
    returns `{"resolved": True, "path", "repo", "rule", "decision_id"}`. An
    unresolvable answer leaves both the brief and the decision record
    completely untouched -- returning `{"resolved": False, "path",
    "decision_id", "answer"}` for the caller to report -- since a later
    human correction (a revised answer, or a re-filed decision) must still be
    able to act on it.
    """
    info = _awaiting_decision_info(path)
    decision_id = info["awaiting_decision"]
    if not decision_id or info["decision_status"] != "answered":
        return None
    envelope = decisions.load_decision_envelope(decision_id)
    if envelope is None:
        return None

    answer = (envelope.get("answer") or "").strip()
    canonical = envelope.get("question") == REPO_ASSIGNMENT_QUESTION
    if canonical:
        repo_dir = _resolve_repo_dir(answer, repos_root)
    else:
        m = _REHOME_DIRECTIVE_RE.search(answer)
        repo_dir = _resolve_repo_dir(m.group(1).rstrip("."), repos_root) if m else None
        if repo_dir is None:
            return None
    if repo_dir is None:
        return {
            "resolved": False,
            "path": path,
            "decision_id": decision_id,
            "answer": answer,
        }

    result = InferenceResult(repo=str(repo_dir), rule="decision", candidates=[])
    _write_repo_inference(path, result)
    decisions.resolve_decision(decision_id)
    return {
        "resolved": True,
        "path": path,
        "repo": result.repo,
        "rule": result.rule,
        "decision_id": decision_id,
    }


def consume_answered_guidance(path: Path) -> dict[str, Any] | None:
    """Consume `path`'s answered decision as free-form human guidance.

    The complement of `consume_repo_decision()`: that function owns any answer
    that assigns or re-homes a repo, this one owns everything else -- the
    "keep it here", "proceed as scoped", "yes" answers a `needs-decision`
    verdict's question gets, which change nothing about the brief's repo but
    must still reach the next evaluator run instead of being re-asked.

    Returns `None` when `path` has no `awaiting-decision` link, the link is
    not `answered`, the envelope does not load, the question is
    `REPO_ASSIGNMENT_QUESTION` (its unresolvable answer stays reported by
    `consume_repo_decision()`, never consumed here), or the answer carries a
    re-home directive (`_REHOME_DIRECTIVE_RE` -- an unknown-repo directive
    stays untouched for a later human correction). Otherwise appends a
    `## Triage <date>` note (`verdict: decision-answered`, `decision: <id>`,
    `question: <q>`, `answer: <whitespace-collapsed answer>`), archives the
    decision via `decisions.resolve_decision()` (which also clears the
    brief's link), and returns `{"answered": True, "path", "decision_id",
    "question", "answer"}`. `_answered_guidance()` reads the note back for
    `evaluate_group()`'s prompt.
    """
    info = _awaiting_decision_info(path)
    decision_id = info["awaiting_decision"]
    if not decision_id or info["decision_status"] != "answered":
        return None
    envelope = decisions.load_decision_envelope(decision_id)
    if envelope is None:
        return None
    question = " ".join((envelope.get("question") or "").split())
    if question == REPO_ASSIGNMENT_QUESTION:
        return None
    answer = " ".join((envelope.get("answer") or "").split())
    if _REHOME_DIRECTIVE_RE.search(answer):
        return None

    run_date = datetime.date.today().isoformat()
    content = path.read_text(encoding="utf-8")
    path.write_text(
        content.rstrip("\n") + f"\n\n## Triage {run_date}\n\nverdict: decision-answered"
        f"\ndecision: {decision_id}\nquestion: {question}\nanswer: {answer}\n",
        encoding="utf-8",
    )
    decisions.resolve_decision(decision_id)
    return {
        "answered": True,
        "path": path,
        "decision_id": decision_id,
        "question": question,
        "answer": answer,
    }


_GUIDANCE_QUESTION_LINE_RE = re.compile(r"^question:\s*(.*?)\s*$")
_GUIDANCE_ANSWER_LINE_RE = re.compile(r"^answer:\s*(.*?)\s*$")


def _answered_guidance(path: Path) -> tuple[str, str] | None:
    """`(question, answer)` from `path`'s most recent `decision-answered` note, or `None`.

    Reads back what `consume_answered_guidance()` wrote so `evaluate_group()`
    can hand the settled human decision to the evaluator. Lenient like
    `triage_history()`: an unreadable file, no such note, or a note missing
    either line all return `None`.
    """
    try:
        content = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    _, body = split_frontmatter(content)
    headings = list(_TRIAGE_HEADING_RE.finditer(body))
    for i in range(len(headings) - 1, -1, -1):
        start = headings[i].end()
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        lines = [ln.strip() for ln in body[start:end].splitlines() if ln.strip()]
        if not lines:
            continue
        vm = _TRIAGE_VERDICT_LINE_RE.match(lines[0])
        if not vm or vm.group(1) != "decision-answered":
            continue
        question = answer = None
        for line in lines[1:]:
            qm = _GUIDANCE_QUESTION_LINE_RE.match(line)
            am = _GUIDANCE_ANSWER_LINE_RE.match(line)
            if qm and question is None:
                question = qm.group(1)
            elif am and answer is None:
                answer = am.group(1)
        if question is not None and answer is not None:
            return question, answer
    return None


_MIN_CANDIDATE_SCORE = 0.45
"""Focus-overlap floor a change must clear to be offered as a fold candidate.

Below it the "candidate" is noise the evaluator still has to read past -- and a
presented candidate is what a `fold-into-change` verdict is allowed to name, so
an unrelated change in the list is a fold target waiting to be picked.
"""


def _non_goal_tokens(change_dir: Path) -> set[str]:
    """Extract Non-Goals/Out-of-scope tokens from a change's proposal.md and design.md.

    Reads change_dir/proposal.md and (when present) change_dir/design.md,
    extracts every Non-Goals / Out-of-scope section via _NON_GOALS_MARKER_RE
    (capturing text from each marker to the next markdown heading or EOF),
    and tokenizes the combined matched text with _tokenize().

    Returns an empty set if files are missing or no marker found.
    """
    combined_text = ""

    for filename in ("proposal.md", "design.md"):
        filepath = change_dir / filename
        if not filepath.is_file():
            continue

        try:
            content = filepath.read_text(encoding="utf-8")
        except OSError:
            continue

        for match in _NON_GOALS_MARKER_RE.finditer(content):
            combined_text += match.group(0)

    if not combined_text:
        return set()

    return _tokenize(combined_text)


def rank_change_candidates(
    brief: Path, repo: str | None, top_k: int = 5
) -> list[dict[str, Any]]:
    """Rank `repo`'s active OpenSpec changes as fold/dedup targets for `brief`.

    Enumerates `repo`'s active changes via `overlap_check.scan()` (filtered to
    `stage == "active"`, i.e. `changes/*/proposal.md` entries -- `scan()` also
    returns completed `specs/*/spec.md` entries, which are not fold targets)
    and scores each against `brief`'s focus tokens using the
    `duplicate-brief-detection` spec's focus-overlap coefficient
    (`score_candidates._overlap_coefficient`, `|A ∩ B| / min(|A|, |B|)`), over
    the union of the change's `proposal.md` feature-summary tokens and its
    `tasks.md` task-line tokens (both checked and unchecked, via
    `overlap_check._parse_openspec_tasks()`) -- so a change whose remaining
    work matches the brief ranks even when its proposal summary is sparse.

    Only changes scoring at least `_MIN_CANDIDATE_SCORE` are eligible;
    returns the top `top_k` of those by score descending (ties keep `scan()`'s
    alphabetical order), each as `{"id", "feature_summary",
    "open_task_count", "score"}`. `repo` falsy (`repo: null`), a repo with
    no active changes, and a repo whose every active change scores below the
    floor all return `[]` -- there is nothing worth ranking against.

    A change that clears the focus-overlap floor but whose Non-Goals section
    overlaps the brief's focus is excluded: if the change has a Non-Goals
    section and `_overlap_coefficient(brief_tokens, non_goal_tokens) >=
    _MIN_CANDIDATE_SCORE`, the change is skipped and not returned.
    """
    if not repo:
        return []

    specs_root = Path(repo) / "openspec"
    changes = [c for c in overlap_check.scan(specs_root) if c.get("stage") == "active"]
    if not changes:
        return []

    brief_tokens = _tokenize(_brief_focus(Path(brief)))

    scored: list[tuple[float, dict[str, Any]]] = []
    for change in changes:
        summary = change.get("feature_summary") or ""
        tasks_file = specs_root / "changes" / change["spec_id"] / "tasks.md"
        open_task_count = 0
        task_tokens: set[str] = set()
        if tasks_file.is_file():
            try:
                tasks_text = tasks_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                tasks_text = ""
            for entry in overlap_check._parse_openspec_tasks(tasks_text):
                task_tokens |= _tokenize(entry["task_text"])
                if not entry["checked"]:
                    open_task_count += 1

        score = _overlap_coefficient(brief_tokens, _tokenize(summary) | task_tokens)
        if score < _MIN_CANDIDATE_SCORE:
            continue

        change_dir = specs_root / "changes" / change["spec_id"]
        non_goal_tokens = _non_goal_tokens(change_dir)
        if (
            non_goal_tokens
            and _overlap_coefficient(brief_tokens, non_goal_tokens)
            >= _MIN_CANDIDATE_SCORE
        ):
            continue

        scored.append(
            (
                score,
                {
                    "id": change["spec_id"],
                    "feature_summary": summary,
                    "open_task_count": open_task_count,
                    "score": score,
                },
            )
        )

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in scored[:top_k]]


def _count_active_changes(repo: str) -> int:
    """Count of `repo`'s active OpenSpec changes, per `overlap_check.scan()`.

    Shares `rank_change_candidates()`'s active-change filter (`stage ==
    "active"`) -- a nonexistent `openspec/` dir (e.g. a repo path that isn't
    checked out locally, or a test fixture) scans to `[]`, i.e. 0, rather than
    raising.
    """
    specs_root = Path(repo) / "openspec"
    return sum(1 for c in overlap_check.scan(specs_root) if c.get("stage") == "active")


def _repo_wip_cap(repo: str) -> int:
    """`repo`'s `max_active_changes` policy value, 0 (disabled) if unset or non-int.

    Reads via `router.policy.load_policy()` directly rather than requiring 3.6's
    formal `max_active_changes` key/validation to have landed first: an
    undeclared key in a repo's `.worktrail/policy.yaml` still round-trips onto
    `load_policy()`'s returned dict (as an "unknown key", per its own
    docstring), so a plain `.get(..., 0)` here works whether or not 3.6 has
    shipped yet. Per design D7, 0 means the cap is off -- no repo is ever held.
    """
    from ..router import policy as policy_mod

    value = policy_mod.load_policy(Path(repo)).get("max_active_changes", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def apply_wip_cap_preview(repo: str, verdicts: list[Verdict]) -> list[Verdict]:
    """Stamp `repo`/`held_by_wip_cap` onto `verdicts`, a report-time preview of 3.6's cap.

    Per design D7 ("WIP cap ... only throttles `propose-change`"): every verdict
    gets `repo` set for reporting; a `propose-change` verdict additionally gets
    `held_by_wip_cap=True` when `repo`'s active-change count is at or over its
    (non-zero) `max_active_changes` cap. This is visibility only -- unlike 3.6's
    actual apply-time enforcement, it never mutates `verdict` itself, so `apply`
    run against this run's verdict file is unaffected until 3.6 lands.
    `NO_REPO_KEY`/falsy `repo` is never held: `propose-change` is never a valid
    verdict for a repo-less brief in the first place (per the evaluator prompt).
    """
    if not repo or repo == NO_REPO_KEY:
        return [
            Verdict(**{**asdict(v), "repo": repo, "held_by_wip_cap": False})
            for v in verdicts
        ]

    cap = _repo_wip_cap(repo)
    over_cap = cap > 0 and _count_active_changes(repo) >= cap
    return [
        Verdict(
            **{
                **asdict(v),
                "repo": repo,
                "held_by_wip_cap": over_cap and v.verdict == "propose-change",
            }
        )
        for v in verdicts
    ]


def _effective_repo(v: Verdict) -> str | None:
    """The repo `v` actually targets: the group's own `repo` when it is not
    `NO_REPO_KEY`, else `v.target_repo` -- 2.5's rule letting a repo-less
    (`NO_REPO_KEY`) group's `propose-change` verdict name its own target repo,
    since its group has none. `None` when neither is set.
    """
    if v.repo and v.repo != NO_REPO_KEY:
        return v.repo
    return v.target_repo or None


def _propose_change_wip_cap_status(
    v: Verdict, repos_root: str | Path | None = None
) -> tuple[str | None, int, int]:
    """`(repo, cap, count)` for `v`, a fresh apply-time re-check of the WIP cap.

    Recomputed here rather than trusting `v.held_by_wip_cap` (2.4's evaluate-time
    preview): `evaluate` and `apply` can run far enough apart that the repo's
    active-change count or its `max_active_changes` policy value has since
    changed, and 3.6's enforcement point is apply time, not evaluate time.
    `repo` (`_effective_repo(v)`) is `None` for a verdict with neither a group
    repo nor a `target_repo`, in which case `cap`/`count` are both `0` and the
    caller never treats it as over cap. `_effective_repo(v)` can be a bare
    directory basename (2.5's `NO_REPO_KEY` propose-change flow shows the
    evaluator only basenames) -- resolve it against `repos_root` via
    `_resolve_repo_dir()` before reading its cap/count, falling back to the
    raw value only when it doesn't resolve, so the reported `repo` still
    reflects what was checked.
    """
    repo = _effective_repo(v)
    if not repo:
        return None, 0, 0
    repo_path = _resolve_repo_dir(repo, repos_root)
    checked = str(repo_path) if repo_path is not None else repo
    return repo, _repo_wip_cap(checked), _count_active_changes(checked)


def _propose_change_over_cap(v: Verdict, repos_root: str | Path | None = None) -> bool:
    """True if `v` is a `propose-change` verdict whose repo is at or over a
    non-zero `max_active_changes` cap, re-checked fresh (see
    `_propose_change_wip_cap_status()`). A cap of `0` (unset/disabled) never
    holds anything."""
    if v.verdict != "propose-change":
        return False
    _repo, cap, count = _propose_change_wip_cap_status(v, repos_root)
    return cap > 0 and count >= cap


def _propose_change_wip_cap_note(
    v: Verdict, repos_root: str | Path | None = None
) -> str:
    """The `## Triage <date>` note body for a `propose-change` downgraded by
    the WIP cap: names the cap, the current active-change count, and the
    repo's top fold candidates (2.1's `rank_change_candidates()`, re-ranked
    against this brief) as an alternative for the operator to consider instead
    of a new change."""
    repo, cap, count = _propose_change_wip_cap_status(v, repos_root)
    path = _resolve_brief_path(v.brief_id)
    candidates = rank_change_candidates(path, repo) if path and repo else []
    return (
        f"propose-change held by the WIP cap: repo '{repo}' has {count} active "
        f"change(s), at or over its max_active_changes cap of {cap}. Consider "
        f"folding into one of the repo's active changes instead: "
        f"{_format_candidates(candidates)}"
    )


def _apply_propose_change_wip_cap_downgrade(
    v: Verdict, run_date: str, repos_root: str | Path | None = None
) -> dict:
    """Downgrade an over-cap `propose-change` verdict to a no-op `keep`.

    Mirrors `_apply_needs_update()`'s in-place `## Triage <run_date>` note
    append -- the brief is left exactly where it already sits (`queue/` or
    `picked/`), never claimed or closed, so a held `propose-change` behaves
    like any other `keep`: it simply remains available for a later triage run
    once the repo's active-change count drops back under the cap.
    """
    note = _propose_change_wip_cap_note(v, repos_root)
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "append-triage-note",
        "confirm": True,
        "note": note,
    }
    path = _resolve_brief_path(v.brief_id)
    if path is None:
        return {
            **base,
            "status": "error",
            "path": None,
            "error": "brief not found in queue/ or picked/",
        }
    try:
        content = path.read_text(encoding="utf-8")
        path.write_text(
            content.rstrip("\n") + f"\n\n## Triage {run_date}\n\n{note}\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return {**base, "status": "error", "path": str(path), "error": str(exc)}
    return {
        **base,
        "status": "downgraded-to-keep",
        "path": str(path),
        "error": None,
    }


def _format_candidates(candidates: list[dict[str, Any]]) -> str:
    """Render `rank_change_candidates()`'s output for one brief's prompt line.

    `(none)` when the repo has no active changes, is `null`, or is the
    `{no_repo_key}` group -- so the evaluator prompt makes the absence of a
    fold target explicit rather than silently omitting the line.
    """
    if not candidates:
        return "(none)"
    return "; ".join(
        f"{c['id']} (score {c['score']:.2f}, {c['open_task_count']} open tasks): "
        f"{c['feature_summary']}"
        for c in candidates
    )


def _memory_index_path(cwd: str | Path) -> Path:
    """Path to Claude Code's per-project memory index for `cwd`.

    Matches the on-disk `~/.claude/projects/<slug>/memory/MEMORY.md` convention,
    where `<slug>` is `cwd` with every `/` replaced by `-`. The evaluator prompt
    (see `EVALUATOR_PROMPT_TEMPLATE`'s memory-check step) greps this path before
    raising anything as a live concern, so the operator's already-known state
    isn't re-reported as new evidence of staleness.
    """
    slug = str(cwd).replace("/", "-")
    return Path.home() / ".claude" / "projects" / slug / "memory" / "MEMORY.md"


def _check_repo_archived(repo: str, cwd: str | Path) -> bool | None:
    """Run `gh repo view --json isArchived,name -- <repo>`, confirming archival status.

    Returns `True` only on a clean, well-formed confirmation that the repo is
    archived; `False` on a clean confirmation that it is not; `None` on any check
    failure (missing `gh`, non-zero exit, timeout, unparsable JSON) -- the spec's
    "on any check failure, proceed to 2.2 unchanged" rule treats `None` the same
    as "not archived", it just can't be trusted as a `stale-close` reason on its own.
    """
    try:
        result = subprocess.run(
            ["gh", "repo", "view", "--json", "isArchived,name", "--", repo],
            check=False,
            capture_output=True,
            text=True,
            cwd=str(cwd),
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("isArchived") is True


def _known_repos(repos_root: str | Path | None) -> list[str]:
    """Sorted basenames of every directory under `repos_root`.

    The set of repos a repo-less (`{no_repo_key}`) group's `propose-change` \
    verdict may name as `target_repo` -- mirrors `_resolve_repo_dir()`'s own \
    basename-under-`repos_root` resolution, so a name the evaluator is offered \
    here is guaranteed to resolve later at apply time. `repos_root` falsy or \
    not a directory returns `[]` -- there is nothing to offer.
    """
    if not repos_root:
        return []
    root = Path(repos_root)
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


class EvaluatorUnavailable(Exception):
    """No model evaluated a group -- the evaluator spawn gave up without output.

    Raised by `evaluate_briefs()` when `evaluate_group()` reports an exhausted
    spawn (design D2/D3). The distinction matters: an exhausted spawn returns
    the provider's capacity/error stream, not evaluator output, so parsing it
    would manufacture verdicts out of an error message. Callers must fail
    closed -- leave the group's briefs untouched and surface the block.
    """

    def __init__(self, repo: str, brief_ids: list[str], failure_class: str):
        self.repo = repo
        self.brief_ids = list(brief_ids)
        self.failure_class = failure_class
        super().__init__(
            f"evaluator unavailable for '{repo}' "
            f"({failure_class or 'unknown'}): no verdict for "
            f"{', '.join(self.brief_ids) or '(no briefs)'}"
        )


class PendingDecision(Exception):
    """A brief still carries an unresolved `awaiting-decision` link.

    Raised by the single-brief pickup gate (`skill_dispatch.evaluate_single_brief()`)
    after `consume_repo_decision()` and `consume_answered_guidance()` both declined
    and `has_unresolved_decision()` is still true: the brief must not be evaluated
    until a human answers. Carries `decision_id` and the record's `status`
    (`open`, or `answered` but unconsumable) for the caller to report.
    """

    def __init__(self, decision_id: str, status: str | None):
        self.decision_id = decision_id
        self.status = status
        super().__init__(
            f"brief blocked on pending decision {decision_id} ({status or 'unknown'})"
        )


def evaluate_group(
    repo: str,
    briefs: list[Path],
    *,
    agent: str = "claude",
    cwd: str | Path,
    repos_root: str | Path | None = None,
) -> list[dict]:
    """Spawn one evaluator agent over `repo`'s brief group, per the pilot's grouping.

    Builds `EVALUATOR_PROMPT_TEMPLATE` for this group (one `{id, focus, created}`
    line per brief, `path.stem` as `id` -- matching `work_queue.resolve()`'s
    primary identifier) and spawns one cold headless worker via
    `spawnlib.spawn_agent()` in an isolated linked worktree when `cwd` is a
    canonical checkout (an existing linked worktree is reused), under
    `DEFAULT_TIER` with `agent` passed
    through as a soft `prefer` hint (design D3: routing, not this caller, owns
    the tier's harness/model choice). `cwd` is the group's target repo checkout
    when `repo` is not `NO_REPO_KEY` (so the evaluator's `git`/`gh` calls run
    against real repo state), else the worktrail repo itself. A brief with a
    `decision-answered` note anywhere in its history gets a `Human decision:
    Q: <q> A: <a>` line from its most recent such note (`_answered_guidance()`),
    on every later evaluation too, so the evaluator treats that question as
    settled rather than re-asking it via `needs-decision`.

    Before spawning, and only when `repo` is not `NO_REPO_KEY`, runs
    `_check_repo_archived()`. A confirmed `True` short-circuits: every brief in
    the group is synthesized as `stale-close` (as evaluator-shaped JSON text, so
    `parse_verdicts()` consumes it identically to real agent output) without
    spawning an evaluator at all. A `False` or `None` (check failure or
    inconclusive) falls through to the normal spawn unchanged.

    Returns a single-element list -- `[{"repo", "brief_ids", "raw_text",
    "candidates_by_brief", "premise_by_brief", "known_repos_by_brief",
    "dependency_freshness"}]`, plus
    `"exhausted": True` and `"failure_class"` when the spawn gave up without
    ever producing a verdict (`raw_text` is `""` in that case) --
    rather than the raw string directly, so a caller fanning out across
    multiple groups can `.extend()` every call's result into one flat list,
    without a shape special-case for the archived short-circuit. `raw_text`
    is untouched worker output (or, in the archived case, the synthesized
    equivalent); parsing/validation is `parse_verdicts`'s job, not this
    function's. `candidates_by_brief` maps each brief id to the list of
    candidate change ids 2.1's `rank_change_candidates()` presented to the
    evaluator for it (`[]` for the archived short-circuit and for
    `{no_repo_key}` groups, which have no target repo to rank against) -- a
    caller passes this straight through to `parse_verdicts()` so a
    `fold-into-change` naming anything else is rejected. `premise_by_brief`
    (4.1(d)) maps each brief id to its mechanical premise-check results
    (`premise_check.run_premise_check()`, run against `cwd` only when `repo`
    is not `{no_repo_key}` -- a repo-less group has no checkout to check
    claims against), embedded in the prompt text under each brief's own line
    (`format_premise_block()`) and passed through unmodified for
    `parse_verdicts()` to copy onto each `Verdict`. `known_repos_by_brief`
    maps each brief id to `_known_repos(repos_root)` -- the repos a
    `{no_repo_key}` group's `propose-change` may legally target -- when
    `repo` is `{no_repo_key}`, else `{}` (a repo-bearing group's briefs carry
    no such restriction). `dependency_freshness` is
    `dependency_freshness.check_dependency_freshness(cwd)` -- run once per
    repo-bearing group, fed into every `run_premise_check()` call (so a stale
    root's `npm test` is skipped) and rendered into the prompt's
    "Dependency freshness" block -- and `[]` for the `{no_repo_key}` group and
    the archived short-circuit.
    """
    brief_ids = [path.stem for path in briefs]

    if repo != NO_REPO_KEY and _check_repo_archived(repo, cwd) is True:
        raw_text = "\n".join(
            json.dumps(
                {
                    "brief_id": bid,
                    "verdict": "stale-close",
                    "duplicate_of": None,
                    "evidence": f"gh repo view confirmed repo '{repo}' is archived",
                    "failure_coverage": [
                        {"failure": item, "evidence": f"repo '{repo}' is archived"}
                        for item in premise_check.reported_failure_items(
                            _brief_focus(
                                next(path for path in briefs if path.stem == bid)
                            )
                        )
                    ],
                    "confidence": "high",
                }
            )
            for bid in brief_ids
        )
        return [
            {
                "repo": repo,
                "brief_ids": brief_ids,
                "raw_text": raw_text,
                "candidates_by_brief": {bid: [] for bid in brief_ids},
                "premise_by_brief": {bid: [] for bid in brief_ids},
                "known_repos_by_brief": {},
                "dependency_freshness": [],
            }
        ]

    from ..orchestrator import spawnlib

    freshness = (
        dependency_freshness.check_dependency_freshness(cwd)
        if repo != NO_REPO_KEY
        else []
    )

    rank_repo = repo if repo != NO_REPO_KEY else None
    candidates_by_path = {
        path: rank_change_candidates(path, rank_repo) for path in briefs
    }
    premise_by_path: dict[Path, list[dict[str, Any]]] = {
        path: (
            premise_check.run_premise_check(
                _brief_focus(path), cwd, dependency_freshness=freshness
            )
            if repo != NO_REPO_KEY
            else []
        )
        for path in briefs
    }

    brief_lines = "\n".join(
        f"- {path.stem}: {_brief_focus(path) or '(no focus recorded)'} "
        f"(created {_brief_created(path)})\n"
        f"  Candidate targets: {_format_candidates(candidates_by_path[path])}\n"
        f"  Current blocked-on: {read_frontmatter(path).get('blocked-on')!r}\n"
        f"  Premise check: "
        f"{premise_check.format_premise_block(premise_by_path[path])}"
        + (
            f"\n  Human decision: Q: {guidance[0]} A: {guidance[1]}"
            if (guidance := _answered_guidance(path)) is not None
            else ""
        )
        for path in briefs
    )
    known_repos = _known_repos(repos_root) if repo == NO_REPO_KEY else []
    known_repos_str = ", ".join(known_repos) if known_repos else "(none found)"
    propose_target_rule = (
        "`propose-change` is valid only when your evidence names one of "
        f"these known repos as the `target_repo`: {known_repos_str}."
        if repo == NO_REPO_KEY
        else (
            "`propose-change`'s `target_repo` for this group is simply "
            f"`{repo}` (this group's own repo) — there is no known-repos "
            "allowlist to satisfy here."
        )
    )
    prompt = EVALUATOR_PROMPT_TEMPLATE.format(
        repo=repo,
        briefs=brief_lines,
        no_repo_key=NO_REPO_KEY,
        memory_index=_memory_index_path(cwd),
        propose_target_rule=propose_target_rule,
        dependency_freshness=dependency_freshness.format_freshness_block(freshness),
    )
    with _evaluator_worktree(cwd) as evaluator_cwd:
        result = spawnlib.spawn_agent(
            prompt, evaluator_cwd, tier=DEFAULT_TIER, prefer=agent
        )
    candidates_by_brief = {
        path.stem: [c["id"] for c in candidates_by_path[path]] for path in briefs
    }
    premise_by_brief = {path.stem: premise_by_path[path] for path in briefs}
    known_repos_by_brief = (
        {bid: known_repos for bid in brief_ids} if repo == NO_REPO_KEY else {}
    )
    if result.exhausted:
        # The spawn gave up (design D2): `result.text` is the provider's
        # capacity/error stream, never evaluator output. Hand back an empty
        # `raw_text` so no consumer can parse an error message into verdicts.
        return [
            {
                "repo": repo,
                "brief_ids": brief_ids,
                "raw_text": "",
                "exhausted": True,
                "failure_class": result.failure_class,
                "candidates_by_brief": candidates_by_brief,
                "premise_by_brief": premise_by_brief,
                "known_repos_by_brief": known_repos_by_brief,
                "dependency_freshness": freshness,
            }
        ]
    return [
        {
            "repo": repo,
            "brief_ids": brief_ids,
            "raw_text": result.text,
            "candidates_by_brief": candidates_by_brief,
            "premise_by_brief": premise_by_brief,
            "known_repos_by_brief": known_repos_by_brief,
            "dependency_freshness": freshness,
        }
    ]


@dataclass
class Verdict:
    """One brief's triage outcome, per spec's "Evidence-required verdict per brief".

    `duplicate_of`, `target_change`, `target_repo`, `proposed_change_name`, and
    `question` are the target fields for the verdict types that need one
    (`duplicate-of`, `fold-into-change`, `propose-change`, `needs-decision`
    respectively) -- each stays `None` for every other verdict type.

    `repo` is the group's `repo:` value this verdict was evaluated under (set by
    `cmd_evaluate()` when accumulating `parse_verdicts()`'s output across groups;
    `None` for verdicts built directly, e.g. in tests). `held_by_wip_cap` is a
    report-time-only preview (2.4; the real downgrade-to-`keep` enforcement is
    3.6's job at apply time): true when this is a `propose-change` verdict whose
    `repo` is at or over its `max_active_changes` policy cap (see
    `apply_wip_cap_preview()`), so `write_report()` can surface "held by cap"
    counts ahead of 3.6 landing.

    `premise_check` (4.1(d)) is the mechanical premise-check results
    (`premise_check.run_premise_check()`) for this verdict's brief, copied on
    by `parse_verdicts()`; `[]` for a `NO_REPO_KEY` group (there is no repo
    checkout to check against) or a verdict built directly. `escalation`
    (4.1(b)) is the reason (`"keep-limit"`/`"queue-age"`) `escalate()` rewrote
    this verdict from a stalled `keep`, or `None` for every verdict escalation
    never touched.

    `target_quote` is `fold-into-change`'s grounding evidence, mirroring
    `refuted_span`: a span copied verbatim from the target change's own
    `proposal.md`/`tasks.md`, which `_has_valid_target()` length-checks at
    parse time and `_apply_fold_into_change()` re-checks against the live
    files before writing any fold edit. `None` for every other verdict type.

    `refuted_span`/`corrected_span`/`judgment_reason` carry the evaluator's
    corrections. `refuted_span` is the span of the brief's own focus text the
    evaluator refuted (quoted verbatim), optionally with the `corrected_span`
    that should replace it; both are set by a mechanical `needs-update` and by
    a `work-directly` verdict correcting one claim while still seeding the
    brief. `judgment_reason` is `needs-update`-only -- it is the other half of
    that verdict's mechanical-vs-judgment split, set instead of `refuted_span`
    when resolving the brief needs a genuine human call. All three stay `None`
    for every other verdict type, and for a verdict the evaluator left
    evidence-only -- validity still requires only non-empty `evidence`,
    unaffected by these fields.

    `blocked_on` is a `keep` verdict's optional single-line external blocker.
    An empty string means the blocker was cleared; `None` means it was not
    judged. It is retained on every parsed verdict so downstream application
    can ignore it outside `keep` without rejecting evaluator output.
    """

    brief_id: str
    verdict: str
    duplicate_of: str | None
    evidence: str
    confidence: str | None = None
    target_change: str | None = None
    target_quote: str | None = None
    target_repo: str | None = None
    proposed_change_name: str | None = None
    question: str | None = None
    repo: str | None = None
    held_by_wip_cap: bool = False
    premise_check: list[dict[str, Any]] = field(default_factory=list)
    dependency_freshness: list[dict[str, Any]] = field(default_factory=list)
    escalation: str | None = None
    refuted_span: str | None = None
    corrected_span: str | None = None
    judgment_reason: str | None = None
    blocked_on: str | None = None
    failure_coverage: list[dict[str, str]] = field(default_factory=list)


# Shortest `refuted_span` a mechanical rewrite will act on. Mirrors
# `premise_check.py`'s own `_MIN_QUOTED_LEN` floor -- an independent literal
# rather than a cross-module import, matching how this file already keeps its
# own constants (`_MIN_CANDIDATE_SCORE`, ...) beside the code that uses them.
# A span this short is too generic to locate unambiguously in a brief's focus
# text, so it is routed to a human decision instead of rewritten blind.
_MIN_REFUTED_SPAN_LEN = 12


# Shortest `target_quote` a `fold-into-change` verdict may carry. Mirrors
# `_MIN_REFUTED_SPAN_LEN`'s floor for the same reason: a quote this short is
# too generic to prove the evaluator actually opened the target change's
# `proposal.md`/`tasks.md`, and too generic to re-locate unambiguously in them
# at apply time.
_MIN_TARGET_QUOTE_LEN = 12


def _extract_json_objects(text: str) -> list[str]:
    """Return every balanced `{...}` substring of `text`, in order of appearance.

    Evaluator output is free-form text (reasoning, markdown fences, etc.) with one
    JSON object embedded per brief, per `EVALUATOR_PROMPT_TEMPLATE`'s instructed
    output shape -- not a single top-level JSON document. A brace-depth scan (with
    quote-awareness so a literal `{`/`}` inside a string doesn't unbalance the
    count) finds each candidate without assuming anything about what surrounds it.
    """
    objects: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        start = i
        depth = 0
        in_string = False
        escape = False
        j = i
        while j < n:
            c = text[j]
            if in_string:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_string = False
            elif c == '"':
                in_string = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        if depth == 0:
            objects.append(text[start:j])
            i = j
        else:
            i += 1
    return objects


def _has_valid_target(
    verdict_type: str,
    obj: dict,
    duplicate_of: str | None,
    presented_candidates: list[str],
    known_repos: list[str] | None = None,
) -> bool:
    """True if `verdict_type`'s required target field(s) are present and valid in `obj`.

    Each verdict type that names a target validates that target here; every other
    verdict type (`keep`, `stale-close`, `needs-update`, `work-directly`) has no
    target field to check and is always valid. `presented_candidates` is the set of
    change ids actually offered to the evaluator for this brief (per 2.1's
    `rank_change_candidates()`) -- a `fold-into-change` naming anything else,
    including a plausible-looking id, is invalid, since accepting it would let the
    evaluator fold into a change it was never shown. A `fold-into-change` must
    also carry a `target_quote` of at least `_MIN_TARGET_QUOTE_LEN` characters --
    evidence the evaluator opened the target's own `proposal.md`/`tasks.md`,
    re-checked verbatim against those files at apply time. `known_repos`, when not
    `None`, is the set of repos offered to a `{no_repo_key}` group's brief (per
    `evaluate_group()`'s `known_repos_by_brief`) -- a `propose-change` for such a
    brief is only valid when its `target_repo` is one of those; `None` (a
    repo-bearing brief, which carries no such restriction) leaves the existing
    well-formedness check as the sole gate.
    """
    if verdict_type == "duplicate-of":
        return duplicate_of is not None
    if verdict_type == "fold-into-change":
        target_change = obj.get("target_change")
        target_quote = obj.get("target_quote")
        return (
            isinstance(target_change, str)
            and target_change in presented_candidates
            and isinstance(target_quote, str)
            and len(target_quote) >= _MIN_TARGET_QUOTE_LEN
        )
    if verdict_type == "propose-change":
        target_repo = obj.get("target_repo")
        proposed_change_name = obj.get("proposed_change_name")
        well_formed = (
            isinstance(target_repo, str)
            and target_repo.strip() != ""
            and isinstance(proposed_change_name, str)
            and bool(_KEBAB_CASE_RE.fullmatch(proposed_change_name))
        )
        if not well_formed:
            return False
        if known_repos is not None:
            return target_repo.strip() in known_repos
        return True
    if verdict_type == "needs-decision":
        question = obj.get("question")
        return isinstance(question, str) and question.strip() != ""
    return True


def parse_verdicts(
    raw_text: str,
    expected_brief_ids: list[str],
    candidates_by_brief: dict[str, list[str]] | None = None,
    premise_by_brief: dict[str, list[dict[str, Any]]] | None = None,
    no_repo: bool = False,
    known_repos_by_brief: dict[str, list[str]] | None = None,
    dependency_freshness: list[dict[str, Any]] | None = None,
) -> list[Verdict]:
    """Parse `evaluate_group()`'s raw evaluator text into one `Verdict` per expected brief.

    Implements the spec's "Evidence-required verdict per brief" requirement: a verdict
    must have `verdict` in `VALID_VERDICT_TYPES`, non-empty `evidence`, and (per
    `_has_valid_target()`) a well-formed target for verdict types that require one --
    `duplicate-of` needs `duplicate_of`, `fold-into-change` needs `target_change`
    naming one of `candidates_by_brief[brief_id]`'s presented candidates,
    `propose-change` needs `target_repo` and a kebab-case `proposed_change_name`
    (and, for a brief in `known_repos_by_brief`, a `target_repo` in that brief's
    list -- 2.5's rule letting a repo-less group's `propose-change` name a known
    repo), and `needs-decision` needs `question` -- to be accepted as-is.
    `work-directly` and `keep` have no target field. Anything missing, unparsable,
    or failing that check falls back to `keep` with the first JSON snippet the
    evaluator emitted under this brief_id retained as evidence -- `raw_text`
    itself is never used here when a group call batches multiple briefs, since it
    would otherwise bleed every other brief's own verdict/evidence into this
    one's fallback. Only when the evaluator emitted nothing identifiable for this
    brief_id at all does `raw_text` remain the fallback, since there is no
    narrower snippet to prefer -- every id in `expected_brief_ids` always appears
    exactly once in the result, in that order, never silently dropped.

    `candidates_by_brief` defaults to no candidates presented for any brief, so a
    caller that hasn't wired 2.1's ranking through yet still gets a safe,
    always-downgraded `fold-into-change` rather than an unchecked target.
    `known_repos_by_brief` defaults to no restriction for any brief (a
    repo-bearing brief is never in this map to begin with, per
    `evaluate_group()`), so a caller that hasn't wired this through yet gets the
    prior, unrestricted `propose-change` well-formedness check unchanged.

    `dependency_freshness` (the group's `check_dependency_freshness()` result,
    from `evaluate_group()`) is copied onto every parsed `Verdict`; it defaults
    to `[]` when not supplied.

    `repo`/`held_by_wip_cap` (2.4's per-repo reporting fields) are left at their
    defaults here -- `apply_wip_cap_preview()` stamps them afterward, once per
    group, rather than this per-brief parser threading `repo` through itself.

    `premise_by_brief` (4.1(d)) copies each brief's mechanical premise-check
    results onto its `Verdict.premise_check`, defaulting to `[]` per brief
    when not supplied. `no_repo` (4.1(d)) converts a would-be `keep` --
    whether cleanly parsed or a fallback -- into `needs-decision` with
    `REPO_ASSIGNMENT_QUESTION`, since a repo-less group's briefs must never be
    left as a plain `keep`: `evaluate_group()`'s own prompt already forbids
    `fold-into-change`/`propose-change` for these groups, so `keep` is the
    only outcome this needs to intercept.

    `needs-update`'s `refuted_span`/`corrected_span`/`judgment_reason` are
    copied straight through the same way `target_change`/`target_repo`/
    `question` are (string-typed or `None`), with no validation here: a
    `needs-update` verdict is still valid on non-empty `evidence` alone, and
    the precedence between a refuted span and a judgment reason is apply's
    concern, not parsing's.
    """
    candidates_by_brief = candidates_by_brief or {}
    premise_by_brief = premise_by_brief or {}
    known_repos_by_brief = known_repos_by_brief or {}
    candidates_by_id: dict[str, list[tuple[str, dict]]] = {
        bid: [] for bid in expected_brief_ids
    }
    for snippet in _extract_json_objects(raw_text):
        try:
            obj = json.loads(snippet)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        bid = obj.get("brief_id")
        if isinstance(bid, str) and bid in candidates_by_id:
            candidates_by_id[bid].append((snippet, obj))

    verdicts: list[Verdict] = []
    for bid in expected_brief_ids:
        chosen: Verdict | None = None
        presented_candidates = candidates_by_brief.get(bid, [])
        known_repos = known_repos_by_brief.get(bid)
        # This brief's own best-effort evidence when nothing valid is found: the
        # first JSON snippet the evaluator emitted under this brief_id, so a
        # downgrade never falls back past it to `raw_text` -- in a multi-brief
        # batch call, `raw_text` covers every brief's own verdict/evidence, and
        # using it here would bleed other briefs' content into this one's record.
        # Only when the evaluator never emitted anything identifiable for this
        # brief_id at all does `raw_text` remain the sole available evidence.
        fallback_evidence: str | None = None
        for snippet, obj in candidates_by_id[bid]:
            if fallback_evidence is None:
                fallback_evidence = snippet
            verdict_type = obj.get("verdict")
            evidence = obj.get("evidence")
            dup_raw = obj.get("duplicate_of")
            duplicate_of = (
                dup_raw if isinstance(dup_raw, str) and dup_raw.strip() else None
            )
            confidence = obj.get("confidence")

            has_evidence = isinstance(evidence, str) and evidence.strip() != ""
            has_verdict = verdict_type in VALID_VERDICT_TYPES
            has_valid_target = has_verdict and _has_valid_target(
                verdict_type, obj, duplicate_of, presented_candidates, known_repos
            )

            if has_verdict and has_evidence and has_valid_target:
                target_change = obj.get("target_change")
                target_quote = obj.get("target_quote")
                target_repo = obj.get("target_repo")
                proposed_change_name = obj.get("proposed_change_name")
                question = obj.get("question")
                refuted_span = obj.get("refuted_span")
                corrected_span = obj.get("corrected_span")
                judgment_reason = obj.get("judgment_reason")
                blocked_on = obj.get("blocked_on")
                raw_coverage = obj.get("failure_coverage")
                failure_coverage = (
                    [
                        {
                            "failure": entry["failure"].strip(),
                            "evidence": entry["evidence"].strip(),
                        }
                        for entry in raw_coverage
                        if isinstance(raw_coverage, list)
                        for entry in [entry]
                        if isinstance(entry, dict)
                        and isinstance(entry.get("failure"), str)
                        and entry["failure"].strip()
                        and isinstance(entry.get("evidence"), str)
                        and entry["evidence"].strip()
                    ]
                    if isinstance(raw_coverage, list)
                    else []
                )
                chosen = Verdict(
                    brief_id=bid,
                    verdict=verdict_type,
                    duplicate_of=duplicate_of,
                    evidence=evidence,
                    confidence=confidence if isinstance(confidence, str) else None,
                    target_change=target_change
                    if isinstance(target_change, str)
                    else None,
                    target_quote=target_quote
                    if isinstance(target_quote, str)
                    else None,
                    target_repo=target_repo if isinstance(target_repo, str) else None,
                    proposed_change_name=proposed_change_name
                    if isinstance(proposed_change_name, str)
                    else None,
                    question=question if isinstance(question, str) else None,
                    refuted_span=refuted_span
                    if isinstance(refuted_span, str)
                    else None,
                    corrected_span=corrected_span
                    if isinstance(corrected_span, str)
                    else None,
                    judgment_reason=judgment_reason
                    if isinstance(judgment_reason, str)
                    else None,
                    blocked_on=blocked_on if isinstance(blocked_on, str) else None,
                    failure_coverage=failure_coverage,
                )
                break

        resolved = (
            chosen
            if chosen is not None
            else Verdict(
                brief_id=bid,
                verdict="keep",
                duplicate_of=None,
                evidence=fallback_evidence
                if fallback_evidence is not None
                else raw_text,
                confidence=None,
            )
        )
        resolved = Verdict(
            **{
                **asdict(resolved),
                "premise_check": premise_by_brief.get(bid, []),
                "dependency_freshness": list(dependency_freshness or []),
            }
        )
        if no_repo and resolved.verdict == "keep":
            resolved = Verdict(
                brief_id=resolved.brief_id,
                verdict="needs-decision",
                duplicate_of=None,
                evidence=resolved.evidence,
                confidence=resolved.confidence,
                question=REPO_ASSIGNMENT_QUESTION,
                premise_check=resolved.premise_check,
                dependency_freshness=resolved.dependency_freshness,
            )
        verdicts.append(resolved)
    return verdicts


def evaluate_briefs(
    repo: str,
    briefs: list[Path],
    *,
    agent: str = "claude",
    cwd: str | Path,
    repos_root: str | Path | None = None,
) -> list[Verdict]:
    """The full per-group evaluation pipeline, per design D9.

    Chains `evaluate_group()` (which itself runs the mechanical premise check
    per brief, per 4.1(d)) -> `parse_verdicts()` (copying each brief's premise
    results onto its `Verdict`, and converting a would-be `keep` to
    `needs-decision` for a `{NO_REPO_KEY}` group) -> `apply_wip_cap_preview()`
    -> `escalate()` (applied per brief, using that brief's own path and
    ranked candidates, so a stalled `keep` past its repo's escalation
    threshold is rewritten before this function returns). `repos_root` is
    only consulted by `escalate()`'s cap re-check when it needs to resolve a
    repo path indirectly -- most callers pass it straight from `cmd_evaluate`.

    Replaces `cmd_evaluate()`'s previous hand-wiring of
    `evaluate_group`/`parse_verdicts`/`apply_wip_cap_preview` (3.1-3.3) with
    a single call, so `router.skill_dispatch.evaluate_single_brief()` (4.3)
    gets the identical pipeline for a single ad hoc brief instead of
    re-deriving it.
    """
    no_repo = repo == NO_REPO_KEY
    by_id = {path.stem: path for path in briefs}

    verdicts: list[Verdict] = []
    for result in evaluate_group(
        repo, briefs, agent=agent, cwd=cwd, repos_root=repos_root
    ):
        if result.get("exhausted"):
            raise EvaluatorUnavailable(
                repo, result["brief_ids"], result.get("failure_class", "")
            )
        group_verdicts = parse_verdicts(
            result["raw_text"],
            result["brief_ids"],
            candidates_by_brief=result["candidates_by_brief"],
            premise_by_brief=result.get("premise_by_brief"),
            no_repo=no_repo,
            known_repos_by_brief=result.get("known_repos_by_brief"),
            dependency_freshness=result.get("dependency_freshness"),
        )
        group_verdicts = apply_wip_cap_preview(repo, group_verdicts)
        for v in group_verdicts:
            path = by_id.get(v.brief_id)
            candidates = result["candidates_by_brief"].get(v.brief_id, [])
            if path is not None:
                v = escalate(v, path, repo, candidates)
            verdicts.append(v)
    return verdicts


def resolve_duplicate_targets(verdicts: list[Verdict]) -> list[Verdict]:
    """Downgrade dangling `duplicate-of` verdicts to a no-op `keep`.

    Implements the spec's "Duplicate-of verdicts resolve safely" requirement: a
    `duplicate-of` verdict is only safe to act on when its target brief is either
    absent from this batch (not re-evaluated here, so its queue state is
    unaffected by this run) or itself verdicted `keep`. Any other target verdict
    (`stale-close`, `needs-update`, or another `duplicate-of`) means the target is
    about to be closed or rewritten by this same run, so the pointer would apply
    against a moving target -- the referencing verdict is downgraded to `keep`
    (an always-no-op per 4.2's `apply_verdicts()`) with a logged warning, evidence
    and confidence otherwise untouched, rather than acted on.
    """
    by_id = {v.brief_id: v for v in verdicts}
    resolved: list[Verdict] = []
    for v in verdicts:
        target = by_id.get(v.duplicate_of) if v.verdict == "duplicate-of" else None
        if target is not None and target.verdict != "keep":
            logger.warning(
                "dangling duplicate-of: '%s' points to '%s', verdicted '%s' "
                "(not keep/absent) in this batch -- downgrading to a no-op keep",
                v.brief_id,
                v.duplicate_of,
                target.verdict,
            )
            resolved.append(
                Verdict(
                    brief_id=v.brief_id,
                    verdict="keep",
                    duplicate_of=None,
                    evidence=v.evidence,
                    confidence=v.confidence,
                )
            )
        else:
            resolved.append(v)
    return resolved


def _resolve_brief_path(identifier: str) -> Path | None:
    """Locate `identifier`'s brief file, trying `queue_dir()` before `picked_dir()`.

    Only `_apply_needs_update()` needs this: `needs-update` never claims the
    brief, so by the time `apply` runs it may still be sitting in queue/, or
    (if some other session claimed it in the meantime) in picked/ instead.
    `stale-close`/`duplicate-of` don't need this -- `claim()` already resolves
    against queue/ itself.
    """
    for folder in (queue_dir(), picked_dir()):
        res = resolve(identifier, folder)
        if res["status"] == "match":
            return Path(res["candidates"][0])
    return None


def _owned_error(brief_id: str, base: dict) -> dict | None:
    """`status: error` entry naming the owner when `brief_id` sits in `picked/`
    (design D4); `None` when the brief is unowned. Appending a triage note to a
    brief another claimant holds would race their edits."""
    holder = brief_claim_holder(brief_id)
    if holder is None:
        return None
    path, claimed_by, claimed_at = holder
    if path.parent != picked_dir():
        return None
    return {
        **base,
        "status": "error",
        "path": str(path),
        "error": f"brief owned by {claimed_by or '?'} (claimed-at {claimed_at or '?'})",
    }


def _uncovered_failures(v: Verdict) -> list[str]:
    """Return live focus items not paired with resolving stale-close evidence."""
    if v.verdict != "stale-close":
        return []
    path = _resolve_brief_path(v.brief_id)
    if path is None:
        return ["live focus unavailable"]
    items = premise_check.reported_failure_items(_brief_focus(path))
    covered = {
        entry["failure"]
        for entry in v.failure_coverage
        if isinstance(entry, dict)
        and isinstance(entry.get("failure"), str)
        and isinstance(entry.get("evidence"), str)
        and entry["evidence"].strip()
    }
    return [item for item in items if item not in covered]


def _apply_close(v: Verdict) -> dict:
    """`stale-close`/`duplicate-of`: `claim()` then `done(..., note=evidence)`.

    Passes `triaged=True` (plus `duplicate_of` for `duplicate-of`) so `done()`
    treats this as a triage closure: the Route-C planning-vs-implementation
    decision gate does not apply, and a consolidated batch closed as a
    duplicate is not asked for per-sub-item shipping evidence (its sub-items
    live on in the surviving brief). If `done()` still doesn't return "done"
    (ownership mismatch, an unbacked re-verification claim, ...), the brief
    must not stay stranded in
    `picked/` under a `queue-triage` claim nobody will ever release -- so
    this releases it back to `queue/` before returning the error entry,
    keeping a failed apply a true no-op.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "claim+done",
        "confirm": True,
        "note": v.evidence,
    }
    uncovered = _uncovered_failures(v)
    if uncovered:
        return {
            **base,
            "action": "keep",
            "status": "downgraded-to-keep",
            "error": "stale-close lacks failure coverage for: " + "; ".join(uncovered),
        }
    claim_res = _claim_or_reclaim_stale(v.brief_id, by="queue-triage")
    if claim_res["status"] != "claimed":
        detail = claim_res.get("detail") or claim_res.get("error")
        return {
            **base,
            "status": "error",
            "path": claim_res.get("path"),
            "error": f"claim: {claim_res['status']}"
            + (f" -- {detail}" if detail else ""),
        }
    done_res = done(
        v.brief_id, note=v.evidence, triaged=True, duplicate_of=v.duplicate_of
    )
    if done_res["status"] != "done":
        detail = done_res.get("error")
        release_res = release(v.brief_id)
        return {
            **base,
            "status": "error",
            "path": done_res.get("path"),
            "error": f"done: {done_res['status']}" + (f" ({detail})" if detail else ""),
            "rolled_back": release_res["status"] == "released",
        }
    return {**base, "status": "executed", "path": done_res.get("path"), "error": None}


def _needs_update_is_mechanical(v: Verdict, focus: str) -> bool:
    """True when `v`'s refutation is safe to rewrite against `focus`, the
    brief's *live* focus text: no `judgment_reason` overriding it, a
    `refuted_span` long enough to locate unambiguously
    (`_MIN_REFUTED_SPAN_LEN`), and still present verbatim in what the brief
    says right now. Shared by `_apply_needs_update()` and `_preview_verdict()`
    so the preview picks the same branch the apply would.
    """
    span = v.refuted_span
    return bool(
        not v.judgment_reason
        and span
        and len(span) >= _MIN_REFUTED_SPAN_LEN
        and span in focus
    )


def _needs_update_rewritten_focus(v: Verdict, focus: str) -> str:
    """The focus text a mechanical rewrite would leave behind.

    Only the approved span is touched -- surrounding text (including
    whitespace) is preserved verbatim. Callers that need to know whether the
    rewrite would erase the brief's focus entirely (a proposal to empty the
    brief rather than a correction) check `.strip()` on the result rather
    than relying on this function to have stripped it, so a stripped result
    is never written to disk.
    """
    return focus.replace(v.refuted_span or "", v.corrected_span or "", 1)


def _focus_rewrite_summary(v: Verdict) -> str:
    """The `## Triage` body line describing a focus rewrite.

    Shared by `_apply_needs_update_mechanical()` and `_apply_work_directly()`
    so both spell the same rewrite the same way in the brief's body.
    """
    replacement = v.corrected_span or ""
    if replacement:
        return f"Rewrote focus: replaced {v.refuted_span!r} with {replacement!r}."
    return f"Rewrote focus: removed {v.refuted_span!r}."


def _needs_update_empty_focus_question(v: Verdict) -> str:
    """The question an all-of-the-focus refutation files a decision under.

    Shared by `_apply_needs_update_mechanical()` and `_preview_verdict()` so
    the preview quotes the same question the apply would file.
    """
    return (
        f"Queue-triage refuted {v.refuted_span!r}, which is this brief's "
        f"entire focus text -- removing this claim would leave no remaining "
        f"focus text. Should the brief be closed, or rewritten around a "
        f"different focus?"
    )


def _needs_update_judgment_question(v: Verdict) -> str:
    """The question a `needs-update` verdict files a decision under.

    `v.judgment_reason` when the evaluator classified the brief as needing a
    genuine human call; otherwise the generated stale-span question for a
    `refuted_span` that no longer matches the brief's live focus text (the
    brief moved on between evaluate and apply, so there is nothing safe to
    rewrite mechanically). Shared by `_apply_needs_update_judgment()` and
    `_preview_verdict()` so the preview quotes the same question the apply
    would file.
    """
    if v.judgment_reason:
        return v.judgment_reason
    return (
        f"Queue-triage refuted {v.refuted_span!r}, but that text no longer "
        f"matches this brief's current focus text -- how should the brief be "
        f"resolved?"
    )


def _apply_needs_update_judgment(v: Verdict, path: Path) -> dict:
    """`needs-update` that needs a human call: file it as a pending decision.

    Reuses `_apply_needs_decision()` wholesale via a synthetic
    `needs-decision` verdict carrying `_needs_update_judgment_question()` --
    the situation is identical (an automated run could not resolve the brief
    on its own), so it gets the identical deterministic-identity,
    stamp-the-brief, leave-it-queued treatment. The returned entry's
    `verdict` is overlaid back to `"needs-update"` so the action log still
    reports the verdict that was actually confirmed, with `routed_to`
    recording where it was sent. `path` is the already-resolved brief
    (`_apply_needs_decision()` re-resolves it itself when stamping).
    """
    del path  # the decision path re-resolves the brief when it stamps it
    synthetic = Verdict(
        brief_id=v.brief_id,
        verdict="needs-decision",
        duplicate_of=None,
        evidence=v.evidence,
        confidence=v.confidence,
        repo=v.repo,
        question=_needs_update_judgment_question(v),
    )
    return {
        **_apply_needs_decision(synthetic),
        "verdict": "needs-update",
        "routed_to": "needs-decision",
    }


def _apply_needs_update_mechanical(
    v: Verdict,
    path: Path,
    run_date: str,
    *,
    agent: str = "claude",
    repos_root: str | Path | None = None,
) -> dict:
    """`needs-update` with a quotable refutation: rewrite the focus, re-evaluate.

    Replaces `v.refuted_span` (already confirmed present in the brief's live
    focus text by `_apply_needs_update()`) with `v.corrected_span`, or drops
    it when there is no correction, then appends the usual
    `## Triage <run_date>` note recording what changed. A rewrite that would
    leave no focus text at all is not a rewrite -- it is a proposal to empty
    the brief, so it is routed to a human decision instead.

    The rewritten brief is immediately re-evaluated (`evaluate_briefs()`) so
    the run's output carries the verdict the *corrected* brief earns rather
    than stopping at "the old one was wrong". That fresh verdict is reported
    under `reevaluation`, never applied here: applying it would be closing a
    brief on a verdict no human approved. A re-evaluation failure is
    recorded, not raised -- the rewrite is already on disk and must not be
    lost to a spawn error.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "mechanical-rewrite",
        "confirm": True,
        "note": v.evidence,
        "rewrite": {"removed": v.refuted_span, "replacement": v.corrected_span or ""},
    }
    new_focus = _needs_update_rewritten_focus(v, _brief_focus(path))
    if not new_focus.strip():
        return _apply_needs_update_judgment(
            replace(v, judgment_reason=_needs_update_empty_focus_question(v)),
            path,
        )

    summary = _focus_rewrite_summary(v)
    try:
        _set_fm_fields(path, {"focus": new_focus})
        content = path.read_text(encoding="utf-8")
        path.write_text(
            content.rstrip("\n")
            + f"\n\n## Triage {run_date}\n\n{summary}\n\n{v.evidence}\n",
            encoding="utf-8",
        )
    except (OSError, ValueError) as exc:
        return {**base, "status": "error", "path": str(path), "error": str(exc)}

    repo = _effective_repo(v)
    if repo and repo != NO_REPO_KEY:
        repo_dir = _resolve_repo_dir(repo, repos_root)
        if repo_dir is None:
            reevaluation = {
                "status": "error",
                "verdict": None,
                "error": f"could not resolve repo {repo!r} to a directory under repos_root={repos_root!r}",
            }
            return {
                **base,
                "status": "executed",
                "path": str(path),
                "error": None,
                "reevaluation": reevaluation,
            }
        cwd = repo_dir
    else:
        cwd = _worktrail_repo_root()
    try:
        fresh = evaluate_briefs(
            repo or NO_REPO_KEY,
            [path],
            agent=agent,
            cwd=cwd,
            repos_root=repos_root,
        )
    except Exception as exc:  # noqa: BLE001
        reevaluation = {"status": "error", "verdict": None, "error": str(exc)}
    else:
        reevaluation = {
            "status": "produced",
            "verdict": asdict(fresh[0]) if fresh else None,
            "error": None,
        }
    return {
        **base,
        "status": "executed",
        "path": str(path),
        "error": None,
        "reevaluation": reevaluation,
    }


def _apply_needs_update(
    v: Verdict,
    run_date: str,
    *,
    agent: str = "claude",
    repos_root: str | Path | None = None,
) -> dict:
    """`needs-update`: rewrite mechanically, file a decision, or append a note.

    Three branches, in order:

    - `judgment_reason` set -> `_apply_needs_update_judgment()`: the evaluator
      said resolving this brief needs a human call, so it files one.
    - `refuted_span` set, at least `_MIN_REFUTED_SPAN_LEN` characters, and
      present verbatim in the brief's *live* focus text ->
      `_apply_needs_update_mechanical()`: the refutation is still quotable
      against what the brief says right now, so it is safe to rewrite.
    - `refuted_span` set but failing that check (too short to locate
      unambiguously, or the brief drifted since evaluate ran) ->
      `_apply_needs_update_judgment()`, which generates the stale-span
      question. A blind rewrite here would edit text the evaluator never saw.

    An evidence-only `needs-update` (neither field, the pre-split shape) falls
    through to the original behaviour: append an in-place `## Triage
    <run_date>` body section, in the same section shape
    `is_recently_triaged()` scans for, so a subsequent triage run's dedup
    check sees this run's note without any extra bookkeeping. The brief
    itself is left in place -- unlike `_apply_close()`, no branch here claims
    or closes it.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "append-triage-note",
        "confirm": True,
        "note": v.evidence,
    }
    path = _resolve_brief_path(v.brief_id)
    if path is None:
        return {
            **base,
            "status": "error",
            "path": None,
            "error": "brief not found in queue/ or picked/",
        }
    if v.judgment_reason:
        return _apply_needs_update_judgment(v, path)
    if v.refuted_span:
        if _needs_update_is_mechanical(v, _brief_focus(path)):
            return _apply_needs_update_mechanical(
                v, path, run_date, agent=agent, repos_root=repos_root
            )
        return _apply_needs_update_judgment(v, path)
    owned = _owned_error(v.brief_id, base)
    if owned is not None:
        return owned
    try:
        content = path.read_text(encoding="utf-8")
        path.write_text(
            content.rstrip("\n") + f"\n\n## Triage {run_date}\n\n{v.evidence}\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return {**base, "status": "error", "path": str(path), "error": str(exc)}
    return {**base, "status": "executed", "path": str(path), "error": None}


def _apply_keep(v: Verdict, run_date: str) -> dict:
    """`keep`: append an in-place `## Triage <run_date>` note recording the streak.

    Mirrors `_apply_needs_update()`'s append shape but stamps `verdict: keep`
    and `keep-count: <n+1>` ahead of the evidence -- `n` is `path`'s current
    `consecutive_keep_count()`, read before this note is appended -- so a
    later run's `consecutive_keep_count()`/`escalation_due()` (4.2) can read
    the streak straight off the file without re-deriving it from evidence
    text.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "append-triage-note",
        "confirm": True,
        "note": v.evidence,
    }
    path = _resolve_brief_path(v.brief_id)
    if path is None:
        return {
            **base,
            "status": "error",
            "path": None,
            "error": "brief not found in queue/ or picked/",
        }
    owned = _owned_error(v.brief_id, base)
    if owned is not None:
        return owned
    next_count = consecutive_keep_count(path) + 1
    try:
        if v.blocked_on is not None:
            if v.blocked_on:
                _set_fm_fields(path, {"blocked-on": v.blocked_on})
            else:
                _remove_fm_field(path, "blocked-on")
        content = path.read_text(encoding="utf-8")
        path.write_text(
            content.rstrip("\n")
            + f"\n\n## Triage {run_date}\n\nverdict: keep\nkeep-count: {next_count}"
            f"\n\n{v.evidence}\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return {**base, "status": "error", "path": str(path), "error": str(exc)}
    return {**base, "status": "executed", "path": str(path), "error": None}


def _work_directly_downgrade_note(v: Verdict) -> str:
    """Downgrade-to-`keep` note for `work-directly`, naming which half of
    `_work_directly_accepted()`'s check failed (design D6) -- both halves,
    since only `v` failing *both* the evidence-text and premise-check
    checks ever reaches this note (either alone is accepted)."""
    return (
        "evidence does not cite a test, check, or command, and no premise-"
        "check entry was confirmed -- downgraded to keep"
    )


def _work_directly_whole_focus_note(v: Verdict) -> str:
    """Downgrade-to-`keep` note for an accepted `work-directly` verdict whose
    `refuted_span` covers the brief's *entire* focus text.

    Refuting all of it is not a correction to seed the brief around -- there
    would be no focus text left to work on -- so the brief is left untouched
    and unseeded. Shared by `_apply_work_directly()` and `_preview_verdict()`
    so the preview quotes the same note the apply would record.
    """
    return (
        f"queue-triage refuted {v.refuted_span!r}, which is this brief's entire "
        f"focus text -- nothing would be left to work on directly, so the brief "
        f"is left unseeded"
    )


def _apply_work_directly(v: Verdict, run_date: str) -> dict:
    """`work-directly`: stamp `seeded-from`/`recommended-route` in place, or downgrade to `keep`.

    Requires `_work_directly_accepted(v)` (design D6): `v.evidence` citing a
    specific test, check, or command (`_REPRODUCTION_EVIDENCE_RE`, per the
    evaluator prompt's "work-directly requires reproduction evidence" rule),
    or a confirmed entry in `v.premise_check` -- evidence that only restates
    the brief's description, with no premise-check confirmation either, is not
    proof this is directly actionable right now, so this downgrades to a
    no-op `keep` rather than stamping it. When accepted, the brief's
    frontmatter is stamped `seeded-from: triage:<run_date>:direct` and
    `recommended-route: F` and the brief is left in `queue/` -- unlike
    `stale-close`, `work-directly` never claims or closes it.

    An accepted verdict may additionally carry a `refuted_span` correcting one
    claim in the brief's focus text. When that span is still mechanically
    rewritable against the brief's live focus
    (`_needs_update_is_mechanical()`), the rewritten focus is written
    alongside the stamp and reported as `rewrite`; when the rewrite would
    leave no focus text at all, there is nothing to work on directly, so this
    downgrades to `keep` with `_work_directly_whole_focus_note()` and writes
    nothing. Every accepted case appends a `## Triage <run_date>` section
    recording the rewrite (when there was one) and the verdict's evidence.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "confirm": True,
        "note": v.evidence,
    }
    if not _work_directly_accepted(v):
        return {
            **base,
            "action": "noop",
            "status": "downgraded-to-keep",
            "path": None,
            "error": None,
            "note": _work_directly_downgrade_note(v),
        }

    path = _resolve_brief_path(v.brief_id)
    if path is None:
        return {
            **base,
            "action": "stamp-frontmatter",
            "status": "error",
            "path": None,
            "error": "brief not found in queue/ or picked/",
        }
    fields = {
        "seeded-from": f"triage:{run_date}:direct",
        "recommended-route": "F",
    }
    rewrite = None
    if _needs_update_is_mechanical(v, _brief_focus(path)):
        new_focus = _needs_update_rewritten_focus(v, _brief_focus(path))
        if not new_focus.strip():
            return {
                **base,
                "action": "noop",
                "status": "downgraded-to-keep",
                "path": None,
                "error": None,
                "note": _work_directly_whole_focus_note(v),
            }
        fields["focus"] = new_focus
        rewrite = {"removed": v.refuted_span, "replacement": v.corrected_span or ""}

    summary = f"{_focus_rewrite_summary(v)}\n\n" if rewrite else ""
    try:
        _remove_fm_field(path, "blocked-on")
        _set_fm_fields(path, fields)
        content = path.read_text(encoding="utf-8")
        path.write_text(
            content.rstrip("\n")
            + f"\n\n## Triage {run_date}\n\n{summary}{v.evidence}\n",
            encoding="utf-8",
        )
    except (OSError, ValueError) as exc:
        return {
            **base,
            "action": "stamp-frontmatter",
            "status": "error",
            "path": str(path),
            "error": str(exc),
        }
    entry = {
        **base,
        "action": "stamp-frontmatter",
        "status": "executed",
        "path": str(path),
        "error": None,
    }
    if rewrite:
        entry["rewrite"] = rewrite
    return entry


# Per design D8: filed via `decisions.ask()`, which builds the versioned
# envelope with `decisions.pending_decision_envelope()` under the hood --
# `_apply_needs_decision()` supplies the mandatory `why`/`context`/`options`
# fields `ask()` itself requires (an evaluator verdict carries a question and
# evidence, not a full structured decision record) generically, since every
# `needs-decision` verdict shares the same underlying situation: an automated
# run could not resolve the brief on its own.
_NEEDS_DECISION_WHY = (
    "Queue-triage evaluation could not resolve this brief without a human "
    "product decision; see the cited evidence."
)
_NEEDS_DECISION_OPTIONS = [
    "Proceed with the brief as currently scoped",
    "Revise or close the brief per the evaluator's findings",
]


def _apply_needs_decision(v: Verdict) -> dict:
    """`needs-decision`: file a pending decision, leaving the brief queued.

    Builds a deterministic `decisions.decision_identity()` (source
    `"queue-triage"`, subject=`v.brief_id`, question=`v.question`) so a later
    run re-evaluating the same still-open question converges on the existing
    record instead of filing a duplicate, then files it via `decisions.ask()`
    -- which builds the versioned envelope with `pending_decision_envelope()`
    and stamps the brief `awaiting-decision: <id>` in place. `release_brief`
    is always False: unlike `_apply_close()`, this action never claims the
    brief in the first place, so there is nothing to release -- it simply
    stays in `queue/`, now excluded from later `evaluate` runs by
    `has_unresolved_decision()` until a human answers.

    `ask()`'s own result fields are checked, not just `error`: a failed
    brief stamp (`brief_stamped` false) is reported as `status="error"`
    rather than `"executed"`, matching `_apply_work_directly()`'s fail-closed
    behaviour -- otherwise the skip clause above silently would not hold for
    that brief while the log claims it does. A re-file against an already
    resolved decision (`decision_record_status == "already-resolved"`)
    creates nothing and re-stamps the brief with the resolved id, so it is
    reported as `status="already-resolved"`, not `"executed"`.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "file-decision",
        "confirm": True,
        "note": v.evidence,
    }
    question = (v.question or "").strip()
    if not question:
        return {
            **base,
            "status": "error",
            "path": None,
            "error": "verdict has no question to file a decision for",
        }

    repo = v.repo if v.repo and v.repo != NO_REPO_KEY else None
    decision_id = decisions.decision_identity(
        source="queue-triage",
        repo=repo or NO_REPO_KEY,
        subject=v.brief_id,
        question=question,
    )
    try:
        result = decisions.ask(
            question,
            background=v.evidence,
            why=_NEEDS_DECISION_WHY,
            context=v.evidence,
            options=list(_NEEDS_DECISION_OPTIONS),
            repo=repo,
            brief=v.brief_id,
            release_brief=False,
            decision_id=decision_id,
            source="queue-triage",
            subject=v.brief_id,
        )
    except ValueError as exc:
        return {**base, "status": "error", "path": None, "error": str(exc)}

    if result.get("error"):
        return {
            **base,
            "status": "error",
            "path": result.get("path"),
            "error": result["error"],
        }
    if not result.get("brief_stamped"):
        return {
            **base,
            "status": "error",
            "path": result.get("path"),
            "error": (
                f"decision record {result.get('id')!r} was created/found at "
                f"{result.get('path')}, but the brief could not be stamped "
                f"with awaiting-decision: (not found under queue/ or "
                f"picked/, or unwritable) -- the skip clause in later "
                f"evaluate runs will not hold for this brief"
            ),
            "decision_id": result.get("id"),
            "decision_record_status": result.get("status"),
        }
    if result.get("status") == "already-resolved":
        return {
            **base,
            "status": "already-resolved",
            "path": result.get("path"),
            "error": None,
            "decision_id": result.get("id"),
            "decision_record_status": result.get("status"),
        }
    return {
        **base,
        "status": "executed",
        "path": result.get("path"),
        "error": None,
        "decision_id": result.get("id"),
        "decision_record_status": result.get("status"),
    }


def _planned_fold_propose_target(v: Verdict) -> str | None:
    """The change id a fold/propose apply would target -- `target_change`
    for `fold-into-change`, `proposed_change_name` for `propose-change`."""
    return (
        v.target_change if v.verdict == "fold-into-change" else v.proposed_change_name
    )


def _planned_fold_propose_branch(v: Verdict) -> str:
    """The branch name a fold/propose apply (3.1/3.2) would create.

    Deterministic from the verdict's own fields alone -- no worktree or git
    call is made to produce this, so it is safe to compute for a preview
    without needing to run the fold/propose apply action itself.
    """
    if v.verdict == "fold-into-change":
        return f"queue-triage/fold-{v.brief_id}-into-{v.target_change}"
    return f"queue-triage/propose-{v.proposed_change_name}"


def _planned_fold_propose_pr_title(v: Verdict) -> str:
    """The pull request title a fold/propose apply (3.1/3.2) would open with."""
    if v.verdict == "fold-into-change":
        return f"Fold {v.brief_id} into {v.target_change}"
    return f"Propose change: {v.proposed_change_name}"


def _fold_propose_worktree_dir(repo: Path, branch: str) -> Path:
    """Sibling-directory worktree path for `branch`, mirroring
    `orchestrator.worktree.default_worktree_base()`'s `<repo>-worktrees/`
    convention -- kept as a plain slug-of-branch subdirectory here since a
    fold/propose apply has no per-task/spec naming to reuse.
    """
    return repo.parent / f"{repo.name}-worktrees" / branch.replace("/", "-")


def _repo_base_branch(repo: Path) -> str:
    """`repo`'s base branch: policy's `base_branch` first, else `origin/HEAD`'s
    target, else `main`. Mirrors `router.sweep_stale_worktrees.default_base_branch()`
    (not imported: this module already reads policy directly for
    `_repo_wip_cap()`, and a fold/propose apply's branch point should honor
    an explicit `base_branch` override the same way other repo-scoped git
    operations in this codebase do).
    """
    from ..router import policy as policy_mod

    configured = policy_mod.load_policy(repo).get("base_branch")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "symbolic-ref",
                "--short",
                "refs/remotes/origin/HEAD",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "main"
    if result.returncode == 0:
        branch = result.stdout.strip()
        if branch.startswith("origin/"):
            return branch[len("origin/") :]
    return "main"


_TASK_GROUP_HEADING_RE = re.compile(r"^##\s+(\d+)\.", re.MULTILINE)


def _next_task_group_number(tasks_text: str) -> int:
    """One past the highest `## N.` group heading in `tasks_text`, or `1` if none."""
    numbers = [int(n) for n in _TASK_GROUP_HEADING_RE.findall(tasks_text)]
    return max(numbers) + 1 if numbers else 1


_GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
# `worktrail-compile` on an OpenSpec change may run one model inference pass
# (no static per-task file scope in tasks.md); bound it well above the
# evaluator's own spawn so a slow pass fails loud instead of hanging the drain.
_COMPILE_TIMEOUT_S = 900


def _github_slug(url: str) -> str | None:
    m = _GITHUB_SLUG_RE.search(url.strip())
    return m.group(1) if m else None


def _push_target(repo_path: Path) -> tuple[str, str | None]:
    """Remote to push a triage branch to, plus its GitHub `owner/repo` slug for
    `gh pr create -R`.

    Honours `git config remote.pushDefault` -- the standard git knob for "I
    push to my fork, not upstream" -- and falls back to `origin` with no slug
    (so `gh` infers the base repo the way it always did). Live 2026-09-02: the
    first unattended propose-change against `aspens`, whose `origin` is the
    upstream `aspenkit/aspens`, pushed there and was denied; the fork remote
    was never consulted.
    """
    cfg = subprocess.run(
        ["git", "-C", str(repo_path), "config", "--get", "remote.pushDefault"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    remote = (cfg.stdout or "").strip() if cfg.returncode == 0 else ""
    if not remote:
        return "origin", None
    url = subprocess.run(
        ["git", "-C", str(repo_path), "remote", "get-url", remote],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    slug = _github_slug(url.stdout or "") if url.returncode == 0 else None
    return remote, slug


def _unpushed_base_error(repo_path: Path, base_branch: str, remote: str) -> str | None:
    """Error string when the local `base_branch` is ahead of the just-fetched
    `<remote>/<base_branch>` (`remote` being the push remote `_push_target()`
    resolved), else `None`.

    The worktree is branched off the remote ref, so any commit that exists
    only locally -- typically the very change a fold targets -- would be
    absent from it and the PR would edit a stale tree. A missing local
    `base_branch` (bare clone, detached checkout) is not an error: there is
    nothing local to be ahead.
    """
    counted = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "rev-list",
            "--count",
            f"{remote}/{base_branch}..{base_branch}",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if counted.returncode != 0:
        return None
    try:
        ahead = int(counted.stdout.strip() or "0")
    except ValueError:
        return None
    if ahead == 0:
        return None
    return (
        f"local {base_branch} is {ahead} commit(s) ahead of {remote}/{base_branch}; "
        f"the triage worktree is created from {remote}/{base_branch}, so push "
        f"{base_branch} first (or the PR would miss the target change)"
    )


def _worktree_pr_close(
    v: Verdict,
    *,
    repo_path: Path,
    branch: str,
    base_branch: str,
    worktree_dir: Path,
    prepare: Callable[[Path], str | None],
    validate_target: str,
    commit_message: str,
    pr_body: str,
) -> dict:
    """Shared worktree + validate + landing via router.land_pr + claim/close sequence.

    Claims the brief atomically before any other work starts, so a second
    concurrent triage run for the same brief id sees `already-claimed` and
    returns immediately instead of racing this one through its own
    worktree/PR pipeline -- the fix for the duplicate-PR incident this
    guards against (two concurrent triage runs each evaluated and applied
    the same intake brief, producing two separate merged OpenSpec proposal
    PRs for the same feature before either could see the other's work).
    Once claimed, per the spec's "Fold and propose are applied as a pull
    request, fail-closed" requirement: resolves the push remote once via
    `_push_target()` (`remote.pushDefault`, else `origin`), fetches
    `<remote>/<base_branch>` and creates a fresh worktree on `branch` off
    *that* remote ref -- the local
    `base_branch` in a long-lived checkout is routinely behind the remote, and
    branching off it opens a PR carrying unrelated regressions of already-
    merged work. The converse also fails closed: if the local `base_branch`
    carries commits that `<remote>/<base_branch>` does not (live 2026-09-03: a
    fold target committed locally but never pushed, so the worktree lacked
    files present at local HEAD), this returns `status="error"` naming the
    unpushed count rather than branching off a remote ref that predates the
    target change -- then bootstraps the fresh worktree with the repo policy's
    `worktree_bootstrap_cmd` (via `orchestrator.live.bootstrap_worktree`,
    `required=True`; unset/empty runs nothing, a failure returns
    `status="error"` naming the bootstrap and never reaches `land_pr`) --
    then calls `prepare(worktree_dir)` to let the caller author the
    change in place (returning an error string on failure, `None` on
    success), runs `openspec validate <validate_target> --strict`, and runs
    `worktrail-compile` on the change so its `.compile-ok` marker matches the
    edited `tasks.md`. Then lands the change via `router.land_pr` which commits,
    pushes, opens the pull request, watches CI, and completes the run record.
    Any failure before a PR URL is obtained releases the claimed brief back
    to `queue/` (`release()`) and returns `status="error"` with the `branch`
    name it would have used, so a caller can diagnose or retry without the
    queue and the target repo disagreeing about what happened. Once a PR URL
    exists, closes the brief (`done(..., triaged_to=pr_url)`); a rejected
    closure is reported with `rolled_back: False` and the brief stays claimed
    in `picked/` -- the PR exists, so the stalled-in-flight resume path closes
    it against that PR rather than a release re-queueing work the PR already
    captures. The local worktree is cleaned up
    in a `finally` except on `code_defect` or `review_threads_blocking` outcomes
    where it is left on disk for manual review, otherwise it is always
    removed regardless of outcome. The local branch is deleted too when no PR
    was ever created, and when the landing merged (`landed` with
    `final_status == "completed_and_merged"`) -- the merged commits live on
    the base branch and the stale local branch would otherwise accumulate.
    """
    result = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "open-pull-request",
        "confirm": True,
        "note": v.evidence,
    }

    claim_res = _claim_or_reclaim_stale(v.brief_id, by="queue-triage")
    if claim_res["status"] != "claimed":
        detail = claim_res.get("detail") or claim_res.get("error")
        return {
            **result,
            "status": "error",
            "path": claim_res.get("path"),
            "error": (
                f"claim: {claim_res['status']}" + (f" -- {detail}" if detail else "")
            ),
            "branch": branch,
        }

    pr_url = None
    outcome = None
    remote, _slug = _push_target(repo_path)
    try:
        fetch = subprocess.run(
            ["git", "-C", str(repo_path), "fetch", remote, base_branch],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if fetch.returncode != 0:
            return {
                **result,
                "status": "error",
                "path": None,
                "error": (
                    f"git fetch {remote} {base_branch} failed: "
                    f"{(fetch.stderr or fetch.stdout).strip()}"
                ),
                "branch": branch,
            }

        unpushed_error = _unpushed_base_error(repo_path, base_branch, remote)
        if unpushed_error:
            return {
                **result,
                "status": "error",
                "path": None,
                "error": unpushed_error,
                "branch": branch,
            }

        add = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree_dir),
                f"{remote}/{base_branch}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if add.returncode != 0:
            return {
                **result,
                "status": "error",
                "path": None,
                "error": f"git worktree add failed: {(add.stderr or add.stdout).strip()}",
                "branch": branch,
            }

        try:
            from ..router import policy as policy_mod

            bootstrap_cmd = policy_mod.load_policy(repo_path).get(
                "worktree_bootstrap_cmd"
            )
            try:
                bootstrap_worktree(
                    worktree_dir,
                    bootstrap_cmd,
                    log=lambda msg: print(msg, file=sys.stderr),
                    required=True,
                )
            except WorktreeAddError as e:
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": f"worktree bootstrap failed: {e}",
                    "branch": branch,
                }

            prepare_error = prepare(worktree_dir)
            if prepare_error:
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": prepare_error,
                    "branch": branch,
                }

            validate = subprocess.run(
                ["openspec", "validate", validate_target, "--strict"],
                check=False,
                capture_output=True,
                text=True,
                cwd=str(worktree_dir),
                timeout=120,
            )
            if validate.returncode != 0:
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": (
                        "openspec validate failed: "
                        f"{(validate.stderr or validate.stdout).strip()}"
                    ),
                    "branch": branch,
                }

            compiled = subprocess.run(
                [
                    "worktrail-compile",
                    str(worktree_dir / "openspec" / "changes" / validate_target),
                ],
                check=False,
                capture_output=True,
                text=True,
                cwd=str(worktree_dir),
                timeout=_COMPILE_TIMEOUT_S,
            )
            if compiled.returncode != 0:
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": (
                        "worktrail-compile failed: "
                        f"{(compiled.stderr or compiled.stdout).strip()}"
                    ),
                    "branch": branch,
                }

            land_request = LandRequest(
                repo=str(worktree_dir),
                base_branch=base_branch,
                title=_planned_fold_propose_pr_title(v),
                summary=pr_body,
                route="C",
                risk="low",
                run=None,
                request_summary=f"queue-triage {v.verdict} {v.brief_id}",
                commit_message=commit_message,
                watch_timeout_s=600,
            )
            outcome = land_pr(land_request)

            pr_url = outcome.pr_url or ""
            if outcome.outcome == "refused":
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": f"land_pr refused at {outcome.refused_step}"
                    + (f": {outcome.detail}" if outcome.detail else ""),
                    "branch": branch,
                }

            if not pr_url:
                return {
                    **result,
                    "status": "error",
                    "path": None,
                    "error": f"land_pr {outcome.outcome} but no pr_url returned",
                    "branch": branch,
                }
        finally:
            # Keep worktree on code_defect/review_threads_blocking for manual review
            if outcome is None or outcome.outcome not in (
                "code_defect",
                "review_threads_blocking",
            ):
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_path),
                        "worktree",
                        "remove",
                        "--force",
                        str(worktree_dir),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if not pr_url or (
                    outcome.outcome == "landed"
                    and outcome.final_status == "completed_and_merged"
                ):
                    subprocess.run(
                        ["git", "-C", str(repo_path), "branch", "-D", branch],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
    finally:
        # No PR was ever created -- release the claimed brief back to queue/
        # so the fold/propose pipeline never races a second concurrent apply
        # for the same brief, while leaving a failed attempt retryable.
        if not pr_url:
            release(v.brief_id)

    # Build the landing sub-dict for outcomes with a PR
    landing_dict = {
        "outcome": outcome.outcome,
        "run": outcome.run,
        "final_status": outcome.final_status,
        "merge_result": outcome.merge_result,
        "failing_checks": outcome.failing_checks,
    }

    # On code_defect/review_threads_blocking, keep the worktree and report it
    if outcome.outcome in ("code_defect", "review_threads_blocking"):
        landing_dict["worktree"] = str(worktree_dir)

    # A PR now exists -- from here on, closing the brief is safe to attempt.
    # Any failure past this point is reported against the now-real branch/PR,
    # never against a not-yet-opened one. The brief was already claimed above.
    done_res = done(v.brief_id, note=v.evidence, triaged_to=pr_url)
    if done_res["status"] != "done":
        detail = done_res.get("error")
        # The brief stays claimed in `picked/`: a PR exists, so there is no
        # work to re-queue. Releasing here would race the stalled-in-flight
        # resume path, which closes the brief against this PR.
        return {
            **result,
            "status": "error",
            "path": done_res.get("path"),
            "error": f"done: {done_res['status']}" + (f" ({detail})" if detail else ""),
            "rolled_back": False,
            "branch": branch,
            "pr_url": pr_url,
            "landing": landing_dict,
        }
    return {
        **result,
        "status": "executed",
        "path": done_res.get("path"),
        "error": None,
        "branch": branch,
        "pr_url": pr_url,
        "landing": landing_dict,
    }


_PATH_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")


# Sentence boundary for `_fold_task_instruction()`: a `.`/`!`/`?` followed by
# whitespace and an opening-capital word. The lookahead is what keeps a cited
# path or version intact -- `qa-pipeline.yml:1709` and `v1.0` have no
# whitespace after the dot, and an abbreviation like "e.g. a widget" is
# followed by a lowercase word.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(`])")


def _fold_task_instruction(focus: str, evidence: str) -> str:
    """One-line body for the checklist item `_apply_fold_into_change()` appends.

    The verdict `evidence` is written to argue why the fold belongs, not what to
    do, so using it as the task body produced items that read as a case with the
    action buried mid-paragraph (datalena PR #2975, task 12.1). The brief's
    `focus` is the field written as a statement of the work, and its FIRST
    sentence is the ask -- later sentences are the supporting detail that made
    the evidence unreadable as an instruction.

    Collapsed to a single line: a checklist item is one line, and a multi-line
    body would spill its tail out of the `- [ ]` item and stop parsing as a task
    at all. Falls back to the collapsed evidence when the brief carries no
    readable focus, so a fold never emits an empty task.
    """
    collapsed = " ".join(focus.split())
    if not collapsed:
        return " ".join(evidence.split())
    return _SENTENCE_SPLIT_RE.split(collapsed, maxsplit=1)[0]


def _fold_task_file_scope(
    worktree_dir: Path, *texts: str, exclude: Iterable[Path] = ()
) -> list[str]:
    """Explicit `files:` scope for the task `_apply_fold_into_change()` appends.

    `worktrail-compile` seeds a task's scope from an indented `files:` line
    when one is present and only falls back to model inference without it --
    and its scope check then refuses a task touching a `src/` file with no
    `tests/` path when a `tests/**/test_<stem>*.py` for that file already
    exists. Evidence like "src/pkg/mod.py:120-140 does X" cites the source file
    but never the test, so the inferred scope failed that check on every fold
    into a change with existing tests. This derives the scope the same way the
    check does: every path probe in `evidence` (line-number suffix stripped)
    that exists in the worktree, plus the first matching existing test file
    for each `src/` path -- the same glob `parallelism.py` uses. An empty
    result emits no `files:` line, leaving compile's inference as before.

    Takes every text the appended task is built from -- the brief focus the
    checklist item now states, and the verdict evidence -- because a path named
    only in the focus is still in the task's scope.

    `exclude` names paths the caller writes itself; they are never returned.
    The fold appends its own section to the target change's `proposal.md` and
    its task group to `tasks.md` before that task can ever run, so its evidence
    necessarily cites both as the record of where the fold landed -- while the
    task itself edits neither. Declaring them put every fold into the change's
    own `proposal.md` scope, and `parallelism.py`'s same-file chain rule then
    serialized the folded tasks against each other until the third fold into
    any one change failed compile outright (`3 > compile_max_same_file_chain`),
    making fold depth a hard cap of two per change.
    """
    excluded = {p.relative_to(worktree_dir).as_posix() for p in exclude}
    files: list[str] = []
    probes: list[str] = []
    for text in texts:
        probes.extend(brief_probes.extract_probes(text).get("paths", []))
    for probe in probes:
        rel = _PATH_LINE_SUFFIX_RE.sub("", probe)
        if rel in files or rel in excluded or not (worktree_dir / rel).is_file():
            continue
        files.append(rel)
    for rel in [f for f in files if f.startswith("src/")]:
        matches = sorted(worktree_dir.glob(f"tests/**/test_{Path(rel).stem}*.py"))
        if not matches:
            continue
        test_rel = matches[0].relative_to(worktree_dir).as_posix()
        if test_rel not in files:
            files.append(test_rel)
    return files


def _fold_task_kind(worktree_dir: Path, derived_scope: list[str], *texts: str) -> str:
    """Mark work supported only by existing machine-local files as e2e."""
    if derived_scope:
        return ""
    root = worktree_dir.resolve()
    for text in texts:
        for probe in brief_probes.extract_probes(text).get("paths", []):
            rel = _PATH_LINE_SUFFIX_RE.sub("", probe)
            candidate = (worktree_dir / rel).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                if candidate.is_file():
                    return "e2e"
    return ""


def _apply_fold_into_change(
    v: Verdict, *, repos_root: str | Path | None = None
) -> dict:
    """`fold-into-change`: worktree + proposal/tasks edit + validate + landing via router.land_pr + close.

    Appends a `## Folded from <brief-id>` section to the target change's
    `proposal.md` carrying the brief's focus and the triage evidence, and a new
    unchecked `## N. Folded from <brief-id>` task group to its `tasks.md`
    (`_next_task_group_number()`) whose checklist item states the work
    (`_fold_task_instruction()`) rather than the evidence, then hands off to
    `_worktree_pr_close()` for the shared validate/landing via router.land_pr
    sequence.
    """
    result = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "open-pull-request",
        "confirm": True,
        "note": v.evidence,
    }
    repo = v.repo if v.repo and v.repo != NO_REPO_KEY else None
    if not repo or not v.target_change:
        return {
            **result,
            "status": "error",
            "path": None,
            "error": "verdict is missing repo or target_change to fold into",
        }

    repo_path = _resolve_repo_dir(repo, repos_root)
    if repo_path is None:
        return {
            **result,
            "status": "error",
            "path": None,
            "error": f"could not resolve repo '{repo}' to a checkout on disk",
        }
    brief_path = _resolve_brief_path(v.brief_id)
    focus = _brief_focus(brief_path) if brief_path is not None else ""
    branch = _planned_fold_propose_branch(v)
    base_branch = _repo_base_branch(repo_path)
    worktree_dir = _fold_propose_worktree_dir(repo_path, branch)

    def prepare(worktree_dir: Path) -> str | None:
        change_dir = worktree_dir / "openspec" / "changes" / v.target_change
        proposal_path = change_dir / "proposal.md"
        tasks_path = change_dir / "tasks.md"
        if not proposal_path.is_file() or not tasks_path.is_file():
            return (
                f"target change '{v.target_change}' has no proposal.md/"
                f"tasks.md under {change_dir}"
            )

        try:
            proposal_text = proposal_path.read_text(encoding="utf-8")
            tasks_text = tasks_path.read_text(encoding="utf-8")
        except OSError as exc:
            return f"failed to read proposal.md/tasks.md: {exc}"

        quote = v.target_quote
        if (
            not isinstance(quote, str)
            or len(quote) < _MIN_TARGET_QUOTE_LEN
            or (quote not in proposal_text and quote not in tasks_text)
        ):
            return (
                f"target_quote {quote!r} was not found verbatim in target change "
                f"'{v.target_change}' proposal.md/tasks.md under {change_dir}"
            )

        try:
            folded_section = f"\n\n## Folded from {v.brief_id}\n\n"
            if focus.strip():
                folded_section += f"{focus.strip()}\n\n"
            folded_section += f"{v.evidence}\n"
            proposal_path.write_text(
                proposal_text.rstrip("\n") + folded_section,
                encoding="utf-8",
            )
            group_number = _next_task_group_number(tasks_text)
            task_instruction = _fold_task_instruction(focus, v.evidence)
            file_scope = _fold_task_file_scope(
                worktree_dir,
                focus,
                v.evidence,
                exclude=(proposal_path, tasks_path),
            )
            kind = _fold_task_kind(worktree_dir, file_scope, focus, v.evidence)
            task_block = f"- [ ] {group_number}.1 "
            if kind:
                task_block += f"[{kind}] "
            task_block += f"{task_instruction}\n"
            if file_scope:
                task_block += f"      files: {', '.join(file_scope)}\n"
            # The triage evidence argues why the fold belongs; it stays out of
            # the checklist item (which must read as an instruction) and out of
            # this group's prose, with one pointer to where it is written in
            # full so a tasks.md-only reader is never left hunting for it.
            rationale = (
                f"Triage evidence for this fold is in `proposal.md`'s "
                f"`## Folded from {v.brief_id}` section.\n\n"
            )
            tasks_path.write_text(
                tasks_text.rstrip("\n")
                + f"\n\n## {group_number}. Folded from {v.brief_id}\n\n"
                + rationale
                + task_block,
                encoding="utf-8",
            )
        except OSError as exc:
            return f"failed to edit proposal.md/tasks.md: {exc}"
        return None

    return _worktree_pr_close(
        v,
        repo_path=repo_path,
        branch=branch,
        base_branch=base_branch,
        worktree_dir=worktree_dir,
        prepare=prepare,
        validate_target=v.target_change,
        commit_message=f"Fold {v.brief_id} into {v.target_change}",
        pr_body=f"{v.evidence}\n\nFolded via queue-triage from brief `{v.brief_id}`.",
    )


def _apply_propose_change(
    v: Verdict, *, agent: str = "claude", repos_root: str | Path | None = None
) -> dict:
    """`propose-change`: worktree + `openspec new change` + agent-authored change + validate + landing via router.land_pr + close.

    Runs `openspec new change <proposed_change_name>` to scaffold the change
    directory, then one `spawnlib.spawn_agent()` call (per
    `PROPOSE_CHANGE_PROMPT_TEMPLATE`) to author `proposal.md`/`design.md`/
    `specs/`/`tasks.md` in place, before handing off to
    `_worktree_pr_close()` for the shared validate/landing via router.land_pr
    sequence (mirroring `_apply_fold_into_change()`, per the spec's "Fold
    and propose are applied as a pull request, fail-closed" requirement,
    which covers both verdict types).

    `repo` is `_effective_repo(v)` -- the group's own `repo` when it is not
    `NO_REPO_KEY`, else `v.target_repo` (2.5). When the group repo *was*
    `NO_REPO_KEY`, the queued brief itself carries no `repo:` yet, so once
    `_resolve_repo_dir()` confirms `repo` resolves to a real checkout (and
    before any worktree op), this stamps `repo: <repo>` onto the brief's
    frontmatter -- the stamp is reported back in the action-log entry, and
    survives even if the worktree/PR sequence that follows fails, since it
    happens first.
    """
    result = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "action": "open-pull-request",
        "confirm": True,
        "note": v.evidence,
    }
    repo = _effective_repo(v)
    if not repo or not v.proposed_change_name:
        return {
            **result,
            "status": "error",
            "path": None,
            "error": "verdict is missing repo or proposed_change_name to propose",
        }

    repo_path = _resolve_repo_dir(repo, repos_root)
    if repo_path is None:
        return {
            **result,
            "status": "error",
            "path": None,
            "error": f"could not resolve repo '{repo}' to a checkout on disk",
        }

    stamped: dict[str, str] | None = None
    if v.repo == NO_REPO_KEY:
        brief_path = _resolve_brief_path(v.brief_id)
        if brief_path is None:
            return {
                **result,
                "status": "error",
                "path": None,
                "error": "brief not found in queue/ or picked/ to stamp repo",
            }
        try:
            _set_fm_fields(brief_path, {"repo": repo})
        except (OSError, ValueError) as exc:
            return {
                **result,
                "status": "error",
                "path": str(brief_path),
                "error": str(exc),
            }
        stamped = {"repo": repo}

    branch = _planned_fold_propose_branch(v)
    base_branch = _repo_base_branch(repo_path)
    worktree_dir = _fold_propose_worktree_dir(repo_path, branch)

    def prepare(worktree_dir: Path) -> str | None:
        new_change = subprocess.run(
            ["openspec", "new", "change", v.proposed_change_name],
            check=False,
            capture_output=True,
            text=True,
            cwd=str(worktree_dir),
            timeout=60,
        )
        if new_change.returncode != 0:
            return (
                "openspec new change failed: "
                f"{(new_change.stderr or new_change.stdout).strip()}"
            )

        from ..orchestrator import spawnlib

        prompt = PROPOSE_CHANGE_PROMPT_TEMPLATE.format(
            repo=repo,
            proposed_change_name=v.proposed_change_name,
            brief_id=v.brief_id,
            evidence=v.evidence,
        )
        spawnlib.spawn_agent(prompt, worktree_dir, tier=DEFAULT_TIER, prefer=agent)

        change_dir = worktree_dir / "openspec" / "changes" / v.proposed_change_name
        proposal_path = change_dir / "proposal.md"
        tasks_path = change_dir / "tasks.md"
        if not proposal_path.is_file() or not tasks_path.is_file():
            return (
                "evaluator agent did not produce proposal.md/tasks.md "
                f"under {change_dir}"
            )
        return None

    entry = _worktree_pr_close(
        v,
        repo_path=repo_path,
        branch=branch,
        base_branch=base_branch,
        worktree_dir=worktree_dir,
        prepare=prepare,
        validate_target=v.proposed_change_name,
        commit_message=f"Propose change: {v.proposed_change_name}",
        pr_body=f"{v.evidence}\n\nProposed via queue-triage from brief `{v.brief_id}`.",
    )
    if stamped is not None:
        entry = {**entry, "stamped": stamped}
    return entry


def _preview_file_decision(v: Verdict, base: dict, question: str) -> dict:
    """The planned `file-decision` entry for `question`: the exact
    `awaiting-decision` stamp and full `pending_decision_envelope()`
    `_apply_needs_decision()` would file, without writing either. Shared by
    the `needs-decision` preview and `needs-update`'s judgment branch, so the
    two preview the same envelope the one apply path actually files.
    """
    repo = v.repo if v.repo and v.repo != NO_REPO_KEY else None
    decision_id = decisions.decision_identity(
        source="queue-triage",
        repo=repo or NO_REPO_KEY,
        subject=v.brief_id,
        question=question,
    )
    envelope = decisions.pending_decision_envelope(
        decision_id=decision_id,
        question=question,
        options=list(_NEEDS_DECISION_OPTIONS),
        source="queue-triage",
        repo=repo,
        subject=v.brief_id,
        brief=v.brief_id,
    )
    return {
        **base,
        "action": "file-decision",
        "status": "planned",
        "note": v.evidence,
        "planned_stamp": {"awaiting-decision": decision_id},
        "planned_envelope": envelope,
    }


def _preview_verdict(
    v: Verdict, run_date: str, repos_root: str | Path | None = None
) -> dict:
    """The no-`--confirm` preview of one non-`keep` verdict's apply action.

    Never claims, closes, stamps, or files anything -- every field here is
    derived purely from `v` (plus `run_date` for the two frontmatter-
    stamping verdict types, and the brief's live focus text for a
    `work-directly`/`needs-update` correction, mirroring
    `_apply_work_directly`'s own stamp) so
    a caller can preview a run's effects before committing to it, per spec's
    "Apply step never closes a brief without an approved verdict"
    requirement. `fold-into-change`/`propose-change` preview their planned
    branch, target change, and PR title -- those fields are fully determined
    by the verdict alone, without running either apply action. A repo-less
    (`NO_REPO_KEY`) group's `propose-change` additionally previews the
    `repo:` stamp `_apply_propose_change()` would make, as
    `planned_stamp: {"repo": ...}`. `work-directly`
    previews its planned
    frontmatter stamp (or the same downgrade-to-keep `_apply_work_directly`
    would make), adding `planned_rewrite` when the verdict also carries a
    `refuted_span` still mechanically rewritable against the brief's live
    focus, or previewing the whole-focus `planned-downgrade-to-keep` instead
    when that rewrite would empty the focus -- a verdict with no usable span,
    and a brief that no longer resolves, keep the plain stamp entry;
    `needs-decision` previews the `awaiting-decision` stamp and
    the full `pending_decision_envelope()` `decisions.ask()` would file. A
    `needs-update` carrying `refuted_span`/`judgment_reason` previews whichever
    of `_apply_needs_update()`'s branches it would take -- the planned focus
    rewrite, or the decision it would file instead -- reading the brief's live
    focus text (the same check apply makes) but writing nothing; a brief that
    is no longer in `queue/` or `picked/` previews the same not-found error
    apply exits with, rather than a branch it could never take; the
    evidence-only shape keeps the generic preview below.
    """
    base = {
        "brief_id": v.brief_id,
        "verdict": v.verdict,
        "duplicate_of": v.duplicate_of,
        "confirm": False,
        "path": None,
        "error": None,
    }

    uncovered = _uncovered_failures(v)
    if uncovered:
        return {
            **base,
            "action": "keep",
            "status": "planned-downgrade-to-keep",
            "note": "stale-close lacks failure coverage for: " + "; ".join(uncovered),
        }

    if v.verdict in ("fold-into-change", "propose-change"):
        if v.verdict == "propose-change" and _propose_change_over_cap(v, repos_root):
            return {
                **base,
                "action": "append-triage-note",
                "status": "planned-downgrade-to-keep",
                "note": _propose_change_wip_cap_note(v, repos_root),
            }
        entry = {
            **base,
            "action": "open-pull-request",
            "status": "planned",
            "note": v.evidence,
            "planned_branch": _planned_fold_propose_branch(v),
            "planned_target_change": _planned_fold_propose_target(v),
            "planned_pr_title": _planned_fold_propose_pr_title(v),
        }
        if v.verdict == "propose-change" and v.repo == NO_REPO_KEY:
            repo = _effective_repo(v)
            if repo:
                entry["planned_stamp"] = {"repo": repo}
        return entry

    if v.verdict == "work-directly":
        if not _work_directly_accepted(v):
            return {
                **base,
                "action": "noop",
                "status": "planned-downgrade-to-keep",
                "note": _work_directly_downgrade_note(v).replace(
                    "downgraded to keep", "will be downgraded to keep"
                ),
            }
        entry = {
            **base,
            "action": "stamp-frontmatter",
            "status": "planned",
            "note": v.evidence,
            "planned_stamp": {
                "seeded-from": f"triage:{run_date}:direct",
                "recommended-route": "F",
            },
        }
        path = _resolve_brief_path(v.brief_id)
        if path is None or not _needs_update_is_mechanical(v, _brief_focus(path)):
            return entry
        if not _needs_update_rewritten_focus(v, _brief_focus(path)).strip():
            return {
                **base,
                "action": "noop",
                "status": "planned-downgrade-to-keep",
                "note": _work_directly_whole_focus_note(v),
            }
        entry["planned_rewrite"] = {
            "removed": v.refuted_span,
            "replacement": v.corrected_span or "",
        }
        return entry

    if v.verdict == "needs-decision":
        question = (v.question or "").strip()
        if not question:
            return {
                **base,
                "action": "file-decision",
                "status": "error",
                "note": v.evidence,
                "error": "verdict has no question to file a decision for",
            }
        return _preview_file_decision(v, base, question)

    if v.verdict == "needs-update" and (v.judgment_reason or v.refuted_span):
        path = _resolve_brief_path(v.brief_id)
        if path is None:
            return {
                **base,
                "action": "append-triage-note",
                "status": "error",
                "note": v.evidence,
                "error": "brief not found in queue/ or picked/",
            }
        focus = _brief_focus(path)
        if _needs_update_is_mechanical(v, focus):
            if _needs_update_rewritten_focus(v, focus).strip():
                return {
                    **base,
                    "action": "mechanical-rewrite",
                    "status": "planned",
                    "note": v.evidence,
                    "planned_rewrite": {
                        "removed": v.refuted_span,
                        "replacement": v.corrected_span or "",
                    },
                }
            question = _needs_update_empty_focus_question(v)
        else:
            question = _needs_update_judgment_question(v)
        return {
            **_preview_file_decision(v, base, question),
            "routed_to": "needs-decision",
        }

    action = (
        "claim+done"
        if v.verdict in ("stale-close", "duplicate-of")
        else "append-triage-note"
    )
    return {**base, "action": action, "status": "planned", "note": v.evidence}


def apply_verdicts(
    verdicts: list[Verdict],
    *,
    confirm: bool,
    agent: str = "claude",
    repos_root: str | Path | None = None,
) -> list[dict]:
    """Execute (or, when `confirm` is false, only preview) each non-`keep` verdict.

    Callers are expected to have already run this batch through
    `resolve_duplicate_targets()` -- this function acts on whatever `verdict`
    each `Verdict` carries, it does not re-check dangling `duplicate-of`
    targets itself. Per spec: `stale-close` and `duplicate-of` close the
    brief via `claim()` + `done(..., note=evidence)`; `needs-update` rewrites
    the brief's `focus:` around the evaluator's refuted span and re-evaluates
    the corrected brief, files a decision when the correction needs a human
    call (or the span no longer matches the live brief), or -- carrying
    neither field -- appends an in-place `## Triage <run-date>` body section,
    never closing the brief in any of the three (`_apply_needs_update`);
    `work-directly` stamps `seeded-from`/`recommended-route` frontmatter in
    place, or downgrades to a no-op `keep` when the evidence lacks a
    reproduction reference (`_apply_work_directly`); `needs-decision` files a
    pending decision via `decisions.ask()` and leaves the brief queued
    (`_apply_needs_decision`); `fold-into-change` creates a worktree, edits
    the target change's `proposal.md`/`tasks.md`, validates, and opens a pull
    request before closing the brief (`_apply_fold_into_change`);
    `propose-change` creates a worktree, runs `openspec new change`, spawns
    an agent to author the new change's `proposal.md`/`design.md`/`specs/`/
    `tasks.md`, validates, and opens a pull request before closing the brief
    (`_apply_propose_change`, using `agent` as the evaluator harness/model
    hint per `spawnlib.spawn_agent()`'s `prefer` parameter). `keep` appends
    an in-place `## Triage <run-date>` note recording the streak
    (`_apply_keep`) rather than being a no-op -- it never claims or closes
    the brief.

    When `confirm` is false, nothing is executed and nothing is written to
    the queue or any repo -- every other non-`keep` verdict is instead
    logged via `_preview_verdict()`: `fold-into-change`/`propose-change`
    preview their planned branch, target change, and PR title;
    `work-directly`/`needs-decision` preview their planned frontmatter
    stamp (and, for `needs-decision`, the pending-decision envelope) --
    so a caller can preview a run's effects before committing to it.

    Returns one action-log dict per verdict, in the same order as `verdicts`,
    never dropping any -- `apply`'s `--json`/human output (4.3) renders this
    list directly.
    """
    run_date = datetime.date.today().isoformat()
    log: list[dict] = []
    for v in verdicts:
        if v.verdict == "keep":
            if confirm:
                log.append(_apply_keep(v, run_date))
            else:
                log.append(
                    {
                        "brief_id": v.brief_id,
                        "verdict": v.verdict,
                        "duplicate_of": v.duplicate_of,
                        "action": "append-triage-note",
                        "confirm": confirm,
                        "status": "planned",
                        "path": None,
                        "note": v.evidence,
                        "blocked_on": v.blocked_on,
                        "error": None,
                    }
                )
            continue

        if not confirm:
            log.append(
                {
                    **_preview_verdict(v, run_date, repos_root=repos_root),
                    "confirm": confirm,
                }
            )
            continue

        if v.verdict in ("stale-close", "duplicate-of"):
            action = "claim+done"
        elif v.verdict == "work-directly":
            action = "stamp-frontmatter"
        elif v.verdict == "needs-decision":
            action = "file-decision"
        elif v.verdict in ("fold-into-change", "propose-change"):
            action = "open-pull-request"
        else:
            action = "append-triage-note"

        if action == "claim+done":
            log.append(_apply_close(v))
        elif action == "stamp-frontmatter":
            log.append(_apply_work_directly(v, run_date))
        elif action == "file-decision":
            log.append(_apply_needs_decision(v))
        elif action == "open-pull-request":
            if v.verdict == "fold-into-change":
                log.append(_apply_fold_into_change(v, repos_root=repos_root))
            elif _propose_change_over_cap(v, repos_root):
                log.append(
                    _apply_propose_change_wip_cap_downgrade(
                        v, run_date, repos_root=repos_root
                    )
                )
            else:
                log.append(_apply_propose_change(v, agent=agent, repos_root=repos_root))
        else:
            log.append(
                _apply_needs_update(v, run_date, agent=agent, repos_root=repos_root)
            )
    return log


def write_verdict_file(verdicts: list[Verdict], out_dir: str | Path) -> Path:
    """Serialize `verdicts` to `<out_dir>/verdict.json`, the sole input the `apply` step may act on.

    Per spec's "Apply step never closes a brief without an approved verdict" requirement,
    every verdict here -- including `parse_verdicts()`'s fail-open `keep` fallbacks -- is
    written as-is and in order, so this file is a complete, machine-applyable record of the
    run with nothing silently dropped. Lives outside any target repo (default
    `worktrail_home()/triage/<run-id>/`, per design.md); `out_dir` itself is the
    caller's concern (3.2's CLI), not this function's.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "verdict.json"
    path.write_text(
        json.dumps([asdict(v) for v in verdicts], indent=2) + "\n", encoding="utf-8"
    )
    return path


def compute_run_summary(
    verdicts: list[Verdict], *, repos_inferred: int = 0
) -> dict[str, Any]:
    """Verdict-type counts plus 2.4's/4.1's derived counts, computed once for reuse.

    `write_report()` and `cmd_evaluate()`'s `--json`/human summary line both call
    this on the same `verdicts` list, so the Markdown report and the JSON-facing
    output can never drift apart for a given run -- matching the spec's existing
    "report counts match the JSON file's contents exactly" scenario, extended to
    these new counts.

    `pull_requests_opened` counts `fold-into-change`/`propose-change` verdicts --
    the two verdict types whose apply actions (3.1, 3.2) open a pull request --
    so it is a preview of PRs this run's verdicts *will* open once applied, not
    a record of PRs already opened (this function only ever sees pre-apply
    verdicts). A `propose-change` verdict `apply_wip_cap_preview()` flagged
    `held_by_wip_cap` is excluded from this count: 3.6 downgrades it to `keep`
    at apply time, so it will not open a PR, and counting it here would
    contradict the `held_by_wip_cap` figure reported for the same brief.
    `held_by_wip_cap` is `{repo: count}` of `propose-change` verdicts whose
    `held_by_wip_cap` field `apply_wip_cap_preview()` set true, per repo --
    repos with a zero count are omitted rather than zero-filled, since the set
    of repos in a run is dynamic (unlike the fixed `VALID_VERDICT_TYPES` set).

    `escalations.by_reason`/`by_verdict` (4.1(e)) count only verdicts
    `escalate()` actually rewrote (`v.escalation` is not `None`): `by_reason` by
    the triggering reason (`"keep-limit"`/`"queue-age"`), `by_verdict` by the
    verdict the matrix rewrote it to. `repos_inferred` (4.1(e)) is passed
    through as-is from the caller's `inventory()` pre-pass count -- it has no
    verdict-level signal of its own to derive from here.
    """
    counts: dict[str, int] = {}
    held_by_wip_cap: dict[str, int] = {}
    escalations_by_reason: dict[str, int] = {}
    escalations_by_verdict: dict[str, int] = {}
    pull_requests_opened = 0
    for v in verdicts:
        counts[v.verdict] = counts.get(v.verdict, 0) + 1
        if v.held_by_wip_cap and v.repo:
            held_by_wip_cap[v.repo] = held_by_wip_cap.get(v.repo, 0) + 1
        if v.verdict in ("fold-into-change", "propose-change") and not (
            v.verdict == "propose-change" and v.held_by_wip_cap
        ):
            pull_requests_opened += 1
        if v.escalation:
            escalations_by_reason[v.escalation] = (
                escalations_by_reason.get(v.escalation, 0) + 1
            )
            escalations_by_verdict[v.verdict] = (
                escalations_by_verdict.get(v.verdict, 0) + 1
            )
    return {
        "verdict_counts": counts,
        "pull_requests_opened": pull_requests_opened,
        "held_by_wip_cap": held_by_wip_cap,
        "escalations": {
            "by_reason": escalations_by_reason,
            "by_verdict": escalations_by_verdict,
        },
        "repos_inferred": repos_inferred,
    }


def write_report(
    verdicts: list[Verdict],
    skipped: list[Path],
    out_dir: str | Path,
    *,
    repos_inferred: int = 0,
) -> Path:
    """Render a human-readable Markdown summary of the run to `<out_dir>/report.md`.

    Per spec's "Verdict file and human-readable report" requirement: briefs evaluated,
    briefs skipped via dedup, verdict counts by type, and the full per-brief verdict list
    with evidence. Counts are computed directly from `verdicts` (via `compute_run_summary()`)
    so they can never drift from `write_verdict_file()`'s JSON contents for the same run, per
    the spec scenario that the report's verdict counts must match the JSON file's contents
    exactly -- 2.4 extends this to the four new verdict types (zero-filled the same as every
    other type) plus `pull_requests_opened` and per-repo `held_by_wip_cap` counts; 4.1(e)
    further adds `## Repos inferred`/`## Escalations` sections and an escalation column
    on the per-brief table.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "report.md"

    summary = compute_run_summary(verdicts, repos_inferred=repos_inferred)
    counts = summary["verdict_counts"]
    escalations = summary["escalations"]

    lines: list[str] = [
        "# Queue triage report",
        "",
        f"Briefs evaluated: {len(verdicts)}",
        f"Briefs skipped (recently triaged): {len(skipped)}",
        "",
        "## Verdict counts",
        "",
    ]
    for verdict_type in sorted(VALID_VERDICT_TYPES):
        lines.append(f"- {verdict_type}: {counts.get(verdict_type, 0)}")

    lines += ["", "## Skipped via dedup", ""]
    if skipped:
        lines += [f"- {Path(p).stem}" for p in skipped]
    else:
        lines.append("(none)")

    lines += [
        "",
        "## Pull requests opened",
        "",
        f"- pull_requests_opened: {summary['pull_requests_opened']}",
        "",
        "## Held by WIP cap (per repo)",
        "",
    ]
    if summary["held_by_wip_cap"]:
        for repo in sorted(summary["held_by_wip_cap"]):
            lines.append(f"- {repo}: {summary['held_by_wip_cap'][repo]}")
    else:
        lines.append("(none)")

    lines += [
        "",
        "## Repos inferred",
        "",
        f"- repos_inferred: {summary['repos_inferred']}",
        "",
        "## Escalations",
        "",
        "By reason:",
    ]
    if escalations["by_reason"]:
        for reason in sorted(escalations["by_reason"]):
            lines.append(f"- {reason}: {escalations['by_reason'][reason]}")
    else:
        lines.append("(none)")
    lines += ["", "By verdict:"]
    if escalations["by_verdict"]:
        for verdict_type in sorted(escalations["by_verdict"]):
            lines.append(f"- {verdict_type}: {escalations['by_verdict'][verdict_type]}")
    else:
        lines.append("(none)")

    lines += [
        "",
        "## Per-brief verdicts",
        "",
        "| Brief | Verdict | Duplicate of | Confidence | Escalation | Evidence |",
        "|---|---|---|---|---|---|",
    ]
    for v in verdicts:
        evidence = v.evidence.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {v.brief_id} | {v.verdict} | {v.duplicate_of or ''} | "
            f"{v.confidence or ''} | {v.escalation or ''} | {evidence} |"
        )
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _worktrail_repo_root() -> Path:
    """This checkout's repo root, for `evaluate_group()`'s repo-less-group `cwd`.

    File-relative resolution, mirroring `drain.default_work_queue_py()`: AGENTS.md
    guarantees the editable install always points at the canonical worktrail
    checkout (never a task worktree), so walking up from `__file__` reliably
    lands on the real repo root without a separate lookup.
    """
    return Path(__file__).resolve().parents[3]


def _default_out_dir() -> Path:
    """`worktrail_home()/triage/<run-id>/`, per design.md -- run output lives
    beside `worktrail_home()/runs`."""
    run_id = f"triage-{time.strftime('%Y%m%d-%H%M%S')}"
    return worktrail_home() / "triage" / run_id


def cmd_evaluate(args: argparse.Namespace) -> int:
    """`evaluate` subcommand: wires `inventory()` -> `evaluate_briefs()` per group -> write.

    `--queue-dir` is applied as a temporary `WORK_QUEUE_DIR` override (restored in
    a `finally`, matching `create_handoff.create()`'s pattern) since `inventory()`
    reaches `queue_dir()` with no override parameter of its own. `--repos-root`
    (default `~/projects`) is threaded to `inventory()`'s repo-inference/decision
    pre-pass and to `evaluate_briefs()`'s escalation matrix alike.

    Per 4.1(d), each group is evaluated via `evaluate_briefs()` (design D9)
    rather than this function hand-wiring `evaluate_group`/`parse_verdicts`/
    `apply_wip_cap_preview` itself. `inventory()`'s `escalate_without_evaluator`
    briefs (due, `NO_REPO_KEY` briefs with no evaluator group to spawn) are
    verdicted directly via the escalation matrix (`escalate()`), never spawning
    an evaluator for a brief that can only ever resolve to `needs-decision`.

    `--exclude-repo NAME` (repeatable) is forwarded to `inventory()` so the
    drain's pre-pass can scope the evaluation to repos that are not excluded
    from unattended draining, without re-implementing the grouping here.
    """
    repos_root = args.repos_root or str(Path.home() / "projects")
    previous_queue_dir = os.environ.get("WORK_QUEUE_DIR")
    if args.queue_dir:
        os.environ["WORK_QUEUE_DIR"] = str(args.queue_dir)
    try:
        groups, skipped, escalate_without_evaluator, inferred, _unresolvable = (
            inventory(
                args.skip_if_triaged_within_days,
                repos_root,
                exclude_repos=args.exclude_repo or [],
            )
        )
    finally:
        if args.queue_dir:
            if previous_queue_dir is None:
                os.environ.pop("WORK_QUEUE_DIR", None)
            else:
                os.environ["WORK_QUEUE_DIR"] = previous_queue_dir

    out_dir = Path(args.out_dir) if args.out_dir else _default_out_dir()
    repos_root = args.repos_root or str(Path.home() / "projects")

    verdicts: list[Verdict] = []
    groups_unevaluated = 0
    for repo, briefs in groups.items():
        if repo == NO_REPO_KEY:
            cwd = _worktrail_repo_root()
        else:
            resolved = _resolve_repo_dir(repo, repos_root)
            if resolved is None:
                groups_unevaluated += 1
                logger.warning(
                    "group not evaluated: repo %r did not resolve to a directory "
                    "under repos_root %r",
                    repo,
                    repos_root,
                )
                continue
            cwd = resolved
        try:
            verdicts.extend(
                evaluate_briefs(
                    repo,
                    briefs,
                    agent=args.agent,
                    cwd=cwd,
                    repos_root=repos_root,
                )
            )
        except EvaluatorUnavailable as exc:
            # Design D3: fail closed for this group only. Its briefs are omitted
            # from the verdict file entirely (so `apply` can never act on them)
            # while every other group's verdicts are kept.
            groups_unevaluated += 1
            logger.warning("group not evaluated: %s", exc)

    for path in escalate_without_evaluator:
        seed = Verdict(
            brief_id=path.stem,
            verdict="keep",
            duplicate_of=None,
            evidence=(
                "brief is due for escalation with no target repo -- verdicted "
                "via the escalation matrix without spawning an evaluator"
            ),
        )
        escalated = escalate(seed, path, NO_REPO_KEY, [])
        verdicts.extend(apply_wip_cap_preview(NO_REPO_KEY, [escalated]))

    verdict_path = write_verdict_file(verdicts, out_dir)
    report_path = write_report(verdicts, skipped, out_dir, repos_inferred=len(inferred))

    summary = compute_run_summary(verdicts, repos_inferred=len(inferred))
    counts = summary["verdict_counts"]

    if args.as_json:
        print(
            json.dumps(
                {
                    "groups_evaluated": len(groups) - groups_unevaluated,
                    "groups_unevaluated": groups_unevaluated,
                    "briefs_skipped": len(skipped),
                    "verdict_counts": counts,
                    "pull_requests_opened": summary["pull_requests_opened"],
                    "held_by_wip_cap": summary["held_by_wip_cap"],
                    "escalations": summary["escalations"],
                    "repos_inferred": summary["repos_inferred"],
                    "verdict_file": str(verdict_path),
                    "report_file": str(report_path),
                },
                indent=2,
            )
        )
    else:
        counts_str = ", ".join(
            f"{vtype}={counts.get(vtype, 0)}" for vtype in sorted(VALID_VERDICT_TYPES)
        )
        print(f"report: {report_path}")
        print(
            f"groups evaluated: {len(groups) - groups_unevaluated}, "
            f"groups unevaluated: {groups_unevaluated}, "
            f"briefs skipped: {len(skipped)}, "
            f"verdicts: {counts_str}"
        )
        print(
            f"pull requests opened: {summary['pull_requests_opened']}, "
            f"held by WIP cap: {summary['held_by_wip_cap']}"
        )
        print(
            f"repos inferred: {summary['repos_inferred']}, "
            f"escalations: {summary['escalations']}"
        )
    return 1 if groups_unevaluated else 0


def cmd_apply(args: argparse.Namespace) -> int:
    """`apply` subcommand: loads a verdict file, runs 4.1 -> 4.2, prints the action log.

    The verdict file is `evaluate`'s `write_verdict_file()` output (a JSON list of
    `Verdict`-shaped objects) -- this is the only input `apply` may act on, per spec's
    "Apply step never closes a brief without an approved verdict" requirement. Every
    verdict is run through `resolve_duplicate_targets()` before `apply_verdicts()` so a
    dangling `duplicate-of` in the file can never be acted on, regardless of `--confirm`.
    `--agent` is only consulted for `propose-change`, whose apply action spawns an
    agent to author the new change (`_apply_propose_change`).
    """
    raw = Path(args.verdict_file).read_text(encoding="utf-8")
    verdicts = [Verdict(**entry) for entry in json.loads(raw)]

    repos_root = args.repos_root or str(Path.home() / "projects")

    resolved = resolve_duplicate_targets(verdicts)
    action_log = apply_verdicts(
        resolved, confirm=args.confirm, agent=args.agent, repos_root=repos_root
    )

    if args.as_json:
        print(json.dumps(action_log, indent=2))
    else:
        for entry in action_log:
            dup = f" -> {entry['duplicate_of']}" if entry.get("duplicate_of") else ""
            error = f" ({entry['error']})" if entry.get("error") else ""
            print(
                f"{entry['brief_id']}{dup}: {entry['verdict']} [{entry['action']}] "
                f"{entry['status']}{error}"
            )
            if entry.get("planned_branch"):
                print(f"    branch: {entry['planned_branch']}")
            if entry.get("planned_target_change"):
                print(f"    target change: {entry['planned_target_change']}")
            if entry.get("planned_pr_title"):
                print(f"    PR title: {entry['planned_pr_title']}")
            if entry.get("planned_stamp"):
                print(f"    stamp: {json.dumps(entry['planned_stamp'])}")
            if entry.get("planned_envelope"):
                print(f"    envelope: {json.dumps(entry['planned_envelope'])}")
        executed = sum(1 for e in action_log if e["status"] == "executed")
        planned = sum(1 for e in action_log if e["status"] == "planned")
        errors = sum(1 for e in action_log if e["status"] == "error")
        noop = sum(1 for e in action_log if e["status"] == "noop")
        not_yet_implemented = sum(
            1 for e in action_log if e["status"] == "not-yet-implemented"
        )
        print(
            f"executed: {executed}, planned: {planned}, errors: {errors}, "
            f"noop: {noop}, not-yet-implemented: {not_yet_implemented}"
        )
    return 1 if any(e["status"] == "error" for e in action_log) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repo-scoped dedup/staleness triage of the work queue. "
        "Recommended cadence: monthly, or pre-drain weekly -- not "
        "nightly (~1M tokens per full run over a non-trivial queue)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    from ..orchestrator.spawnlib import SUPPORTED_AGENTS

    evaluate_parser = subparsers.add_parser(
        "evaluate",
        help="evaluate every repo group and write a verdict file + report",
    )
    evaluate_parser.add_argument(
        "--skip-if-triaged-within-days",
        type=int,
        default=25,
        dest="skip_if_triaged_within_days",
        help="dedup window: briefs with a recent '## Triage' section are skipped (default 25)",
    )
    evaluate_parser.add_argument(
        "--agent",
        default="claude",
        choices=sorted(SUPPORTED_AGENTS),
        help="evaluator agent to spawn per repo group (default claude)",
    )
    evaluate_parser.add_argument(
        "--out-dir",
        default=None,
        help="where to write verdict.json + report.md (default ~/.worktrail/triage/<run-id>/)",
    )
    evaluate_parser.add_argument(
        "--queue-dir",
        default=None,
        help="WORK_QUEUE_DIR override for this run",
    )
    evaluate_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="print the run summary as JSON on exit",
    )
    evaluate_parser.add_argument(
        "--repos-root",
        default=None,
        dest="repos_root",
        help="directory of sibling repo checkouts consulted by repo inference, "
        "decision consumption, the escalation matrix, and a repo-less group's "
        "known-repo list for propose-change (default ~/projects)",
    )
    evaluate_parser.add_argument(
        "--exclude-repo",
        action="append",
        default=None,
        dest="exclude_repo",
        metavar="NAME",
        help="repo name to drop from the evaluation set entirely (repeatable; "
        "the drain passes routing.drain.exclude_repos here so an excluded repo "
        "is never evaluated)",
    )

    apply_parser = subparsers.add_parser(
        "apply",
        help="apply a verdict file's verdicts (or preview them without --confirm)",
    )
    apply_parser.add_argument(
        "--verdict-file",
        required=True,
        dest="verdict_file",
        help="path to an evaluate-produced verdict.json",
    )
    apply_parser.add_argument(
        "--confirm",
        action="store_true",
        help="execute the actions; without this, only log what would happen",
    )
    apply_parser.add_argument(
        "--agent",
        default="claude",
        choices=sorted(SUPPORTED_AGENTS),
        help="agent to spawn to author a propose-change verdict's new change (default claude)",
    )
    apply_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="print the action log as JSON on exit",
    )
    apply_parser.add_argument(
        "--repos-root",
        default=None,
        dest="repos_root",
        help="directory of sibling repo checkouts to resolve a bare `repo` "
        "name against (default ~/projects)",
    )

    args = parser.parse_args(argv)
    if args.command == "evaluate":
        return cmd_evaluate(args)
    if args.command == "apply":
        return cmd_apply(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
