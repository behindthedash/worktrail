#!/usr/bin/env python3.14
"""
Work-queue lifecycle owner -- the single, atomic implementation of claiming and
releasing handoff briefs, shared by every consumer (the `handoff` skill's Consume
workflow, the `go` front door, and the `sdd-workflow` conductor's handoff-seed
mode) so the move never diverges.

Queue layout (two folders, agent-agnostic, outside ~/.claude):

    $WORK_QUEUE_DIR/        (default: ~/work-queue)
      queue/               briefs waiting to be picked up
      picked/              claimed briefs (in-flight AND completed, distinguished
                           by the frontmatter `status:` field -- there is no
                           separate done/ folder)

Why this script exists
----------------------
Discovery is `ls queue/`. Moving a brief OUT of queue/ is the entire mechanism
that hides it from the next agent. A POSIX rename within one filesystem is atomic,
so `claim` uses it as the arbiter: exactly one racing agent wins the rename; the
loser gets a "already claimed" signal and re-lists. This makes the claim
independent of WHO picks it up.

CLI (all subcommands accept --json):

  queue.py list                         list queue/ newest-first (filename + focus + blocked)
  queue.py resolve  IDENTIFIER          match IDENTIFIER -> match|none|ambiguous
  queue.py claim    IDENTIFIER [--by L] atomic queue/ -> picked/, stamp status,
                                        print picked path; nonzero on none/ambiguous/taken
  queue.py claim-batch PRIMARY [ID...]  claim a primary brief plus related companions
                                        in one batch (per-brief atomic; see below)
  queue.py done     IDENTIFIER [--by L] stamp status: done in picked/ (file stays)
                    [--force]           Route-C briefs require --planning-only or
                                        --implementation-complete; a --note claiming
                                        re-verification with no shown re-run output
                                        is rejected, and closing a consolidation-batch
                                        brief with no per-sub-item evidence is rejected
                                        (see "Closure evidence gate"). --implementation-
                                        complete with no --run also requires --note to
                                        cite a landed PR or a pre-existing-collision
                                        closure; --run <path> verifies a run record
                                        reached a PR-owning finish() state instead (see
                                        "Implementation closure evidence gate"). --by,
                                        when given, is compared against the brief's
                                        claimed-by (see "Ownership check on done/release"
                                        below); --force overrides a mismatch.
  queue.py release  IDENTIFIER [--by L] move picked/ -> queue/ (abandoned claim)
                    [--force]           same --by/--force ownership check as done
  queue.py unblock  IDENTIFIER          clear the brief's `blocked-on:` external
                                        blocker (no-op when it has none)

Exit codes for `claim`/`claim-batch`: 0 ok, 2 none, 3 ambiguous, 4 already-claimed,
5 io-error, 6 write-verification-failed (keyed off the primary for `claim-batch`).

Write verification
-------------------
Every mutation that leaves a file on disk (`claim`, `done`, `release`, `link`,
`unblock`) re-reads the file it just wrote and validates it
(`brief_frontmatter.validate_brief`: a
`---`-fenced block that parses as YAML to a mapping with non-empty `id`/`status`
fields) before reporting success. A validation failure restores the file's
pre-mutation content (and, for `claim`/`release`, undoes the queue/picked move) and
returns `{"status": "write-verification-failed", "error": "<reason>"}` instead of a
false "claimed"/"done"/"released"/"linked"/"unblocked". This exists because a write
path that merely returns success without checking its own output can silently
leave a broken brief behind -- `list`, the dashboard, and `/go`'s picker would
all have to cope with it downstream instead of the write itself catching it.

Closure evidence gate (done --note)
------------------------------------
`done()` rejects a `--note` that asserts a re-verification result ("disproven",
"re-verified", "no longer flags", ...) but shows no actual re-run output
(`{"status": "unverified_reverification_claim"}`, no mutation) -- see
`_reverification_claim_missing_evidence`. This closes the gap where a closure
claim like "disproven -- corrected detector no longer flags this file" was
accepted on prose alone; re-executing the cited detector later showed it still
flagged the file (brief
20260817-101013-datalena-release-notes-consolidate-yml-missing-docs-skip-gate).

Implementation closure evidence gate (done --implementation-complete)
------------------------------------------------------------------------
`done(implementation_complete=True)` refuses to close on prose alone. With `--run
<path>`, the named run record must have reached one of run_record.py's three
PR-owning `finish()` states (`completed_and_merged`/`completed_pr_open`/
`completed_awaiting_human_approval`) with a recorded `pull_request`
(`{"status": "implementation_run_not_verified"}`, no mutation, otherwise) -- see
`_run_record_implementation_evidence_missing`. Without `--run`, `--note` must
instead cite a landed PR (a `github.com/.../pull/N` URL or `PR #N`) or use the
established pre-existing-collision closure sentinel
(`spec-collision-check.md`'s Route C/D auto-close path)
(`{"status": "unverified_implementation_closure"}` otherwise) -- see
`_implementation_completion_missing_evidence`. This closes the gap where brief
20260825-205045-worktrail-skill-dispatch-should-strip was closed
`--implementation-complete` on a note that named neither, while its referenced
worktree still held uncommitted changes and no PR was ever opened.

Ownership check on done/release
--------------------------------
`done()`/`release()` accept the same optional `by` identity `claim()` does. Unlike
`claim()` (which only reports `same_owner` for the caller to interpret -- a redundant
reclaim is harmless), `done`/`release` actively refuse to proceed
(`{"status": "ownership-mismatch"}`) when `by` is supplied and differs from the
brief's stamped `claimed-by` -- `--force` overrides. Omitting `--by` (today's every
caller) is unaffected: the check only engages when an identity is actually given to
compare, matching Route H's "no behavior change for unqualified callers" constraint.
This closes the tool-layer gap where a prose "investigate only, don't mutate the
queue" instruction to an Agent-tool fork was the *only* thing stopping that fork's
Bash access from calling `done`/`release` on a brief someone else's dispatch still
owns (see `../worktrail-go/references/subagent-prompts.md`'s fork-Bash-access
warning).

`done()` also rejects closing a *consolidation-batch* brief (one carrying a
`## Consolidated from` section -- see `consolidate_cluster.py`) with a --note
that does not name every listed sub-item alongside shown evidence
(`{"status": "unverified_consolidation_closure"}`, no mutation) -- see
`_consolidation_closure_missing_evidence`. `execute_consolidation()` already
stamps each sub-item `done` at batch-*authoring* time (before any of the
described work exists to cite), so this gate applies instead at the point the
batch *itself* is closed, when real evidence can exist. An audit of live
consolidation batches (docs/specs/research/2026-08-21--consolidation-batch-closure-verification-audit.md,
datalena PR #2450) found 4 of 12 sampled sub-items across 2 batches were never
actually shipped despite their `done` stamp, and a 5th shipped only via
unrelated work 5.5 weeks later -- all closed on the consolidating session's own
unverified prose summary.

Batch consumption (claim-batch)
-------------------------------
`claim-batch` folds related briefs into one working session without weakening the
atomicity story: the primary and every companion are each claimed through the same
single-brief rename arbiter, so a racing agent can still win any individual brief.
A companion that loses the race (or doesn't resolve) is reported per-item and never
aborts the batch; only a failed PRIMARY claim aborts (companions stay untouched).
Grouping stays visible in the files themselves: each claimed companion is stamped
`batch-primary: <primary-stem>` and the primary records `batch:` with the companion
stems actually claimed. `done` and `release` remain strictly per-brief -- batch
execution never blurs individual completion state (`release` also strips a stale
`batch-primary` stamp so a re-queued brief doesn't carry a dead link).

Dependency tracking (blocked-by)
---------------------------------
A brief may declare prerequisites via the optional `blocked-by` frontmatter list:

    blocked-by:
      - 20260604-161500-some-prereq

`list` resolves each ID: a brief is **blocked** when any prerequisite is found in queue/
or in picked/ without `status: done`. If a prerequisite ID is not found anywhere it is
treated as satisfied (lenient -- IDs go stale as briefs are completed and archived).
`claim` succeeds (never hard-blocks) but adds a `warnings` list to the response so the
consuming skill can surface the unresolved dependencies to the agent.

External blockers (blocked-on)
------------------------------
A brief may also name a blocker that is not a queue brief at all -- a dependency
in another repo, an upstream PR that must land, an out-of-band operator action --
in the optional scalar field:

    blocked-on: upstream datalena release must land

`list` reports such a brief `blocked: True` with the stripped text in
`blocked_on`, but nothing in the queue can ever satisfy it: it stays out of
automatic selection until an explicit `unblock` clears the field. `claim` still
succeeds (never hard-blocks) and warns, exactly like an unresolved `blocked-by`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any

import yaml

from ..shared.brief_frontmatter import (
    _find_frontmatter_block,
    read_frontmatter,
    serialize_frontmatter,
    validate_brief,
)
from ..taskformats import resolve as _taskformats

try:
    from ..conductor import compile as _compile
    from ..conductor import runplan as _runplan
except ImportError:  # pragma: no cover - defensive degradation for partial installs
    _compile = None
    _runplan = None

_FM_RE = re.compile(r"^---\r?\n(.*?)\n---\r?\n", re.DOTALL)

# Phrases in a closure --note that assert a claim was mechanically re-verified
# ("disproven", "re-verified", "no longer flags", ...) rather than merely
# described ("duplicate of X", "out of scope") -- the latter carry no
# re-verification claim and are unaffected by `_reverification_claim_missing_evidence`.
#
# A cue inside a negation asserts the OPPOSITE of a re-verification result, so it
# must not count. queue_triage hands the evaluator's raw evidence prose to
# `done(..., note=...)`, and that prose reports a *refuted* premise as
# "Not already fixed: <command> is empty" -- reading that as a claim rolled the
# brief back to `queue/` after its PR had already merged (brief 20261002-221651,
# observed live 2026-10-02 on brief 20261002-203443). One fixed-width lookbehind
# per negation word: `re` has no variable-width lookbehind.
_REVERIFICATION_CLAIM_RE = re.compile(
    r"(?<!\bnot )(?<!\bnever )(?<!\bno )"
    r"\b(disproven|re-?verified|no longer (?:flags?|triggers?|applies)|"
    r"corrected (?:detector|check|script)|already fixed)\b",
    re.IGNORECASE,
)

# What counts as *shown* evidence rather than asserted evidence: a fenced code
# block (the actual re-run transcript) or an explicit command/output label.
_EVIDENCE_MARKER_RE = re.compile(
    r"```|^\s*(?:\$ |command:|output:|detector output:)",
    re.IGNORECASE | re.MULTILINE,
)


def _reverification_claim_missing_evidence(note: str) -> bool:
    """True when `note` asserts a re-verification result (e.g. "disproven",
    "re-verified", "no longer flags") without showing the actual re-run
    output that backs it up.

    A deliberately narrow, code-enforced "show your work" check: it cannot
    judge whether pasted output is honest, only whether something resembling
    a real command transcript accompanies the claim -- mirroring
    `skill_prose_advisory_scan.py`'s mandate-cue heuristic, but as a hard
    `done()` gate rather than an advisory scan. Brief
    20260817-101013-datalena-release-notes-consolidate-yml-missing-docs-skip-gate
    was closed with exactly this claim ("disproven -- corrected detector no
    longer flags this file") and no re-run output; re-executing the cited
    detector afterward showed it still flagged the file.
    """
    if not note:
        return False
    if not _REVERIFICATION_CLAIM_RE.search(note):
        return False
    return not _EVIDENCE_MARKER_RE.search(note)


# A consolidation batch's own body lists its sub-items under this heading,
# separated by a blank line (`_build_consolidated_brief_content` in
# `consolidate_cluster.py`); one `- <member-id>` line per item.
_CONSOLIDATED_FROM_RE = re.compile(
    r"^##\s+Consolidated from\s*$\r?\n+((?:^-\s+.+$\r?\n?)+)", re.MULTILINE
)


def _consolidated_member_ids(body: str) -> list[str]:
    """Member ids listed under a `## Consolidated from` section in `body`, or
    `[]` when the brief carries no such section -- i.e. it is not itself a
    consolidation-batch brief, the overwhelmingly common case for `done()`.
    """
    m = _CONSOLIDATED_FROM_RE.search(body)
    if not m:
        return []
    return [
        line[2:].strip() for line in m.group(1).splitlines() if line.startswith("- ")
    ]


def _consolidation_closure_missing_evidence(body: str, note: str | None) -> list[str]:
    """Member ids from `body`'s `## Consolidated from` section that `note`
    does not evidence. Empty means either `body` is not a consolidation-batch
    brief (nothing to gate) or `note` evidences every listed member.

    A deliberately narrow, code-enforced "show your work" check, mirroring
    `_reverification_claim_missing_evidence`: it cannot judge whether cited
    evidence is honest, only that the closer named each sub-item and pasted
    something resembling a real re-run transcript rather than a bare summary
    sentence. `execute_consolidation()` (`consolidate_cluster.py`) stamps each
    sub-item `done` immediately when the batch is authored -- before the
    described work has usually even been attempted, so gating *that* stamp
    would only teach the closer to paste ignorable evidence. Gating the
    batch's own later `done()` instead means real evidence can exist by the
    time this fires: the work is either done (cite it) or isn't (don't close).
    """
    member_ids = _consolidated_member_ids(body)
    if not member_ids:
        return []
    if not note or not _EVIDENCE_MARKER_RE.search(note):
        return member_ids
    return [member_id for member_id in member_ids if member_id not in note]


# A GitHub PR reference in either shape a closure note plausibly cites it.
_PR_REFERENCE_RE = re.compile(
    r"github\.com/[^/\s]+/[^/\s]+/pull/\d+|\bPR\s*#\d+\b", re.IGNORECASE
)

# spec-collision-check.md's Route C/D auto-close path (worktrail-go/SKILL.md
# Phase 5.5): closes a brief as already covered by separate, prior work, so
# it legitimately has no PR of its own to cite.
_COLLISION_CLOSURE_PREFIX = "Closed as a pre-existing collision with"

# The three PR-owning terminal states a run record's `final_status` must
# land in for `_run_record_implementation_evidence_missing` to accept it
# (run_record.py's own IMPLEMENTATION_COMPLETION_STATES).
_IMPLEMENTATION_TERMINAL_STATES = frozenset(
    {"completed_and_merged", "completed_pr_open", "completed_awaiting_human_approval"}
)


def _implementation_completion_missing_evidence(note: str | None) -> bool:
    """True when an `--implementation-complete` closure with no `--run` given
    also carries no note evidence that anything actually landed.

    A deliberately narrow, code-enforced "show your work" check for the case
    with no run record to verify mechanically, mirroring
    `_reverification_claim_missing_evidence`: brief
    20260825-205045-worktrail-skill-dispatch-should-strip was closed
    `--implementation-complete` with a note naming neither a PR nor a
    collision ("Scrub WORKTRAIL_* ... verified with pytest ..."), while its
    referenced worktree still held uncommitted changes and no PR was ever
    opened. Accepts either a recognizable PR reference or the established
    pre-existing-collision closure sentinel; anything else is unverified.
    """
    if not note:
        return True
    if note.strip().startswith(_COLLISION_CLOSURE_PREFIX):
        return False
    return not _PR_REFERENCE_RE.search(note)


def _run_record_implementation_evidence_missing(run_path: str) -> str | None:
    """`None` when `run_path`'s run record proves PR-owning implementation
    actually landed; otherwise a human-readable reason `done()` refuses the
    closure with.

    Requires a terminal `final_status` in one of the three PR-owning
    completion states plus a recorded `pull_request` URL, then -- best
    effort, only when the record's own `worktree` field still resolves to a
    directory on disk -- checks that worktree has no uncommitted changes
    left behind (the exact shape of the 20260825-205045 false closure: an
    uncommitted implementation the closure note never mentioned). This
    transitively relies on `run_record.py finish()`'s own scope-completeness/
    merge-state/review-thread gates: a run cannot reach one of these three
    states without already having passed them, so this does not re-verify
    CI/merge state itself.
    """
    from ..router.run_record import _load as _load_run_record

    path = Path(run_path)
    if not path.is_file():
        return f"run record {run_path} does not exist"
    try:
        record = _load_run_record(path)
    except OSError as exc:
        return f"could not read run record {run_path}: {exc}"
    final_status = record.get("final_status")
    if record.get("status") != "done" or final_status is None:
        return f"run record {run_path} has no final_status -- it never reached finish()"
    if final_status not in _IMPLEMENTATION_TERMINAL_STATES:
        return (
            f"run record {run_path} finished with '{final_status}', not a "
            "PR-owning completion state"
        )
    if not record.get("pull_request"):
        return f"run record {run_path} carries no pull_request field"
    worktree = record.get("worktree")
    if worktree and Path(worktree).is_dir():
        try:
            import subprocess

            status = subprocess.run(
                ["git", "-C", worktree, "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            status = None
        if status is not None and status.returncode == 0 and status.stdout.strip():
            return f"worktree {worktree} still has uncommitted changes"
    return None


def _target_task_checkbox_out_of_sync(fm: dict[str, Any]) -> bool:
    """True only when a closing brief's `target-task:` is confirmed still
    unticked in its `target-spec:` OpenSpec change's `tasks.md`.

    Best-effort, mirroring dashboard.py's `_pending_openspec_stale` cached-
    RunPlan lookup: the task list is loaded once via the shared `taskformats`
    adapter (never a bespoke `tasks.md` parser), then gated on a RunPlan
    already cached for the change's *current* content fingerprint
    (`conductor.runplan.load_cached`) -- never `compile()`, so this can never
    trigger a fresh model call. Every failure mode (missing fields, missing
    repo/change dir, unreadable tasks.md, unknown task id, or a cache miss)
    degrades to "no signal" (False) rather than blocking closure.
    """
    target_spec = str(fm.get("target-spec") or "").strip()
    target_task = str(fm.get("target-task") or "").strip()
    repo = str(fm.get("repo") or "").strip()
    if not target_spec or not target_task or not repo:
        return False
    if _compile is None or _runplan is None or _taskformats is None:
        return False

    change_dir = Path(repo) / "openspec" / "changes" / target_spec
    if not change_dir.is_dir():
        return False

    try:
        spec_id, tasks = _taskformats.load_spec(change_dir)
    except Exception:  # noqa: BLE001 -- an unreadable tasks.md is no signal, not an error
        return False
    if not tasks:
        return False

    try:
        fp = _runplan.fingerprint(change_dir, tasks)
        plan = _runplan.load_cached(_compile.default_cache_dir(Path(repo)), spec_id, fp)
    except OSError:
        return False
    if plan is None:
        return False

    task = next((t for t in tasks if str(t.get("id")) == target_task), None)
    if task is None:
        return False
    return task.get("status") != "completed"


# --------------------------------------------------------------------------- #
# Location resolution (the one place the path/layout is defined)
# --------------------------------------------------------------------------- #


def base_dir() -> Path:
    """Resolve the work-queue root: $WORK_QUEUE_DIR or ~/work-queue."""
    return Path(os.environ.get("WORK_QUEUE_DIR", "~/work-queue")).expanduser()


def queue_dir() -> Path:
    return base_dir() / "queue"


def picked_dir() -> Path:
    return base_dir() / "picked"


def _agent_label() -> str:
    """Best-effort identity for the claiming agent."""
    return os.environ.get("WORK_QUEUE_AGENT") or f"{socket.gethostname()}:{os.getpid()}"


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Frontmatter helpers (self-contained: no cross-plugin imports)
# --------------------------------------------------------------------------- #


def _read_frontmatter(path: Path) -> dict[str, Any]:
    return read_frontmatter(path)


def _coerce_id_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None]
    if isinstance(val, str) and val:
        return [val]
    return []


def _focus_of(path: Path) -> str:
    """Frontmatter focus, falling back to the first line of the ## Focus body."""
    fm = _read_frontmatter(path)
    if fm.get("focus"):
        return str(fm["focus"])
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^##\s+Focus\s*$\r?\n(.+)$", content, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _has_unterminated_fence(content: str) -> bool:
    """True when `content` opens with a `---` fence but `_FM_RE` still didn't
    match (e.g. the closing fence is missing/malformed) -- as opposed to
    genuinely having no frontmatter at all. Distinguishing these matters: the
    "no frontmatter" case is safe to paper over with a fresh block, but an
    opening fence with no closing one means the file is already corrupt, and
    prepending a fresh (independently well-formed) block on top would demote
    the file's real `id:`/`focus:`/etc. fields to inert body text while
    `validate_brief` -- which only re-parses the new block -- reports success.
    """
    first_line = content.split("\n", 1)[0].rstrip("\r")
    return first_line == "---"


def _yaml_scalar(value: Any) -> str:
    """Render `value` as a single-line YAML scalar, quoting only when needed.

    Interpolating a raw value into `f"{key}: {value}"` is how a brief's whole
    frontmatter block gets silently destroyed: a `focus:` containing `": "`
    makes the block unparsable, `split_frontmatter` leniently degrades it to
    `{}`, and every gating field a scheduler reads (`next-check-after`,
    `blocked-by`, `triage`) then reads as absent -- so a brief explicitly
    deferred to a future date becomes maximally eligible instead. Observed on
    a real queued brief (`20260623-093000-datalena-deferred-dep-upgrades`),
    which `/go auto` picked a fortnight before its `next-check-after`.

    `yaml.safe_dump` decides quoting the same way a parser does, so ordinary
    values (`picked`, a repo path, a URL) stay unquoted and only genuinely
    ambiguous ones gain quotes. A value whose safe rendering would span lines
    falls back to `json.dumps`, which is always a valid single-line
    double-quoted YAML scalar.
    """
    dumped = yaml.safe_dump(
        value, default_flow_style=True, width=10**9, allow_unicode=True
    )
    dumped = dumped.removesuffix("...\n")
    scalar = dumped.strip()
    if "\n" in scalar:
        return json.dumps(value if isinstance(value, str) else str(value))
    return scalar


# Keys whose string values are rendered as a `|-` literal block scalar, matching
# `serialize_frontmatter`'s canonical style so an in-place rewrite of a canonical
# brief stays canonical (`is_canonical_style`) instead of downgrading to quotes.
_LITERAL_FM_KEYS: tuple[str, ...] = ("focus",)


def _fm_field_lines(key: str, value: Any) -> list[str]:
    """Render one `key: value` frontmatter field as its YAML source lines."""
    if key in _LITERAL_FM_KEYS and isinstance(value, str):
        return serialize_frontmatter({key: value}).rstrip("\n").split("\n")
    return [f"{key}: {_yaml_scalar(value)}"]


def _is_fm_continuation(line: str) -> bool:
    """Whether `line` continues the previous key's value (block scalar body,
    block sequence item, or a blank line inside a block scalar) rather than
    starting a new top-level key.

    A zero-indent block-sequence item (`- foo`, dash aligned with the parent
    key, no leading spaces) also continues the previous key: it is PyYAML's
    own default rendering for a list nested under a mapping key
    (`serialize_frontmatter`'s canonical style), and a top-level frontmatter
    key can never itself start with `-`. Without this, splicing a key whose
    existing value used that style left its zero-indent list items behind as
    orphaned top-level lines -- invalid YAML the next parse chokes on.
    """
    if line.startswith(("  ", "\t")) or not line.strip():
        return True
    stripped = line.rstrip("\r\n")
    return stripped == "-" or stripped.startswith("- ")


def _splice_fm_key(
    lines: list[str], key: str, replacement: list[str] | None
) -> tuple[list[str], bool]:
    """Replace (or, with `replacement=None`, remove) the top-level `key` entry
    in a frontmatter block's lines, including every continuation line that
    belongs to its value.

    Replacing only the `key:` line itself is how a `|-` block-scalar `focus`
    got corrupted live (2026-09-04): the indented continuation lines survived,
    and PyYAML silently folded them into the new plain scalar.
    """
    key_re = re.compile(r"^" + re.escape(key) + r"\s*:")
    out: list[str] = []
    found = False
    skipping = False
    for line in lines:
        if skipping:
            if _is_fm_continuation(line):
                continue
            skipping = False
        if key_re.match(line):
            found = True
            skipping = True
            if replacement:
                out.extend(replacement)
            continue
        out.append(line)
    return out, found


def _parses_as_mapping(block: str) -> bool:
    try:
        return isinstance(yaml.safe_load(block), dict)
    except yaml.YAMLError:
        return False


def _parse_fm_block(path: Path, block: str) -> dict[str, Any]:
    """Parse a frontmatter block about to be written; raise instead of letting
    a block *this edit* corrupted reach disk.

    Callers only invoke this when the block parsed before the edit. A block
    that was already unparsable is deliberately still edited surgically (the
    bad line and every other field survive untouched) and left to the
    caller's post-write `validate_brief` -- re-serializing or refusing there
    would either clobber the file or block the one stamp that can still land.
    """
    try:
        parsed = yaml.safe_load(block)
    except yaml.YAMLError as exc:
        raise ValueError(
            f"{path}: edit would leave frontmatter unparsable -- refusing to write: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ValueError(  # noqa: TRY004 -- ValueError is the uniform refuse-to-write contract callers catch
            f"{path}: edit would leave frontmatter as a non-mapping -- refusing to write"
        )
    return parsed


def _set_fm_fields(path: Path, fields: dict[str, str]) -> None:
    """Set/replace simple scalar fields inside the YAML frontmatter block.

    Operates only on the frontmatter region to preserve body formatting and key
    order. A field already present is replaced in place (together with any
    block-scalar continuation lines of its old value); a new field is inserted
    just before the closing `---`. Values are rendered via `_fm_field_lines`.
    When the block parsed before the edit, the result must parse and read
    back every field as requested before the write is allowed to stand (see
    `_parse_fm_block` for why an already-broken block is still edited).
    """
    content = path.read_text(encoding="utf-8")
    m = _FM_RE.match(content)
    if not m:
        if _has_unterminated_fence(content):
            raise ValueError(
                f"{path}: opening '---' fence present but no closing fence found -- "
                "refusing to prepend a new frontmatter block over already-broken content"
            )
        # no frontmatter -> create a minimal block
        lines: list[str] = []
        for k, v in fields.items():
            lines.extend(_fm_field_lines(k, v))
        new_block = "\n".join(lines)
        _check_fm_fields(path, new_block, fields)
        path.write_text("---\n" + new_block + "\n---\n" + content, encoding="utf-8")
        return

    block = m.group(1)
    lines = block.split("\n")
    for k, v in fields.items():
        rendered = _fm_field_lines(k, v)
        lines, found = _splice_fm_key(lines, k, rendered)
        if not found:  # append any not already present
            lines.extend(rendered)
    new_block = "\n".join(lines)
    if _parses_as_mapping(block):
        _check_fm_fields(path, new_block, fields)
    path.write_text(
        content[: m.start(1)] + new_block + content[m.end(1) :], encoding="utf-8"
    )


def _check_fm_fields(path: Path, block: str, fields: dict[str, str]) -> None:
    """Post-render check for `_set_fm_fields`: the block parses, and every field
    just set reads back as the value that was requested."""
    parsed = _parse_fm_block(path, block)
    for k, v in fields.items():
        if not isinstance(v, str):
            continue
        expected = v.strip() if k in _LITERAL_FM_KEYS else v
        if parsed.get(k) != expected:
            raise ValueError(
                f"{path}: frontmatter field {k!r} would read back as "
                f"{parsed.get(k)!r}, not {expected!r} -- refusing to write"
            )


def _remove_fm_field(path: Path, key: str) -> None:
    """Remove a frontmatter field (and nothing else) if present, including any
    block-scalar continuation lines of its value."""
    content = path.read_text(encoding="utf-8")
    m = _FM_RE.match(content)
    if not m:
        return
    block = m.group(1)
    lines, found = _splice_fm_key(block.split("\n"), key, None)
    if not found:
        return
    new_block = "\n".join(lines)
    if _parses_as_mapping(block):
        _parse_fm_block(path, new_block)
    path.write_text(
        content[: m.start(1)] + new_block + content[m.end(1) :], encoding="utf-8"
    )


def _set_fm_list_field(path: Path, key: str, values: list[str]) -> None:
    """Set/replace a list field inside the YAML frontmatter block atomically.

    Renders the field as a YAML block sequence. When ``values`` is empty the key
    is omitted entirely. All other frontmatter fields, key order, and the body are
    preserved unchanged.
    """
    content = path.read_text(encoding="utf-8")
    m = _FM_RE.match(content)
    rendered = (
        [f"{key}:"] + [f"  - {_yaml_scalar(v)}" for v in values] if values else None
    )
    if not m:
        if _has_unterminated_fence(content):
            raise ValueError(
                f"{path}: opening '---' fence present but no closing fence found -- "
                "refusing to prepend a new frontmatter block over already-broken content"
            )
        if not rendered:
            return
        block_text = "\n".join(rendered) + "\n"
        path.write_text(f"---\n{block_text}---\n{content}", encoding="utf-8")
        return

    block = m.group(1)
    new_lines, key_found = _splice_fm_key(block.split("\n"), key, rendered)
    if not key_found and rendered:
        new_lines.extend(rendered)

    new_block = "\n".join(new_lines)
    path.write_text(
        content[: m.start(1)] + new_block + content[m.end(1) :], encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# Listing / resolution
# --------------------------------------------------------------------------- #


def _md_files(d: Path) -> list[Path]:
    if not d.is_dir():
        return []
    return sorted(
        (f for f in d.iterdir() if f.is_file() and f.suffix == ".md"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )


def _resolution_index(folder: Path) -> tuple[list[Path], dict[str, list[Path]]]:
    """Snapshot the filenames and frontmatter ids used by ``resolve``.

    Queue listing resolves many dependency references against the same folders;
    preloading ids once avoids rescanning every picked brief for every reference.
    """
    files = _md_files(folder)
    ids: dict[str, list[Path]] = {}
    for path in files:
        identifier = _read_frontmatter(path).get("id")
        if identifier is not None:
            ids.setdefault(str(identifier), []).append(path)
    return files, ids


def normalize_dependency_reference(raw: Any) -> str:
    """Return a cleaned dependency reference, rejecting malformed values.

    A dependency reference must be a single non-empty string and must not
    contain commas. Comma-separated values are rejected because callers must
    spell each prerequisite as its own frontmatter item instead of relying on a
    lossy split that can silently change eligibility semantics.
    """
    if not isinstance(raw, str):
        raise ValueError("dependency reference must be a string")  # noqa: TRY004 -- ValueError is this function's uniform malformed-input contract; callers catch ValueError specifically
    ref = raw.strip()
    if not ref:
        raise ValueError("dependency reference must not be blank")
    if "," in ref:
        raise ValueError("dependency reference must not be comma-joined")
    return ref


def classify_dependency_reference(
    raw: Any,
    *,
    resolution_indexes: tuple[
        tuple[list[Path], dict[str, list[Path]]],
        tuple[list[Path], dict[str, list[Path]]],
    ]
    | None = None,
) -> dict[str, Any]:
    """Classify one dependency reference against queue/ and picked/.

    Returns a structured result with the original raw value preserved, the
    normalized reference when shape checking succeeds, a state in
    ``done`` / ``active`` / ``stale`` / ``ambiguous`` / ``malformed``, the
    candidate paths that matched, and a ``satisfied`` flag that is true only
    for ``done`` and ``stale``.
    """
    result: dict[str, Any] = {
        "raw": raw,
        "reference": None,
        "state": "malformed",
        "candidates": [],
        "satisfied": False,
        "error": None,
    }
    try:
        ref = normalize_dependency_reference(raw)
    except ValueError as exc:
        result["error"] = str(exc)
        return result

    result["reference"] = ref
    indexes = resolution_indexes or (None, None)
    queue_res = resolve(ref, queue_dir(), _index=indexes[0])
    picked_res = resolve(ref, picked_dir(), _index=indexes[1])

    candidate_paths: list[str] = []
    if queue_res["status"] == "match" or queue_res["status"] == "ambiguous":
        candidate_paths.extend(queue_res["candidates"])
    if picked_res["status"] == "match" or picked_res["status"] == "ambiguous":
        candidate_paths.extend(picked_res["candidates"])

    candidates: list[str] = []
    seen: set[str] = set()
    for candidate in candidate_paths:
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)

    if (
        queue_res["status"] == "ambiguous"
        or picked_res["status"] == "ambiguous"
        or len(candidates) > 1
    ):
        state = "ambiguous"
    elif not candidates:
        state = "stale"
    elif queue_res["status"] == "match":
        state = "active"
    else:
        picked_path = Path(candidates[0])
        picked_fm = _read_frontmatter(picked_path)
        state = (
            "done"
            if str(picked_fm.get("status") or "").strip() in ("done", "superseded")
            else "active"
        )

    result["reference"] = ref
    result["candidates"] = candidates
    result["state"] = state
    result["satisfied"] = state in ("done", "stale")
    return result


def _blocked_by_refs(fm: dict[str, Any]) -> list[Any]:
    deps = fm.get("blocked-by")
    if deps is None:
        return []
    if isinstance(deps, list):
        return deps
    return [deps]


def _blocked_on(fm: dict[str, Any]) -> str | None:
    """The brief's external blocker: the stripped `blocked-on` frontmatter
    value, or None when it is missing, empty, or whitespace-only.

    Distinct from `_blocked_by_refs`: a `blocked-on` value names a blocker
    that is not a queue brief, so no amount of waiting on the queue satisfies
    it -- it clears only via `unblock` (or a triage verdict rewriting it).
    Non-string scalars are coerced, keeping the listing JSON-serializable.
    """
    raw = fm.get("blocked-on")
    if raw is None:
        return None
    value = str(raw).strip()
    return value or None


def _dependency_diagnostics(
    path: Path,
    *,
    resolution_indexes: tuple[
        tuple[list[Path], dict[str, list[Path]]],
        tuple[list[Path], dict[str, list[Path]]],
    ]
    | None = None,
) -> list[dict[str, Any]]:
    """One entry per *unsatisfied* `blocked-by` reference of `path`.

    Each entry carries the reference's `raw` stored value, its normalized
    `reference` (None when the value is malformed), its `state`
    (`active` / `ambiguous` / `malformed`) and the `candidates` that matched.
    Satisfied references (`done`, and valid-but-stale IDs that match nothing)
    contribute no entry, so an empty list means "nothing to repair here".

    `raw` is coerced to `str` for non-string YAML scalars (a bare `2026-08-18`
    parses as a `datetime.date`), so the whole listing stays JSON-serializable
    for `list --json` even when one brief holds a malformed reference.
    """
    fm = _read_frontmatter(path)
    entries: list[dict[str, Any]] = []
    for dep in _blocked_by_refs(fm):
        resolution = classify_dependency_reference(
            dep, resolution_indexes=resolution_indexes
        )
        if resolution["satisfied"]:
            continue
        raw = resolution["raw"]
        entries.append(
            {
                "raw": raw if isinstance(raw, str) else str(raw),
                "reference": resolution["reference"],
                "state": resolution["state"],
                "candidates": list(resolution["candidates"]),
            }
        )
    return entries


def _is_blocked(path: Path) -> bool:
    """Return True if any `blocked-by` prerequisite is not yet satisfied."""
    return bool(_dependency_diagnostics(path))


def _is_not_yet_due(path: Path) -> bool:
    """Return True if `next-check-after` names a date that hasn't arrived yet.

    Lenient like `_is_blocked`'s stale-ID handling: a missing or unparsable value
    is treated as due (eligible), never as an error.
    """
    fm = _read_frontmatter(path)
    raw = fm.get("next-check-after")
    if not raw:
        return False
    try:
        due = datetime.date.fromisoformat(str(raw))
    except ValueError:
        return False
    return datetime.date.today() < due


RECENTLY_RELEASED_MINUTES = 20.0

# Release-scoping triage classes for a brief's `triage:` frontmatter.
# "blocker" = must land before the target repo's current release gate ships;
# "deferred" = explicitly scoped to a later release. Absent/None = untriaged
# (ranked between the two by auto-pick; never silently treated as either).
VALID_TRIAGE = ("blocker", "deferred")


def _recently_released_info(path: Path) -> dict[str, Any]:
    """`{"recently_released": bool, "released_at": str|None, "released_by": str|None}`.

    A brief `release()` just returned to the queue carries a stale `released-at`
    timestamp for a short window -- another live session may have released it
    moments ago after judging it not-yet-actionable (or lost a claim race), and
    an immediate re-pick would repeat the same git-archaeology cost the field
    exists to avoid. `released_by` reuses the brief's `claimed-by` value (still
    present in frontmatter after release -- only `status` and `batch-primary`
    change), i.e. whoever last held the claim before releasing it. Lenient: a
    missing or unparsable `released-at` is never recently-released.
    """
    fm = _read_frontmatter(path)
    raw = fm.get("released-at")
    info: dict[str, Any] = {
        "recently_released": False,
        "released_at": None,
        "released_by": None,
    }
    if not raw:
        return info
    try:
        released_at = datetime.datetime.fromisoformat(str(raw))
    except ValueError:
        return info
    now = (
        datetime.datetime.now(released_at.tzinfo)
        if released_at.tzinfo
        else datetime.datetime.now()
    )
    age_minutes = (now - released_at).total_seconds() / 60.0
    if 0 <= age_minutes < RECENTLY_RELEASED_MINUTES:
        info["recently_released"] = True
        info["released_at"] = str(raw)
        info["released_by"] = fm.get("claimed-by")
    return info


def _frontmatter_unparsable(path: Path) -> bool:
    """True when a brief has a `---` block that does not parse to a mapping.

    Distinct from "has no frontmatter at all": a fenced block that fails YAML
    parsing is a brief whose fields exist on disk but are invisible to every
    reader, because `split_frontmatter` is deliberately lenient and degrades
    it to `{}`. Leniency is right for display, but a scheduler reading `{}`
    concludes "no `next-check-after`, no `blocked-by`, no `triage`" -- i.e.
    *maximally* eligible -- which inverts the file's actual meaning.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if _find_frontmatter_block(content) is None:
        return False  # genuinely no frontmatter -- not a corruption signal
    return not read_frontmatter(path)


def _awaiting_decision_info(path: Path) -> dict[str, Any]:
    """`{"awaiting_decision": id|None, "decision_status": str|None}` for a
    brief's optional `awaiting-decision:` frontmatter link.

    `decision_status` mirrors the decision record's directory (`open` /
    `answered` / `resolved`), or None when the id resolves to no record —
    lenient like `_is_blocked`'s stale-ID handling, so a deleted decision can
    never wedge its brief.
    """
    fm = _read_frontmatter(path)
    dec_id = fm.get("awaiting-decision")
    if not dec_id:
        return {"awaiting_decision": None, "decision_status": None}
    from . import decisions  # function-level: decisions imports this module

    return {
        "awaiting_decision": str(dec_id),
        "decision_status": decisions.decision_status(str(dec_id)),
    }


def brief_kind(frontmatter: dict[str, Any]) -> str:
    """`"execution"` iff `frontmatter` carries a non-empty `seeded-from:`
    value, `"intake"` otherwise.

    Consolidated batches (`related:` in frontmatter, `## Consolidated from`
    in the body) carry no `seeded-from:` and so classify as `"intake"` --
    they still need triage before they can be worked, same as a raw
    handoff brief.
    """
    return "execution" if frontmatter.get("seeded-from") else "intake"


def list_queue() -> dict[str, Any]:
    """Queue briefs newest-first:

    {"briefs": [{filename, path, focus, repo, blocked, blocked_on,
    not_yet_due, recently_released, recently_released_by, recently_released_at,
    related, awaiting_decision, decision_status, unparsable, kind,
    dependency_diagnostics}, ...]}.

    `dependency_diagnostics` is one entry per unsatisfied `blocked-by`
    reference (see `_dependency_diagnostics()`); it is empty for a brief whose
    prerequisites are all satisfied, and for one blocked only by an open
    decision.

    `blocked_on` is the brief's external blocker (`blocked-on:` frontmatter,
    stripped) or None when it is absent or blank. A non-empty value sets
    `blocked: True` unconditionally: it names a blocker that is not a queue
    brief, so it never resolves by waiting -- only an explicit `unblock` (or a
    triage verdict) clears it.

    `kind` is `"execution"` for a seeded brief, `"intake"` for everything
    else (handoff and consolidated briefs) -- see `brief_kind()`.

    A brief awaiting a still-open decision reports `blocked: True` — every
    ready-count and auto-pick consumer already keys on that flag, so the brief
    leaves the eligible pool the moment its decision is filed and re-enters it
    the moment a human answers.
    """

    queue_index = _resolution_index(queue_dir())
    picked_index = _resolution_index(picked_dir())
    resolution_indexes = (queue_index, picked_index)

    def _brief_dict(f: Path) -> dict[str, Any]:
        fm = _read_frontmatter(f)
        related = fm.get("related")
        released = _recently_released_info(f)
        awaiting = _awaiting_decision_info(f)
        diagnostics = _dependency_diagnostics(f, resolution_indexes=resolution_indexes)
        blocked_on = _blocked_on(fm)
        return {
            "filename": f.name,
            "path": str(f),
            "focus": _focus_of(f),
            "repo": fm.get("repo"),
            "blocked": bool(diagnostics)
            or awaiting["decision_status"] == "open"
            or bool(blocked_on),
            "blocked_on": blocked_on,
            "dependency_diagnostics": diagnostics,
            "not_yet_due": _is_not_yet_due(f),
            "awaiting_decision": awaiting["awaiting_decision"],
            "decision_status": awaiting["decision_status"],
            "recently_released": released["recently_released"],
            "recently_released_by": released["released_by"],
            "recently_released_at": released["released_at"],
            "related": related if isinstance(related, list) else [],
            "triage": fm.get("triage") if fm.get("triage") in VALID_TRIAGE else None,
            "unparsable": _frontmatter_unparsable(f),
            "kind": brief_kind(fm),
        }

    return {"briefs": [_brief_dict(f) for f in _md_files(queue_dir())]}


def resolve(
    identifier: str,
    folder: Path,
    *,
    _index: tuple[list[Path], dict[str, list[Path]]] | None = None,
) -> dict[str, Any]:
    """Match identifier against .md files in `folder`.

    An identifier that is itself an absolute path to a file directly inside
    `folder` resolves immediately -- callers throughout worktrail commonly hold
    a brief's full claimed path rather than its bare id/filename (e.g. the `/go`
    skill's own `$BRIEF_ID`, which is set from this function's own `candidates[0]`;
    `decisions.py ask --brief`; the staleness/resumable-state checkers). Without
    this, passing that same path back in here silently fails to match, since
    none of the id/filename/prefix/suffix forms below ever equal a full path.

    Otherwise, forms tried in order: full filename, stem, leading prefix; then
    stem suffix (e.g. ``handoff-related-field-autodetect`` resolves
    ``20260604-113700-handoff-related-field-autodetect.md``); then ``id``
    frontmatter value.  The suffix pass runs only when the prefix pass finds no
    candidates, so a prefix match always takes precedence over a suffix-only match.
    Returns {"status": "match"|"none"|"ambiguous", "candidates": [path, ...]}.
    """
    direct = Path(identifier)
    if direct.is_absolute():
        try:
            if direct.is_file() and direct.resolve().parent == folder.resolve():
                return {"status": "match", "candidates": [str(direct.resolve())]}
        except OSError:
            pass
    files, id_index = _index if _index is not None else _resolution_index(folder)
    hits: set = set()
    for f in files:
        if (
            f.name == identifier
            or f.stem == identifier
            or f.name.startswith(identifier)
        ):
            hits.add(f)
    if not hits:
        for f in files:
            if f.stem.endswith(identifier):
                hits.add(f)
    hits.update(f for f in id_index.get(identifier, []) if f not in hits)
    ordered = sorted(hits, key=lambda f: f.stat().st_mtime, reverse=True)
    status = "match" if len(ordered) == 1 else ("none" if not ordered else "ambiguous")
    return {"status": status, "candidates": [str(f) for f in ordered]}


# --------------------------------------------------------------------------- #
# Claim / done / release -- the coordination-critical operations
# --------------------------------------------------------------------------- #


# A queued brief's premise can drift out from under it -- something it asks for gets
# reverted, superseded, or decided against on the base branch while it sits waiting.
# Full ground-truth reconciliation (matching a brief's touched paths against reversal-
# language commits) is spec 019-go-staleness-signals' PR/task/spec reference resolution,
# which this brief predates and does not cover -- there is no existing capability that
# checks a brief's own premise against unrelated base-branch history. This is the
# deliberately cheap interim signal: a brief sitting unclaimed for a while is worth a
# "is this still current?" gut-check before a session invests time in it. 7 days matches
# `_STALE_THRESHOLD_DAYS` already used for spec staleness in dashboard.py.
PREMISE_DRIFT_THRESHOLD_DAYS = 7


def _premise_drift_warning(path: Path) -> str | None:
    """Return a warning string if `created:` is more than PREMISE_DRIFT_THRESHOLD_DAYS
    old, else None. Lenient like the other warning helpers: a missing or unparsable
    `created` value never produces a warning."""
    fm = _read_frontmatter(path)
    raw = fm.get("created")
    if not raw:
        return None
    try:
        created = datetime.datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    now = (
        datetime.datetime.now(created.tzinfo)
        if created.tzinfo
        else datetime.datetime.now()
    )
    age_days = (now - created).total_seconds() / 86400.0
    if age_days <= PREMISE_DRIFT_THRESHOLD_DAYS:
        return None
    return (
        f"premise may have drifted: brief is {int(age_days)} days old "
        f"(created {created.date().isoformat()}) -- confirm it's still current "
        "before investing a session"
    )


def _claim_warnings(path: Path) -> list[str]:
    """Return warning strings for any unresolved blocked-by dependencies, any
    external `blocked-on` blocker, plus a premise-drift age warning when
    applicable."""
    fm = _read_frontmatter(path)
    warnings: list[str] = []
    for dep in _blocked_by_refs(fm):
        resolution = classify_dependency_reference(dep)
        if resolution["satisfied"]:
            continue
        raw_value = resolution["raw"]
        raw_display = raw_value if isinstance(raw_value, str) else repr(raw_value)
        state = resolution["state"]
        if state == "malformed":
            warnings.append(
                f"blocked by {raw_display} (malformed dependency reference; raw={resolution['raw']!r})"
            )
            continue
        if state == "ambiguous":
            warnings.append(
                f"blocked by {raw_display} (ambiguous dependency reference; "
                f"candidates: {', '.join(resolution['candidates'])})"
            )
            continue
        warnings.append(f"blocked by {raw_display} ({state} dependency reference)")
    external = _blocked_on(fm)
    if external:
        warnings.append(
            f"externally blocked: {external} (not a queue-brief prerequisite -- "
            "clear it with `worktrail-work-queue unblock` once resolved)"
        )
    awaiting = _awaiting_decision_info(path)
    if awaiting["decision_status"] == "open":
        warnings.append(
            f"awaiting decision {awaiting['awaiting_decision']} (still open -- "
            "a human has not answered yet; see worktrail-decision show)"
        )
    drift = _premise_drift_warning(path)
    if drift:
        warnings.append(drift)
    return warnings


def _same_owner(existing_path: Path, by: str | None) -> bool | None:
    """Compare an already-claimed brief's stamped `claimed-by` against `by`.

    Returns None (unknown -- never assume ownership) when `by` was not
    supplied by this caller; the two-call intra-session pattern (go's own
    claim, then sdd-workflow's handoff-seed claim) only reads as
    "same owner" when both calls pass the identical explicit `--by` value --
    `_agent_label()`'s PID-based default is a fresh value on every CLI
    invocation, so comparing that default across two calls of one legitimate
    dispatch would misclassify it as "different owner" (see
    docs/specs/research/concurrent-go-dispatch-brief-claim-race.md).
    """
    if by is None:
        return None
    claimed_by = _read_frontmatter(existing_path).get("claimed-by")
    return claimed_by is not None and claimed_by == by


def claim_liveness(path: Path) -> str:
    """Whether the process that claimed `path` is still running.

    Returns "live", "dead", or "unknown". Only ever "dead" on POSITIVE
    evidence: the brief carries a `claimed-by-pid`, its `claimed-by-host`
    matches this host (a pid from another machine says nothing about a pid
    here), and no such process exists. Anything else -- a brief claimed
    before this stamp existed, a claim from another host, an unreadable
    frontmatter -- is "unknown", never "dead".

    Fixing what `already-claimed` could report: an apply interrupted right
    after its claim left brief 20260918-154644 in picked/ with no live
    process, no PR and a scaffold-only worktree, and every retry answered
    "brief already actioned by a concurrent triage run" though no concurrent
    run existed (brief 20260918-180921). Recovery was three manual commands.
    """
    try:
        fm = _read_frontmatter(path)
    except (OSError, ValueError):
        return "unknown"
    pid_raw = fm.get("claimed-by-pid")
    host = fm.get("claimed-by-host")
    if pid_raw is None or host is None:
        return "unknown"
    if str(host) != socket.gethostname():
        return "unknown"
    try:
        pid = int(str(pid_raw))
    except ValueError:
        return "unknown"
    if pid <= 0:
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        # The pid exists and belongs to another user -- alive, just not ours.
        return "live"
    except OSError:
        return "unknown"
    return "live"


def _ownership_block(path: Path, by: str | None, force: bool) -> dict[str, Any] | None:
    """Guard for done()/release(): refuse to mutate a brief stamped `claimed-by`
    a different identity than `by`, unless `force` overrides.

    Unlike `claim()` (a redundant reclaim by a different owner is a harmless
    no-op, so `_same_owner` only reports the comparison for the caller to
    interpret), `done`/`release` are destructive to another owner's in-flight
    work -- closing or requeuing it out from under them -- so this actively
    blocks instead of just reporting.

    Returns None when the call may proceed (no `by` supplied -- unqualified,
    matching today's behavior for every existing caller; no `claimed-by` on
    the brief to compare against; `by` matches; or `force` is set). Returns a
    `{"status": "ownership-mismatch", ...}` result when it must not.
    """
    if force or by is None:
        return None
    claimed_by = _read_frontmatter(path).get("claimed-by")
    if claimed_by is None or claimed_by == by:
        return None
    return {
        "status": "ownership-mismatch",
        "path": str(path),
        "candidates": [],
        "error": (
            f"brief is claimed by {claimed_by!r}, not {by!r} -- pass --force "
            "to override"
        ),
    }


def claim(identifier: str, by: str | None = None) -> dict[str, Any]:
    """Atomically move the matching queue brief into picked/ and stamp it.

    Returns {"status": "claimed"|"none"|"ambiguous"|"already-claimed"|"error",
             "path": str|None, "candidates": [...], "error": str|None,
             "warnings": [...], "same_owner": bool|None}.
    The rename is the atomic arbiter: a racing loser sees the source gone and
    gets "already-claimed". On success, "warnings" lists any unresolved blocked-by
    dependencies (never hard-blocks -- autonomous workflows must not be broken).

    `same_owner` distinguishes, on an "already-claimed" result, whether the
    caller's own earlier claim (within the same /go dispatch, identified by a
    stable `--by` value threaded through both the front door's claim and
    sdd-workflow's handoff-seed claim) already holds this brief (True), a
    different owner holds it (False), or ownership cannot be determined
    because no `--by` was supplied (None). A fresh "claimed" result is
    trivially `same_owner: True` -- the caller just became the owner.
    """
    res = resolve(identifier, queue_dir())
    if res["status"] != "match":
        # Not in queue/. If the brief is already sitting in picked/, that's a
        # normal "already-claimed" (exit 4, handled gracefully by the consuming
        # skills), not "none" (exit 2, which surfaces as a red error box).
        if res["status"] == "none":
            picked_res = resolve(identifier, picked_dir())
            if picked_res["status"] == "match":
                picked_path = Path(picked_res["candidates"][0])
                return {
                    "status": "already-claimed",
                    "path": str(picked_path),
                    "candidates": [],
                    "error": None,
                    "warnings": [],
                    "same_owner": _same_owner(picked_path, by),
                    "owner_liveness": claim_liveness(picked_path),
                }
        return {
            "status": res["status"],
            "path": None,
            "candidates": res["candidates"],
            "error": None,
            "warnings": [],
            "same_owner": None,
        }

    src = Path(res["candidates"][0])
    dst = picked_dir() / src.name
    try:
        picked_dir().mkdir(parents=True, exist_ok=True)
        if dst.exists():  # same-name brief already in picked/
            return {
                "status": "already-claimed",
                "path": str(dst),
                "candidates": [],
                "error": None,
                "warnings": [],
                "same_owner": _same_owner(dst, by),
                "owner_liveness": claim_liveness(dst),
            }
        os.rename(src, dst)  # atomic within one filesystem
    except FileNotFoundError:  # another agent won the race
        return {
            "status": "already-claimed",
            "path": None,
            "candidates": [],
            "error": None,
            "warnings": [],
            "same_owner": False,
            "owner_liveness": "live",  # another agent won the rename just now
        }
    except OSError as exc:
        return {
            "status": "error",
            "path": None,
            "candidates": [],
            "error": str(exc),
            "warnings": [],
        }

    try:
        original = dst.read_text(encoding="utf-8")
    except OSError as exc:  # extremely unlikely right after a successful rename
        return {
            "status": "claimed",
            "path": str(dst),
            "candidates": [],
            "error": f"read before stamp failed: {exc}",
            "warnings": [],
            "same_owner": True,
        }

    try:
        _set_fm_fields(
            dst,
            {
                "status": "picked",
                "claimed-at": _now_iso(),
                "claimed-by": by or _agent_label(),
                # Stamped even when `by` is an explicit constant label (e.g.
                # queue-triage's), because that label carries no liveness
                # information at all: without these a caller that hits
                # `already-claimed` cannot tell a live concurrent run from a
                # claim an interrupted run abandoned. See `claim_liveness`.
                "claimed-by-host": socket.gethostname(),
                "claimed-by-pid": str(os.getpid()),
            },
        )
    except OSError as exc:  # claim already holds; stamping is best-effort
        return {
            "status": "claimed",
            "path": str(dst),
            "candidates": [],
            "error": f"stamp failed: {exc}",
            "warnings": [],
            "same_owner": True,
        }
    except ValueError as exc:
        # Unlike a transient OSError, this means the brief's pre-existing
        # frontmatter is unrecoverably broken (e.g. an unterminated fence) --
        # reporting "claimed" here would be exactly the false-success bug
        # this validation exists to prevent. Roll back like a post-write
        # validate_brief failure: nothing was written (the raise happens
        # before any write), so restoring is just undoing the move.
        try:
            os.rename(dst, src)
        except OSError:
            pass
        return {
            "status": "write-verification-failed",
            "path": None,
            "candidates": [],
            "error": str(exc),
            "warnings": [],
        }

    ok, verr = validate_brief(dst)
    if not ok:
        # The claim's whole purpose is moving a brief out of queue/ so no
        # other agent picks it up -- reporting "claimed" on a file that just
        # failed validation would hide a broken brief in picked/ instead of
        # in queue/ where a human or a future claim would at least see it.
        # Best-effort rollback: restore prior content, undo the move.
        try:
            dst.write_text(original, encoding="utf-8")
            os.rename(dst, src)
        except OSError:
            pass
        return {
            "status": "write-verification-failed",
            "path": None,
            "candidates": [],
            "error": verr,
            "warnings": [],
        }

    warnings = _claim_warnings(dst)
    return {
        "status": "claimed",
        "path": str(dst),
        "candidates": [],
        "error": None,
        "warnings": warnings,
        "same_owner": True,
    }


def claim_batch(
    primary: str, companions: list[str], by: str | None = None
) -> dict[str, Any]:
    """Claim a primary brief plus related companion briefs as one batch.

    The primary is claimed first via claim(); any non-claimed outcome aborts the
    batch (companions untouched) and is returned as-is with an empty companions
    list. Each companion is then claimed individually through the same atomic
    rename; per-companion failures (already-claimed / none / ambiguous) are
    reported in the companions list and never abort the batch. Claimed
    companions are stamped `batch-primary: <primary-stem>`; the primary gets a
    `batch:` list of the companion stems actually claimed.
    """
    label = by or _agent_label()
    primary_res = claim(primary, by=label)
    if primary_res["status"] != "claimed":
        return {**primary_res, "companions": []}

    primary_path = Path(primary_res["path"])
    claimed_stems: list[str] = []
    companion_results: list[dict[str, Any]] = []
    for ident in companions:
        res = claim(ident, by=label)
        entry: dict[str, Any] = {
            "identifier": ident,
            "status": res["status"],
            "path": res.get("path"),
            "warnings": res.get("warnings", []),
        }
        if res["status"] == "claimed":
            comp_path = Path(res["path"])
            try:
                _set_fm_fields(comp_path, {"batch-primary": primary_path.stem})
            except (
                OSError,
                ValueError,
            ) as exc:  # claim already holds; stamping is best-effort
                entry["error"] = f"stamp failed: {exc}"
            claimed_stems.append(comp_path.stem)
        companion_results.append(entry)

    if claimed_stems:
        try:
            _set_fm_list_field(primary_path, "batch", claimed_stems)
        except (OSError, ValueError):
            pass  # grouping stamp is best-effort; the claims themselves hold

    return {
        "status": "claimed",
        "path": str(primary_path),
        "candidates": [],
        "error": None,
        "warnings": primary_res.get("warnings", []),
        "same_owner": True,
        "companions": companion_results,
    }


def _related_still_open(fm: dict[str, Any], own_stem: str) -> list[dict[str, Any]]:
    """Related briefs (frontmatter `related:`) still sitting in `picked/` or
    `queue/` with a non-`done` status, surfaced to whoever closes `own_stem`.

    Closing one half of a `related:`-linked pair previously surfaced nothing
    about the other half -- only `batch-primary:` companions (claim-batch,
    same-dispatch) got any closure-time attention, and even that was never
    actually checked inside `done()` itself. A generic `related:` link (formed
    by `link()`, or auto-formed by `score_candidates.py`'s capture-time
    auto-link) got no closer-facing surfacing at all, so a sibling describing
    the same root cause could sit unclosed in `queue/` indefinitely after its
    pair already landed (observed live: briefs 20260824-164124 and
    20260825-152530).

    Best-effort and purely advisory: an unresolvable or ambiguous `related:`
    id is skipped, never fatal to closure. `picked/` is checked before
    `queue/` per id so a claimed-but-not-done sibling is reported in
    preference to a stale duplicate resolution in the other folder.
    """
    related_ids = _coerce_id_list(fm.get("related"))
    open_siblings: list[dict[str, Any]] = []
    seen_stems: set[str] = set()
    for related_id in related_ids:
        related_id = str(related_id or "").strip()
        if not related_id:
            continue
        for folder in (picked_dir(), queue_dir()):
            try:
                res = resolve(related_id, folder)
            except OSError:
                continue
            if res.get("status") != "match":
                continue
            candidate = Path(res["candidates"][0])
            if candidate.stem == own_stem or candidate.stem in seen_stems:
                continue
            cand_fm = _read_frontmatter(candidate)
            status = cand_fm.get("status")
            if status in ("done", "superseded"):
                continue
            seen_stems.add(candidate.stem)
            open_siblings.append(
                {"id": candidate.stem, "status": status, "path": str(candidate)}
            )
            break  # found in this folder; don't also check the other
    return open_siblings


def done(
    identifier: str,
    *,
    planning_only: bool = False,
    implementation_complete: bool = False,
    note: str | None = None,
    run: str | None = None,
    by: str | None = None,
    force: bool = False,
    triaged_to: str | None = None,
    triaged: bool = False,
    duplicate_of: str | None = None,
    superseded_by: str | None = None,
) -> dict[str, Any]:
    """Stamp a picked brief as completed.

    ``superseded_by``, given a brief id, closes the brief as absorbed into
    that other brief rather than shipped: stamps ``status: superseded`` +
    ``superseded-by:`` instead of ``status: done``, is itself a triage
    closure (the Route-C gate does not apply), and waives the
    consolidation-evidence gate exactly as ``duplicate_of`` does -- a member
    folded into a consolidated wrapper is carried by that wrapper's own
    later evidence-gated closure, not shipped by this one.

    ``triaged`` / ``triaged_to`` / ``duplicate_of`` mark a *triage closure*
    (`queue_triage.py`'s stale-close, fold-into-change, propose-change and
    duplicate-of apply actions): the brief closes because its work is stale,
    now lives in an OpenSpec change, or is already tracked by another brief.
    Such a closure is neither "planned" nor "implemented", so the Route-C
    continue-vs-planning-only gate below does not apply to it. ``duplicate_of``
    additionally stamps ``duplicate-of:`` frontmatter and waives the
    consolidation-evidence gate -- a consolidated batch closed as a duplicate
    has its sub-items carried by the surviving brief, not shipped by this one.
    Live 2026-09-02: the first unattended intake-triage pass hit the Route-C
    gate on 9 of its 27 applied verdicts and the consolidation gate on 2 more,
    rolling every one back.

    ``run``, with ``implementation_complete``: path to the run record that
    implemented this brief. When given, it is verified (`status:
    implementation_run_not_verified`, no mutation, on failure) instead of
    inspecting ``note`` -- see `_run_record_implementation_evidence_missing`.
    Omitted, ``note`` must instead carry a PR reference or the established
    pre-existing-collision closure sentinel (`status:
    unverified_implementation_closure` otherwise) -- see
    `_implementation_completion_missing_evidence`.

    ``by``/``force``: see `_ownership_block` -- omitted `by` (every existing
    caller today) is unaffected; a supplied `by` that mismatches the brief's
    `claimed-by` is refused (`{"status": "ownership-mismatch"}`, no mutation)
    unless `force` is set.

    Route-C briefs have an explicit C-to-D decision point after spec-to-tasks.
    Refuse an unqualified completion so a planning pass cannot silently hide
    implementation work from the queue.

    ``note``, when truthy, is appended to the brief body as a ``## Closure
    Note`` section before the ``status: done`` / ``completed-at`` frontmatter
    stamp is applied, so a future reader can see why the brief was closed.

    A ``note`` that asserts a re-verification result ("disproven",
    "re-verified", "no longer flags", ...) without showing the actual re-run
    output is rejected outright (``status: unverified_reverification_claim``,
    no mutation) -- see `_reverification_claim_missing_evidence`.

    Closing a *consolidation-batch* brief (one with a ``## Consolidated
    from`` section) with no ``note`` naming and evidencing every listed
    sub-item is likewise rejected outright (``status:
    unverified_consolidation_closure``, no mutation) -- see
    `_consolidation_closure_missing_evidence`.

    When ``implementation_complete`` is set and the brief carries both
    ``target-spec:`` and ``target-task:``, a best-effort, cache-only lookup
    (`_target_task_checkbox_out_of_sync`) checks whether that task's checkbox
    is still unticked in the target change's `tasks.md`. If so, the result
    carries ``checkbox_out_of_sync: true`` and the mismatch is recorded in the
    closure note -- the target spec's `tasks.md` is never written. The lookup
    never blocks closure: a cache miss, unreadable `tasks.md`, or missing
    target spec directory silently degrades to no signal.

    When the closing brief carries `related:` entries, the result additionally
    carries ``related_still_open`` -- siblings from that list still sitting in
    `picked/` or `queue/` with a non-`done` status (see
    `_related_still_open`) -- so the closer can check/close them too. Purely
    advisory: never blocks or alters closure.

    ``triaged_to``, when given, is stamped as `triaged-to:` frontmatter
    alongside `status: done` -- e.g. a fold/propose apply action's target
    change id or landed PR URL, so a closed brief still records where its
    work actually went. Omitted (every existing caller before 3.5) leaves the
    field absent, unaffected.
    """
    superseded_by_stripped = (superseded_by or "").strip()
    if sum([planning_only, implementation_complete, bool(superseded_by_stripped)]) > 1:
        return {
            "status": "error",
            "path": None,
            "candidates": [],
            "error": "completion modes are mutually exclusive",
        }
    res = resolve(identifier, picked_dir())
    if res["status"] != "match":
        return {
            "status": res["status"],
            "path": None,
            "candidates": res["candidates"],
            "error": None,
        }
    path = Path(res["candidates"][0])
    block = _ownership_block(path, by, force)
    if block is not None:
        return block
    fm = _read_frontmatter(path)
    route = str(fm.get("recommended-route") or "").strip().upper()
    triaged_to_stripped = (triaged_to or "").strip()
    duplicate_of_stripped = (duplicate_of or "").strip()
    triage_closure = (
        triaged
        or bool(triaged_to_stripped)
        or bool(duplicate_of_stripped)
        or bool(superseded_by_stripped)
    )
    if route == "C" and not (
        planning_only or implementation_complete or triage_closure
    ):
        return {
            "status": "awaiting_implementation_decision",
            "path": str(path),
            "candidates": [],
            "error": (
                "Route-C brief requires an explicit decision: continue to Route D "
                "or finish with --planning-only"
            ),
        }
    if note and _reverification_claim_missing_evidence(note):
        return {
            "status": "unverified_reverification_claim",
            "path": str(path),
            "candidates": [],
            "error": (
                "Closure note asserts a re-verification result (e.g. "
                "'disproven'/'re-verified'/'no longer flags') without showing the "
                "actual command output that backs it up. Paste the literal re-run "
                "command and its output (e.g. inside a ``` fenced block, or a "
                "'Command:'/'Output:' pair) and retry."
            ),
        }
    if implementation_complete:
        if run:
            run_missing = _run_record_implementation_evidence_missing(run)
            if run_missing:
                return {
                    "status": "implementation_run_not_verified",
                    "path": str(path),
                    "candidates": [],
                    "error": run_missing,
                }
        elif _implementation_completion_missing_evidence(note):
            return {
                "status": "unverified_implementation_closure",
                "path": str(path),
                "candidates": [],
                "error": (
                    "Closing --implementation-complete with no --run and no PR "
                    "reference in --note (a github.com/.../pull/N URL or 'PR #N') "
                    "or a pre-existing-collision closure. Pass --run <path> to a "
                    "run record that reached a PR-owning finish() state, or cite "
                    "the landed PR in --note, and retry."
                ),
            }
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "status": "error",
            "path": str(path),
            "candidates": [],
            "error": str(exc),
        }
    consolidation_missing = _consolidation_closure_missing_evidence(original, note)
    if (
        consolidation_missing
        and not duplicate_of_stripped
        and not superseded_by_stripped
    ):
        return {
            "status": "unverified_consolidation_closure",
            "path": str(path),
            "candidates": [],
            "error": (
                "This brief consolidates sub-items with no evidence in the closure "
                "note that their described work actually shipped: "
                + ", ".join(consolidation_missing)
                + ". Name each sub-item and paste the file/test/PR that landed it "
                "(e.g. inside a ``` fenced block, or a 'Command:'/'Output:' pair) "
                "and retry."
            ),
        }
    checkbox_out_of_sync = (
        implementation_complete and _target_task_checkbox_out_of_sync(fm)
    )
    closure_note_parts = []
    if note:
        closure_note_parts.append(note)
    if duplicate_of_stripped and consolidation_missing:
        closure_note_parts.append(
            "duplicate-of: sub-item(s) "
            + ", ".join(consolidation_missing)
            + f" are carried by {duplicate_of_stripped}, not shipped by this brief."
        )
    if checkbox_out_of_sync:
        closure_note_parts.append(
            f"checkbox-sync: target-task {fm.get('target-task')} in "
            f"{fm.get('target-spec')} is not ticked in tasks.md as of closure "
            "(tasks.md was not modified)."
        )
    if closure_note_parts:
        try:
            path.write_text(
                original
                + "\n## Closure Note\n\n"
                + "\n\n".join(closure_note_parts)
                + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            return {
                "status": "error",
                "path": str(path),
                "candidates": [],
                "error": str(exc),
            }
    if superseded_by_stripped:
        fields = {
            "status": "superseded",
            "superseded-by": superseded_by_stripped,
            "completed-at": _now_iso(),
        }
    else:
        fields = {"status": "done", "completed-at": _now_iso()}
    if triaged_to_stripped:
        fields["triaged-to"] = triaged_to_stripped
    if duplicate_of_stripped:
        fields["duplicate-of"] = duplicate_of_stripped
    try:
        _set_fm_fields(path, fields)
    except (OSError, ValueError) as exc:
        try:
            path.write_text(original, encoding="utf-8")
        except OSError:
            pass
        return {
            "status": "error",
            "path": str(path),
            "candidates": [],
            "error": str(exc),
        }

    ok, verr = validate_brief(path)
    if not ok:
        try:
            path.write_text(original, encoding="utf-8")
        except OSError:
            pass
        return {
            "status": "write-verification-failed",
            "path": str(path),
            "candidates": [],
            "error": verr,
        }

    result = {
        "status": "superseded" if superseded_by_stripped else "done",
        "path": str(path),
        "candidates": [],
        "error": None,
    }
    if checkbox_out_of_sync:
        result["checkbox_out_of_sync"] = True
    related_open = _related_still_open(fm, path.stem)
    if related_open:
        result["related_still_open"] = related_open
    return result


def reconcile_terminal_run(
    brief_ids: list[str],
    final_status: str,
    run_path: str | Path,
    run_id: str,
    dispatch_id: str | None = None,
) -> dict[str, list]:
    """Reconcile consumed briefs owned by a finishing run or a dead claimant.

    The run id identifies the caller for reporting; ownership is established only
    by the dispatch id or positive evidence that the claimant is dead.
    """
    report: dict[str, list] = {
        "closed": [],
        "released": [],
        "skipped": [],
        "failed": [],
    }
    for identifier in brief_ids:
        try:
            match = resolve(identifier, picked_dir())
            if match["status"] != "match":
                report["skipped"].append({"id": identifier, "reason": match["status"]})
                continue
            path = Path(match["candidates"][0])
            fm = _read_frontmatter(path)
            if fm.get("status") != "picked":
                report["skipped"].append({"id": identifier, "reason": "not picked"})
                continue
            if not (dispatch_id and fm.get("claimed-by") == dispatch_id):
                liveness = claim_liveness(path)
                if liveness != "dead":
                    report["skipped"].append(
                        {"id": identifier, "reason": f"claim is {liveness}"}
                    )
                    continue
            if final_status in _IMPLEMENTATION_TERMINAL_STATES:
                result = done(
                    str(path), implementation_complete=True, run=str(run_path)
                )
                expected, category = "done", "closed"
            elif final_status == "planned_ready_for_implementation":
                result = done(str(path), planning_only=True)
                expected, category = "done", "closed"
            elif final_status == "investigation_complete":
                result = done(str(path))
                expected, category = "done", "closed"
            elif final_status.startswith(("blocked_", "failed_")):
                result = release(str(path))
                expected, category = "released", "released"
            else:
                report["skipped"].append(
                    {
                        "id": identifier,
                        "reason": f"unknown terminal status: {final_status}",
                    }
                )
                continue
            if result["status"] == expected:
                report[category].append(identifier)
            else:
                report["failed"].append(
                    {
                        "id": identifier,
                        "reason": result.get("error") or result["status"],
                    }
                )
        except Exception as exc:  # noqa: BLE001 -- isolate each brief
            report["failed"].append({"id": identifier, "reason": str(exc)})
    return report


def release(
    identifier: str,
    next_check_after: str | None = None,
    *,
    by: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Return an abandoned picked brief to the queue (status: queued).

    ``next_check_after``, when given, is written as the `next-check-after` frontmatter
    date so the brief is suppressed from auto-pick/picker eligibility until that date
    (see `_is_not_yet_due`). Omitting it leaves any existing field untouched. Always
    stamps `released-at` -- consumed by `_recently_released_info` to suppress an
    immediate re-pick of a brief another session just released moments ago.

    ``by``/``force``: see `_ownership_block` -- omitted `by` (every existing
    caller today) is unaffected; a supplied `by` that mismatches the brief's
    `claimed-by` is refused (`{"status": "ownership-mismatch"}`, no mutation)
    unless `force` is set.
    """
    res = resolve(identifier, picked_dir())
    if res["status"] != "match":
        return {
            "status": res["status"],
            "path": None,
            "candidates": res["candidates"],
            "error": None,
        }
    src = Path(res["candidates"][0])
    block = _ownership_block(src, by, force)
    if block is not None:
        return block
    dst = queue_dir() / src.name
    try:
        original = src.read_text(encoding="utf-8")
    except OSError as exc:
        return {"status": "error", "path": None, "candidates": [], "error": str(exc)}
    try:
        queue_dir().mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        _set_fm_fields(dst, {"status": "queued", "released-at": _now_iso()})
        _remove_fm_field(
            dst, "batch-primary"
        )  # a re-queued brief must not carry a stale link
        if next_check_after:
            _set_fm_fields(dst, {"next-check-after": next_check_after})
    except (OSError, ValueError) as exc:
        return {"status": "error", "path": None, "candidates": [], "error": str(exc)}

    ok, verr = validate_brief(dst)
    if not ok:
        try:
            dst.write_text(original, encoding="utf-8")
            os.rename(dst, src)
        except OSError:
            pass
        return {
            "status": "write-verification-failed",
            "path": None,
            "candidates": [],
            "error": verr,
        }

    return {"status": "released", "path": str(dst), "candidates": [], "error": None}


def set_triage(identifier: str, value: str) -> dict[str, Any]:
    """Classify a brief for release scoping: `triage: blocker|deferred`.

    Resolves against queue/ first, then picked/ (a claimed brief can still be
    re-scoped mid-flight). `clear` removes the field, returning the brief to
    untriaged. Frontmatter-only edit via _set_fm_fields, so body and key order
    survive — never hand-edit the file for this.
    """
    if value not in VALID_TRIAGE + ("clear",):
        return {
            "status": "error",
            "path": None,
            "candidates": [],
            "error": f"triage value must be one of {', '.join(VALID_TRIAGE)} or clear",
        }
    res = resolve(identifier, queue_dir())
    if res["status"] != "match":
        res = resolve(identifier, picked_dir())
    if res["status"] != "match":
        return {
            "status": res["status"],
            "path": None,
            "candidates": res["candidates"],
            "error": None,
        }
    path = Path(res["candidates"][0])
    try:
        if value == "clear":
            _remove_fm_field(path, "triage")
        else:
            _set_fm_fields(path, {"triage": value})
    except (OSError, ValueError) as exc:
        return {
            "status": "error",
            "path": str(path),
            "candidates": [],
            "error": str(exc),
        }
    return {"status": "triaged", "path": str(path), "candidates": [], "error": None}


def unblock(identifier: str) -> dict[str, Any]:
    """Clear a brief's `blocked-on:` external blocker.

    Resolves against queue/ (a brief stays queued while its external blocker is
    pending -- nothing about its lifecycle state changes). The field is removed
    via `_remove_fm_field`, leaving every other frontmatter key -- including
    `blocked-by` -- and the body untouched. A brief with no (effective)
    `blocked-on:` value is a successful no-op reporting `cleared: false` under
    status `nothing-to-clear`, so running this twice is safe -- and, unlike a
    real clear (`unblocked`), it changed nothing on disk, so it must not
    trigger the git backup. Like every other mutation, the just-written brief
    is re-read and validated (`validate_brief`); a failure restores the
    pre-mutation content and reports `write-verification-failed` instead of a
    false success. Returns
    {"status": "unblocked"|"nothing-to-clear"|"none"|"ambiguous"|"error"|
     "write-verification-failed", "cleared": bool,
     "id": str|None, "path": str|None, "candidates": [...], "error": str|None}.
    """
    res = resolve(identifier, queue_dir())
    if res["status"] != "match":
        return {
            "status": res["status"],
            "cleared": False,
            "id": None,
            "path": None,
            "candidates": res["candidates"],
            "error": None,
        }
    path = Path(res["candidates"][0])
    fm = _read_frontmatter(path)
    brief_id = str(fm.get("id") or path.stem)
    if _blocked_on(fm) is None:
        return {
            "status": "nothing-to-clear",
            "cleared": False,
            "id": brief_id,
            "path": str(path),
            "candidates": [],
            "error": None,
        }
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "status": "error",
            "cleared": False,
            "id": brief_id,
            "path": str(path),
            "candidates": [],
            "error": str(exc),
        }
    try:
        _remove_fm_field(path, "blocked-on")
    except (OSError, ValueError) as exc:
        # A partial/truncating write can leave the brief damaged; restore the
        # pre-mutation content best-effort before reporting the failure.
        try:
            path.write_text(original, encoding="utf-8")
        except OSError:
            pass
        return {
            "status": "error",
            "cleared": False,
            "id": brief_id,
            "path": str(path),
            "candidates": [],
            "error": str(exc),
        }

    ok, verr = validate_brief(path)
    if not ok:
        try:
            path.write_text(original, encoding="utf-8")
        except OSError:
            pass
        return {
            "status": "write-verification-failed",
            "cleared": False,
            "id": brief_id,
            "path": str(path),
            "candidates": [],
            "error": verr,
        }

    return {
        "status": "unblocked",
        "cleared": True,
        "id": brief_id,
        "path": str(path),
        "candidates": [],
        "error": None,
    }


def link(id_a: str, id_b: str) -> dict[str, Any]:
    """Link two briefs as related (symmetric, idempotent, never touches blocked-by).

    Resolves both identifiers across queue/ and picked/. Appends each brief's
    stem to the other's ``related`` frontmatter list via _set_fm_list_field.
    Re-linking an already-linked pair is a no-op success. Self-links are no-ops.
    Returns {"status": "linked"|"none"|"ambiguous"|"error",
             "paths": [...], "candidates": [...], "error": str|None}.
    """

    def _resolve_anywhere(ident: str) -> dict[str, Any]:
        q_res = resolve(ident, queue_dir())
        if q_res["status"] == "match":
            return q_res
        p_res = resolve(ident, picked_dir())
        if p_res["status"] == "match":
            return p_res
        if q_res["status"] == "ambiguous" or p_res["status"] == "ambiguous":
            return {
                "status": "ambiguous",
                "candidates": q_res["candidates"] + p_res["candidates"],
            }
        return {"status": "none", "candidates": []}

    res_a = _resolve_anywhere(id_a)
    if res_a["status"] != "match":
        return {
            "status": res_a["status"],
            "paths": [],
            "candidates": res_a["candidates"],
            "error": None,
        }
    res_b = _resolve_anywhere(id_b)
    if res_b["status"] != "match":
        return {
            "status": res_b["status"],
            "paths": [],
            "candidates": res_b["candidates"],
            "error": None,
        }

    path_a = Path(res_a["candidates"][0])
    path_b = Path(res_b["candidates"][0])

    if path_a == path_b:  # self-link: no-op success, write nothing
        return {
            "status": "linked",
            "paths": [str(path_a), str(path_b)],
            "candidates": [],
            "error": None,
        }

    stem_a = path_a.stem
    stem_b = path_b.stem

    try:
        original_a = path_a.read_text(encoding="utf-8")
        original_b = path_b.read_text(encoding="utf-8")
        fm_a = _read_frontmatter(path_a)
        fm_b = _read_frontmatter(path_b)
        related_a = _coerce_id_list(fm_a.get("related"))
        related_b = _coerce_id_list(fm_b.get("related"))
        if stem_b not in related_a:
            related_a.append(stem_b)
            _set_fm_list_field(path_a, "related", related_a)
        if stem_a not in related_b:
            related_b.append(stem_a)
            _set_fm_list_field(path_b, "related", related_b)
    except (OSError, ValueError) as exc:
        return {"status": "error", "paths": [], "candidates": [], "error": str(exc)}

    for path in (path_a, path_b):
        ok, verr = validate_brief(path)
        if not ok:
            # link() is meant to be symmetric -- a half-linked pair (a -> b
            # written, b -> a lost) is worse than a no-op, so a failure on
            # either side rolls back both.
            try:
                path_a.write_text(original_a, encoding="utf-8")
                path_b.write_text(original_b, encoding="utf-8")
            except OSError:
                pass
            return {
                "status": "write-verification-failed",
                "paths": [],
                "candidates": [],
                "error": verr,
            }

    return {
        "status": "linked",
        "paths": [str(path_a), str(path_b)],
        "candidates": [],
        "error": None,
    }


# --------------------------------------------------------------------------- #
# Optional git backup (opt-in, best-effort, single-machine)
# --------------------------------------------------------------------------- #


def _git_backup(reason: str) -> None:
    """Commit + push the work-queue to its git remote after a mutation.

    Opt-in via the WORK_QUEUE_GIT_SYNC env var (truthy: 1/true/yes/on) and a no-op
    unless the queue root is itself a git repo. Intended for a single-machine setup
    where the remote is just an offsite backup (push-only; never pull here -- a pull
    would race the atomic rename that arbitrates claims).

    Every git call is best-effort: a backup must never be able to break a queue
    mutation, so all errors (offline, no remote, nothing staged) are swallowed.
    """
    if os.environ.get("WORK_QUEUE_GIT_SYNC", "").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    root = base_dir()
    if not (root / ".git").is_dir():
        return

    import subprocess  # local import: only needed when sync is enabled

    def _git(*args: str) -> None:
        try:
            subprocess.run(
                ["git", *args],
                cwd=str(root),
                capture_output=True,
                timeout=30,
                check=False,
            )
        except Exception:  # noqa: BLE001, S110 -- backup is best-effort, never disrupt the queue op
            pass

    _git("add", "-A")
    _git("commit", "-m", f"chore(work-queue): {reason}")
    _git("push")


# Status(es) that mean a mutation actually changed disk, so a backup is warranted.
_BACKUP_ON = {
    "claim": ("claimed",),
    "claim-batch": ("claimed",),
    "done": ("done", "superseded"),
    "release": ("released",),
    "link": ("linked",),
    "triage": ("triaged",),
    "unblock": ("unblocked",),
}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

_CLAIM_EXIT = {
    "claimed": 0,
    "none": 2,
    "ambiguous": 3,
    "already-claimed": 4,
    "error": 5,
    "write-verification-failed": 6,
}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="work-queue lifecycle owner")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="emit JSON")
    subs = p.add_subparsers(dest="cmd")
    subs.required = True

    subs.add_parser("list", parents=[common], help="list queue/ newest-first")
    rp = subs.add_parser(
        "resolve", parents=[common], help="resolve an identifier against queue/"
    )
    rp.add_argument("identifier")
    cp = subs.add_parser(
        "claim", parents=[common], help="atomically claim a brief (queue/ -> picked/)"
    )
    cp.add_argument("identifier")
    cp.add_argument("--by", default=None, help="claiming-agent label")
    bp = subs.add_parser(
        "claim-batch",
        parents=[common],
        help="claim a primary brief plus related companions in one batch",
    )
    bp.add_argument("primary")
    bp.add_argument("companions", nargs="*")
    bp.add_argument("--by", default=None, help="claiming-agent label")
    dp = subs.add_parser("done", parents=[common], help="mark a picked brief done")
    dp.add_argument("identifier")
    mode = dp.add_mutually_exclusive_group()
    mode.add_argument(
        "--planning-only",
        action="store_true",
        help="explicitly stop a Route-C brief after planning/specification",
    )
    mode.add_argument(
        "--implementation-complete",
        action="store_true",
        help="mark a Route-C brief done after inline Route-D implementation",
    )
    mode.add_argument(
        "--superseded-by",
        default=None,
        dest="superseded_by",
        help="close as superseded by BRIEF-ID (e.g. absorbed into a consolidated "
        "wrapper): stamps status: superseded + superseded-by:, not a shipping "
        "closure -- neither the Route-C gate nor the consolidation-evidence gate "
        "applies",
    )
    dp.add_argument(
        "--note",
        default=None,
        help="append a ## Closure Note section to the brief body before closing it",
    )
    dp.add_argument(
        "--run",
        default=None,
        help="with --implementation-complete: run record path to verify "
        "instead of inspecting --note (must have reached a PR-owning "
        "finish() state)",
    )
    dp.add_argument(
        "--by",
        default=None,
        help="caller identity; rejected if it mismatches the brief's claimed-by",
    )
    dp.add_argument(
        "--force",
        action="store_true",
        help="override an ownership mismatch and close the brief anyway",
    )
    dp.add_argument(
        "--triaged-to",
        default=None,
        dest="triaged_to",
        help="stamp triaged-to: frontmatter (e.g. a target change id or landed PR URL)",
    )
    dp.add_argument(
        "--triaged",
        action="store_true",
        help="close as a queue-triage verdict (e.g. stale-close): the Route-C "
        "planning/implementation decision gate does not apply",
    )
    dp.add_argument(
        "--duplicate-of",
        default=None,
        dest="duplicate_of",
        help="close as a duplicate of BRIEF-ID: stamps duplicate-of:, and neither "
        "the Route-C gate nor the consolidation-evidence gate applies (sub-items "
        "are carried by the surviving brief)",
    )
    sp = subs.add_parser(
        "release", parents=[common], help="return a picked brief to the queue"
    )
    sp.add_argument("identifier")
    sp.add_argument(
        "--next-check-after",
        default=None,
        metavar="ISO-DATE",
        help="suppress auto-pick/picker eligibility until this date (still blocked upstream)",
    )
    sp.add_argument(
        "--by",
        default=None,
        help="caller identity; rejected if it mismatches the brief's claimed-by",
    )
    sp.add_argument(
        "--force",
        action="store_true",
        help="override an ownership mismatch and release the brief anyway",
    )
    lp = subs.add_parser(
        "link",
        parents=[common],
        help="link two briefs as related (symmetric, idempotent)",
    )
    lp.add_argument("id_a")
    lp.add_argument("id_b")

    tp = subs.add_parser(
        "triage", parents=[common], help="classify a brief for release scoping"
    )
    tp.add_argument("identifier")
    tp.add_argument("value", choices=VALID_TRIAGE + ("clear",))

    up = subs.add_parser(
        "unblock",
        parents=[common],
        help="clear a brief's blocked-on: external blocker (no-op when absent)",
    )
    up.add_argument("identifier")

    args = p.parse_args(argv)

    if args.cmd == "list":
        result = list_queue()
    elif args.cmd == "resolve":
        result = resolve(args.identifier, queue_dir())
    elif args.cmd == "claim":
        result = claim(args.identifier, by=args.by)
    elif args.cmd == "claim-batch":
        result = claim_batch(args.primary, args.companions, by=args.by)
    elif args.cmd == "done":
        result = done(
            args.identifier,
            planning_only=args.planning_only,
            implementation_complete=args.implementation_complete,
            note=args.note,
            run=args.run,
            by=args.by,
            force=args.force,
            triaged_to=args.triaged_to,
            triaged=args.triaged,
            duplicate_of=args.duplicate_of,
            superseded_by=args.superseded_by,
        )
    elif args.cmd == "link":
        result = link(args.id_a, args.id_b)
    elif args.cmd == "triage":
        result = set_triage(args.identifier, args.value)
    elif args.cmd == "unblock":
        result = unblock(args.identifier)
    else:
        result = release(
            args.identifier,
            next_check_after=args.next_check_after,
            by=args.by,
            force=args.force,
        )

    if args.json:
        print(json.dumps(result))
    else:
        _print_human(args.cmd, result)

    if result.get("status") in _BACKUP_ON.get(args.cmd, ()):
        target = result.get("path") or (result.get("paths") or [None])[0]
        _git_backup(f"{args.cmd} {Path(target).stem}".strip() if target else args.cmd)

    if args.cmd in ("claim", "claim-batch"):
        return _CLAIM_EXIT.get(result["status"], 5)
    if result.get("status") in (
        "none",
        "ambiguous",
        "error",
        "write-verification-failed",
        "awaiting_implementation_decision",
        "unverified_reverification_claim",
        "unverified_consolidation_closure",
        "ownership-mismatch",
    ):
        return 1
    return 0


def _dependency_repair_warnings(brief: dict[str, Any]) -> list[str]:
    """Operator-facing repair warnings for one `list_queue()` brief entry.

    Only unresolvable references produce a warning: a `malformed` value can
    never be satisfied by waiting, and an `ambiguous` one resolves to more than
    one brief. An `active` prerequisite is ordinary blocking, so it emits
    nothing. The malformed warning quotes the raw stored value with `repr()` so
    embedded commas and trailing whitespace stay visible and unambiguous.
    """
    warnings: list[str] = []
    for entry in brief.get("dependency_diagnostics") or []:
        state = entry.get("state")
        if state == "malformed":
            warnings.append(
                f"⚠ {brief['filename']}: malformed blocked-by reference "
                f"{entry['raw']!r} -- repair the brief's frontmatter "
                "(one prerequisite per list item)"
            )
        elif state == "ambiguous":
            warnings.append(
                f"⚠ {brief['filename']}: ambiguous blocked-by reference "
                f"{entry['raw']!r} -- matches "
                f"{', '.join(entry.get('candidates') or [])}"
            )
    return warnings


def _print_human(cmd: str, result: dict[str, Any]) -> None:
    if cmd == "list":
        ready = [
            b
            for b in result["briefs"]
            if not b.get("blocked") and not b.get("not_yet_due")
        ]
        blocked = [b for b in result["briefs"] if b.get("blocked")]
        not_yet_due = [
            b for b in result["briefs"] if b.get("not_yet_due") and not b.get("blocked")
        ]
        if not ready and not blocked and not not_yet_due:
            print("Queue is empty.")
        for i, b in enumerate(ready, 1):
            print(f"{i}. {b['filename']}  focus: {b['focus']}")
        if blocked:
            print("\n[blocked — waiting on prerequisites]")
            for b in blocked:
                print(f"  {b['filename']}  focus: {b['focus']}")
                if b.get("blocked_on"):
                    print(f"    blocked-on: {b['blocked_on']}")
                for entry in _dependency_repair_warnings(b):
                    print(f"    {entry}")
        if not_yet_due:
            print("\n[watching — not due for recheck yet]")
            for b in not_yet_due:
                print(f"  {b['filename']}  focus: {b['focus']}")
        return
    status = result["status"]
    if status in ("match", "claimed", "done", "superseded", "released", "triaged"):
        print(f"{status}: {result.get('path') or result['candidates'][0]}")
        for comp in result.get("companions") or []:
            print(
                f"  companion {comp['identifier']}: {comp['status']}"
                + (f" -> {comp['path']}" if comp.get("path") else "")
            )
    elif status in ("unblocked", "nothing-to-clear"):
        cleared = "true" if result.get("cleared") else "false"
        print(f"{status}: {result.get('id')} (cleared: {cleared}) {result.get('path')}")
    elif status == "linked":
        paths = result.get("paths", [])
        if len(paths) >= 2:
            print(f"linked: {paths[0]} <-> {paths[1]}")
        else:
            print("linked")
    elif status == "ambiguous":
        print("ambiguous -- candidates:")
        for c in result["candidates"]:
            print(f"  {c}")
    elif status == "already-claimed":
        print("already claimed by another session -- re-list and pick another.")
    elif status == "none":
        print("none: no matching brief found")
    elif status == "write-verification-failed":
        print(
            f"write verification failed (rolled back): {result.get('error')}",
            file=sys.stderr,
        )
    else:
        print(f"error: {result.get('error')}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
