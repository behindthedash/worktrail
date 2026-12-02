"""Tests for the OpenSpec `TaskSource`.

Includes a live round-trip against the real `openspec` CLI when it is installed
(skipped otherwise). Fixture-only coverage would prove we parse our own idea of
the format; the point of contention in the design was whether OpenSpec accepts
checkboxes written by something other than `/opsx:apply`, and only the real CLI
can answer that.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from worktrail.taskformats.openspec import schema as os_schema
from worktrail.taskformats.openspec.source import OpenSpecTaskSource

TASKS_MD = textwrap.dedent(
    """\
    ## 1. Setup

    - [ ] 1.1 Create export module structure
    - [ ] 1.2 Add CSV encoder dependency

    ## 2. Core Implementation

    - [x] 2.1 Implement export function
    - [ ] 2.2 Add endpoint wiring
    """
)


def _change(
    tmp_path: Path, change_id: str = "add-export", tasks: str = TASKS_MD
) -> Path:
    d = tmp_path / "openspec" / "changes" / change_id
    d.mkdir(parents=True)
    (d / "tasks.md").write_text(tasks)
    return tmp_path


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #
def test_parses_ids_titles_groups_and_status():
    parsed = os_schema.parse_tasks_md(TASKS_MD)
    assert [t.id for t in parsed.tasks] == ["1.1", "1.2", "2.1", "2.2"]
    assert [t.group for t in parsed.tasks] == ["1", "1", "2", "2"]
    assert parsed.tasks[0].group_title == "Setup"
    assert parsed.tasks[2].group_title == "Core Implementation"
    assert parsed.tasks[0].title == "Create export module structure"
    assert parsed.tasks[2].status == os_schema.STATUS_COMPLETED
    assert parsed.tasks[3].status == os_schema.STATUS_PENDING
    assert parsed.warnings == []


def test_multi_digit_ids_parse():
    """`2.10` must not be truncated to `2.1` -- a group of ten or more tasks is
    ordinary, and a collision here would silently merge two tasks."""
    parsed = os_schema.parse_tasks_md("## 2. Big\n\n- [ ] 2.9 nine\n- [ ] 2.10 ten\n")
    assert [t.id for t in parsed.tasks] == ["2.9", "2.10"]


def test_letter_suffixed_group_and_tasks_parse():
    """A group heading may carry a single letter suffix, and its tasks carry it
    too: `## 3A.` with `3A.1`/`3A.2` is trackable, not untrackable."""
    parsed = os_schema.parse_tasks_md(
        "## 3A. Extended work\n\n- [ ] 3A.1 First extension\n- [ ] 3A.2 Second extension\n"
    )
    assert [t.id for t in parsed.tasks] == ["3A.1", "3A.2"]
    assert [t.group for t in parsed.tasks] == ["3A", "3A"]
    assert [t.group_title for t in parsed.tasks] == ["Extended work", "Extended work"]
    assert parsed.untrackable == []


MIXED_NUMERIC_AND_LETTER_MD = textwrap.dedent(
    """\
    ## 3. Base work

    - [ ] 3.1 First base
    - [ ] 3.2 Second base

    ## 3A. Extended work

    - [ ] 3A.1 First extension
    - [ ] 3A.2 Second extension
    """
)


def test_numeric_and_letter_suffixed_groups_coexist():
    parsed = os_schema.parse_tasks_md(MIXED_NUMERIC_AND_LETTER_MD)
    assert [t.id for t in parsed.tasks] == ["3.1", "3.2", "3A.1", "3A.2"]
    assert [t.group for t in parsed.tasks] == ["3", "3", "3A", "3A"]
    assert parsed.untrackable == []


def test_letter_suffixed_multi_digit_ids_are_not_truncated():
    """`3A.10` must keep its full id, exactly as `2.10` does for a numeric group."""
    parsed = os_schema.parse_tasks_md(
        "## 3A. Big\n\n- [ ] 3A.9 nine\n- [ ] 3A.10 ten\n"
    )
    assert [t.id for t in parsed.tasks] == ["3A.9", "3A.10"]


def test_letter_suffix_on_the_minor_component_is_untrackable():
    """Only the group component may carry a letter: `3.1A` has no trackable id
    and must surface as untrackable rather than parse as a truncated `3.1`."""
    parsed = os_schema.parse_tasks_md("## 3. G\n\n- [ ] 3.1A alpha\n- [ ] 3.1 fine\n")
    assert [t.id for t in parsed.tasks] == ["3.1"]
    assert [item.text for item in parsed.untrackable] == ["- [ ] 3.1A alpha"]
    assert any("not trackable" in w for w in parsed.warnings)


def test_untrackable_checkbox_is_warned_not_dropped_silently():
    """OpenSpec's own tracker ignores a checkbox with no `N.M` id. Silently
    matching that behavior would leave an author with a task that never runs and
    no way to see why."""
    parsed = os_schema.parse_tasks_md("## 1. G\n\n- [ ] no id here\n- [ ] 1.1 fine\n")
    assert [t.id for t in parsed.tasks] == ["1.1"]
    assert any("not trackable" in w for w in parsed.warnings)
    assert [(item.line_number, item.text) for item in parsed.untrackable] == [
        (3, "- [ ] no id here")
    ]


def test_all_untrackable_checkboxes_are_recorded():
    parsed = os_schema.parse_tasks_md("## 1. G\n- [ ] first\n- [x] second\n")
    assert parsed.tasks == []
    assert [item.text for item in parsed.untrackable] == ["- [ ] first", "- [x] second"]


def test_mixed_and_indented_checkboxes_only_record_top_level_untrackable():
    parsed = os_schema.parse_tasks_md(
        "## 1. G\n- [ ] 1.1 tracked\n- [ ] missing\n  - [ ] sub-item\n"
    )
    assert [task.id for task in parsed.tasks] == ["1.1"]
    assert [(item.line_number, item.text) for item in parsed.untrackable] == [
        (3, "- [ ] missing")
    ]
    assert not any("sub-item" in warning for warning in parsed.warnings)


def test_task_before_any_group_heading_is_warned():
    parsed = os_schema.parse_tasks_md("- [ ] 1.1 orphan\n")
    assert parsed.tasks[0].group == ""
    assert any("before any" in w for w in parsed.warnings)


def test_duplicate_id_is_warned_and_first_wins():
    parsed = os_schema.parse_tasks_md("## 1. G\n\n- [ ] 1.1 first\n- [ ] 1.1 second\n")
    assert [t.title for t in parsed.tasks] == ["first"]
    assert any("duplicate" in w for w in parsed.warnings)


# --------------------------------------------------------------------------- #
# load()
# --------------------------------------------------------------------------- #
def test_load_makes_tasks_sequential_within_a_group_and_groups_independent(tmp_path):
    _, tasks = OpenSpecTaskSource(_change(tmp_path)).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["1.1"]["deps"] == []
    assert by_id["1.2"]["deps"] == ["1.1"]
    # group 2 does not depend on group 1
    assert by_id["2.1"]["deps"] == []
    assert by_id["2.2"]["deps"] == ["2.1"]


def test_load_chains_letter_suffixed_group_while_numeric_group_stays_independent(
    tmp_path,
):
    """`3A` is its own group: `3A.2` chains on `3A.1`, and neither group's chain
    leaks into the other despite the shared numeric prefix."""
    _, tasks = OpenSpecTaskSource(
        _change(tmp_path, tasks=MIXED_NUMERIC_AND_LETTER_MD)
    ).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["3.1"]["deps"] == []
    assert by_id["3.2"]["deps"] == ["3.1"]
    assert by_id["3A.1"]["deps"] == []
    assert by_id["3A.2"]["deps"] == ["3A.1"]


def test_load_declares_no_file_scope(tmp_path):
    """Inventing a file scope would be worse than declaring none: an empty set
    reads as 'collides with nothing' to runnable_frontier(), so a guess would
    licence concurrent edits to the same file."""
    _, tasks = OpenSpecTaskSource(_change(tmp_path)).load("add-export")
    assert all(t["files"] == [] for t in tasks)


def test_load_missing_change_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        OpenSpecTaskSource(tmp_path).load("nope")


DECLARED_FILES_MD = textwrap.dedent(
    """\
    ## 1. Setup

    - [ ] 1.1 Create export module structure
      files: src/export/__init__.py, src/export/csv.py
    - [ ] 1.2 Add CSV encoder dependency
    """
)


def test_load_carries_declared_files_into_task_dict(tmp_path):
    """The declaration reaches `task["files"]` through `load()`, not just the
    parser -- the adapter is the seam `compile.py` reads scope through."""
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=DECLARED_FILES_MD)).load(
        "add-export"
    )
    by_id = {t["id"]: t for t in tasks}
    assert by_id["1.1"]["files"] == ["src/export/__init__.py", "src/export/csv.py"]
    # a task with no continuation line still carries an empty list
    assert by_id["1.2"]["files"] == []


LETTER_SUFFIXED_FILES_MD = textwrap.dedent(
    """\
    ## 3A. Extended work

    - [ ] 3A.1 First extension
      files: src/ext.py, tests/test_ext.py
    - [ ] 3A.2 Second extension
    """
)


def test_files_continuation_still_attaches_to_a_letter_suffixed_task(tmp_path):
    """Continuation-line parsing inherits the id grammar: an indented `files:`
    under `3A.1` attaches to it, and the next `3A.2` line ends the window."""
    _, tasks = OpenSpecTaskSource(
        _change(tmp_path, tasks=LETTER_SUFFIXED_FILES_MD)
    ).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["3A.1"]["files"] == ["src/ext.py", "tests/test_ext.py"]
    assert by_id["3A.2"]["files"] == []


NO_PATHS_DECLARED_MD = textwrap.dedent(
    """\
    ## 1. Setup

    - [ ] 1.1 Create export module structure
      files:
    """
)


def test_load_surfaces_empty_files_declaration_as_a_frontmatter_warning(tmp_path):
    """A `files:` line naming no paths must not raise -- it rides the same
    `frontmatter_warnings` list every task dict already carries."""
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=NO_PATHS_DECLARED_MD)).load(
        "add-export"
    )
    task = tasks[0]
    assert task["files"] == []
    assert any("names no paths" in w for w in task["frontmatter_warnings"])


DUPLICATE_FILES_DECLARED_MD = textwrap.dedent(
    """\
    ## 1. Setup

    - [ ] 1.1 Create export module structure
      files: src/export/__init__.py
      files: src/export/csv.py
    """
)


def test_load_surfaces_duplicate_files_declaration_as_a_frontmatter_warning(tmp_path):
    """A second `files:` line under the same task is tolerated, not fatal: the
    first declaration wins and the collision is reported via
    `frontmatter_warnings`."""
    _, tasks = OpenSpecTaskSource(
        _change(tmp_path, tasks=DUPLICATE_FILES_DECLARED_MD)
    ).load("add-export")
    task = tasks[0]
    assert task["files"] == ["src/export/__init__.py"]
    assert any("more than one" in w for w in task["frontmatter_warnings"])


REVIEW_SKIP_MD = textwrap.dedent(
    """\
    ## 1. Setup

    - [ ] 1.1 Create export module structure
      review: skip
    - [ ] 1.2 Add CSV encoder dependency
    """
)


def test_load_carries_review_skip_onto_task_dict(tmp_path):
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=REVIEW_SKIP_MD)).load(
        "add-export"
    )
    by_id = {t["id"]: t for t in tasks}
    assert by_id["1.1"]["review"] == "skip"
    assert "review" not in by_id["1.2"]


def test_live_review_exempt_true_for_review_skip_task(tmp_path):
    from worktrail.orchestrator import live

    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=REVIEW_SKIP_MD)).load(
        "add-export"
    )
    by_id = {t["id"]: t for t in tasks}
    assert live._review_exempt(by_id["1.1"]) is True
    assert live._review_exempt(by_id["1.2"]) is False


# --------------------------------------------------------------------------- #
# paths + guards
# --------------------------------------------------------------------------- #
def test_every_task_resolves_to_the_single_tasks_md(tmp_path):
    src = OpenSpecTaskSource(_change(tmp_path))
    assert src.task_file_path("1.1", "add-export") == src.task_file_path(
        "2.2", "add-export"
    )
    assert src.task_file_path("1.1", "add-export").name == "tasks.md"


def test_spec_root_prefix_guards_the_whole_openspec_tree(tmp_path):
    """FORBIDDEN_WORKER_PATH_PREFIXES is built from this. Returning
    `openspec/changes/` would leave `openspec/specs/` (the merged, archived
    source of truth) writable by a worker."""
    assert OpenSpecTaskSource(tmp_path).spec_root_prefix() == "openspec/"


# --------------------------------------------------------------------------- #
# mark_status
# --------------------------------------------------------------------------- #
def test_mark_status_ticks_only_the_named_task(tmp_path):
    root = _change(tmp_path)
    src = OpenSpecTaskSource(root)
    assert src.mark_status("1.1", "completed", spec_ref="add-export") is True
    text = (root / "openspec/changes/add-export/tasks.md").read_text()
    assert "- [x] 1.1 Create export module structure" in text
    assert "- [ ] 1.2 Add CSV encoder dependency" in text  # untouched


def test_mark_status_ticks_exactly_the_letter_suffixed_line(tmp_path):
    root = _change(tmp_path, tasks=MIXED_NUMERIC_AND_LETTER_MD)
    p = root / "openspec/changes/add-export/tasks.md"
    before = p.read_text()
    src = OpenSpecTaskSource(root)
    assert src.mark_status("3A.1", "completed", spec_ref="add-export") is True
    after = p.read_text()
    assert sum(1 for a, b in zip(before, after) if a != b) == 1
    assert "- [x] 3A.1 First extension" in after
    assert "- [ ] 3A.2 Second extension" in after
    assert "- [ ] 3.1 First base" in after
    assert "- [ ] 3.2 Second base" in after


def test_mark_status_is_idempotent_and_reports_no_change(tmp_path):
    src = OpenSpecTaskSource(_change(tmp_path))
    assert (
        src.mark_status("2.1", "completed", spec_ref="add-export") is False
    )  # already [x]


def test_mark_status_ignores_non_terminal_statuses(tmp_path):
    """Intermediate run states live in the journal; a checkbox cannot hold them."""
    root = _change(tmp_path)
    src = OpenSpecTaskSource(root)
    assert src.mark_status("1.1", "reviewing", spec_ref="add-export") is False
    assert "- [ ] 1.1" in (root / "openspec/changes/add-export/tasks.md").read_text()


def test_mark_status_requires_spec_ref(tmp_path):
    with pytest.raises(ValueError):
        OpenSpecTaskSource(tmp_path).mark_status("1.1", "completed")


def test_write_back_changes_exactly_one_character(tmp_path):
    """tasks.md lands in a PR diff. A full re-render would turn a one-character
    state change into review noise and risk dropping unmodelled content."""
    root = _change(tmp_path)
    p = root / "openspec/changes/add-export/tasks.md"
    before = p.read_text()
    OpenSpecTaskSource(root).mark_status("1.1", "completed", spec_ref="add-export")
    after = p.read_text()
    assert len(before) == len(after)
    assert sum(1 for a, b in zip(before, after) if a != b) == 1


# --------------------------------------------------------------------------- #
# validate_dependencies
# --------------------------------------------------------------------------- #
def test_validate_dependencies_no_diagnostic_for_a_resolving_dep(tmp_path):
    src = OpenSpecTaskSource(tmp_path)
    tasks = [{"id": "1.1", "deps": []}, {"id": "1.2", "deps": ["1.1"]}]
    assert src.validate_dependencies("add-export", tasks) == []


def test_validate_dependencies_flags_unresolved_same_spec_dep(tmp_path):
    src = OpenSpecTaskSource(tmp_path)
    tasks = [{"id": "1.1", "deps": []}, {"id": "1.2", "deps": ["1.1", "9.9"]}]
    diagnostics = src.validate_dependencies("add-export", tasks)
    assert len(diagnostics) == 1
    assert "1.2" in diagnostics[0]
    assert "9.9" in diagnostics[0]


def test_validate_dependencies_on_a_loaded_change_has_no_diagnostics(tmp_path):
    """`load()`'s own sequential-within-group deps must always resolve --
    round-tripping through the real loader is the case the same-spec check
    exists to keep clean."""
    src = OpenSpecTaskSource(_change(tmp_path))
    _, tasks = src.load("add-export")
    assert src.validate_dependencies("add-export", tasks) == []


def test_validate_dependencies_reports_decision_refs_unsupported(tmp_path):
    src = OpenSpecTaskSource(tmp_path)
    tasks = [{"id": "1.1", "deps": [], "decision-refs": ["D1"]}]
    diagnostics = src.validate_dependencies("add-export", tasks)
    assert len(diagnostics) == 1
    assert "1.1" in diagnostics[0]
    assert "decision-refs unsupported" in diagnostics[0]


def test_validate_dependencies_ignores_tasks_without_decision_refs(tmp_path):
    src = OpenSpecTaskSource(tmp_path)
    tasks = [{"id": "1.1", "deps": []}]
    assert src.validate_dependencies("add-export", tasks) == []


# --------------------------------------------------------------------------- #
# external dependencies
# --------------------------------------------------------------------------- #
def test_resolve_external_dependency_across_changes(tmp_path):
    root = _change(tmp_path)
    _change(root, "add-import", "## 1. G\n\n- [x] 1.1 done\n- [ ] 1.2 pending\n")
    src = OpenSpecTaskSource(root)
    assert src.resolve_external_dependency("add-import/1.1")["satisfied"] is True
    assert src.resolve_external_dependency("add-import/1.2")["satisfied"] is False
    assert (
        src.resolve_external_dependency("add-import/9.9")["reason"] == "task not found"
    )
    assert (
        src.resolve_external_dependency("nope/1.1")["reason"]
        == "change folder not found"
    )
    assert src.resolve_external_dependency("malformed")["reason"] == "malformed"


def test_resolve_external_dependency_rejects_traversal(tmp_path):
    src = OpenSpecTaskSource(_change(tmp_path))
    assert src.resolve_external_dependency("../../etc/1.1")["resolved"] is False


# --------------------------------------------------------------------------- #
# live CLI round-trip
# --------------------------------------------------------------------------- #
openspec_cli = pytest.mark.skipif(
    shutil.which("openspec") is None, reason="openspec CLI not installed"
)


@openspec_cli
def test_archive_accepts_checkboxes_this_adapter_wrote(tmp_path):
    """The load-bearing assumption of the whole design: worktrail replaces
    `/opsx:apply` and hands back to `openspec archive`. If archive only trusted
    ticks written by its own apply step, the orchestrator could not drive an
    OpenSpec change at all.
    """
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["openspec", "init", "--tools", "none"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    d = tmp_path / "openspec" / "changes" / "add-export"
    (d / "specs" / "data-export").mkdir(parents=True)
    (d / "proposal.md").write_text(
        "## Why\n\nOperators need CSV export because manual extraction is slow, "
        "error-prone, and does not scale to recurring reporting needs.\n\n"
        "## What Changes\n\n- Add a CSV export endpoint\n\n"
        "## Capabilities\n\n**New Capabilities**\n- `data-export`\n\n"
        "## Impact\n\nNew module `src/export/`.\n"
    )
    (d / "design.md").write_text("## Approach\n\nStream rows through a CSV encoder.\n")
    (d / "specs" / "data-export" / "spec.md").write_text(
        "## ADDED Requirements\n\n### Requirement: CSV export\n"
        "The system SHALL export a dataset as CSV.\n\n"
        "#### Scenario: Export succeeds\n"
        "- **WHEN** a user requests an export\n- **THEN** a CSV file is returned\n"
    )
    (d / "tasks.md").write_text(TASKS_MD)

    src = OpenSpecTaskSource(tmp_path)
    _, tasks = src.load("add-export")
    for t in tasks:
        src.mark_status(t["id"], "completed", spec_ref="add-export")

    r = subprocess.run(
        ["openspec", "archive", "add-export", "--yes"],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr or r.stdout
    # archive reports completion from the checkboxes THIS adapter wrote
    assert "Task status: ✓ Complete" in r.stdout, r.stdout
    assert not (tmp_path / "openspec/changes/add-export").exists()
    assert list((tmp_path / "openspec/changes/archive").glob("*-add-export"))
    # the delta was merged into the durable spec
    assert (tmp_path / "openspec/specs/data-export/spec.md").is_file()


@openspec_cli
def test_parser_agrees_with_the_shipped_schema_template(tmp_path):
    """Guards against OpenSpec changing its own tasks format under us: parse the
    template the installed CLI actually resolves, not a copy pinned in this repo."""
    r = subprocess.run(
        ["openspec", "templates", "--json"],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        pytest.skip("openspec templates --json unavailable")
    try:
        paths = json.loads(r.stdout)
    except json.JSONDecodeError:
        pytest.skip("openspec templates --json not machine-readable in this version")
    entry = paths.get("tasks") if isinstance(paths, dict) else None
    # 1.6.0 reports {"tasks": {"path": ..., "source": ...}}; tolerate a bare string too.
    tasks_template = entry.get("path") if isinstance(entry, dict) else entry
    if not tasks_template or not Path(tasks_template).is_file():
        pytest.skip("tasks template path not reported")
    parsed = os_schema.parse_tasks_md(Path(tasks_template).read_text())
    assert [t.id for t in parsed.tasks] == ["1.1", "1.2", "2.1", "2.2"]
    assert [t.group for t in parsed.tasks] == ["1", "1", "2", "2"]


# --------------------------------------------------------------------------- #
# task kind via leading [tag]
# --------------------------------------------------------------------------- #
TAGGED = textwrap.dedent(
    """\
    ## 1. Implementation

    - [ ] 1.1 [TASK-001] Build the thing
    - [ ] 1.2 [TASK-002] Build the other thing

    ## 2. Independent

    - [ ] 2.1 [TASK-008] Unrelated work

    ## 3. Verification and cleanup

    - [ ] 3.1 [TASK-013] [e2e] Verify the journey
    - [ ] 3.2 [TASK-014] [cleanup] Tidy up
    """
)


def test_kind_is_recovered_from_a_leading_tag(tmp_path):
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAGGED)).load("add-export")
    kinds = {t["id"]: t["kind"] for t in tasks}
    assert kinds == {
        "1.1": "impl",
        "1.2": "impl",
        "2.1": "impl",
        "3.1": "e2e",
        "3.2": "cleanup",
    }


def test_tag_is_stripped_from_the_title(tmp_path):
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAGGED)).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["3.1"]["title"] == "Verify the journey"
    assert by_id["3.1"]["tags"] == ["TASK-013", "e2e"]


def test_tail_tasks_are_held_out_of_the_fan_out(tmp_path):
    """The gap this closes. Without `kind`, e2e/cleanup land in an independent
    section and get dispatched in PARALLEL with the implementation they exist to
    verify. Found during the first real devkit->OpenSpec conversion (spec 080),
    where the adapter reported every task as `impl` and detected no tail at all.
    """
    from worktrail.orchestrator import coordinator

    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAGGED)).load("add-export")
    held = set(coordinator.tail_held_out_task_ids(tasks))
    assert held == {"3.1", "3.2"}


def test_tail_depends_on_every_preceding_non_tail_task(tmp_path):
    """Sections read as independent, so a tail task needs explicit edges to
    every earlier implementation task — including ones in *other* sections."""
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAGGED)).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["3.1"]["deps"] == ["1.1", "1.2", "2.1"]
    # ...and cleanup follows e2e via the normal within-section chain
    assert "3.1" in by_id["3.2"]["deps"]


def test_untagged_tasks_keep_section_independence(tmp_path):
    """Only tail kinds get cross-section edges; ordinary sections stay parallel."""
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAGGED)).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["2.1"]["deps"] == []


def test_multiple_kind_tags_warn_and_take_the_first(tmp_path):
    md = "## 1. G\n\n- [ ] 1.1 [e2e] [cleanup] Ambiguous\n"
    parsed = os_schema.parse_tasks_md(md)
    assert parsed.tasks[0].kind == "e2e"
    assert any("multiple kind tags" in w for w in parsed.warnings)


TAIL_FIRST_IN_GROUP = textwrap.dedent(
    """\
    ## 1. Provider setup

    - [ ] 1.1 [cleanup] Create Turnstile account (no repo files)
    - [ ] 1.2 Wire up the Turnstile secret
    - [ ] 1.3 Add the client-side widget
    """
)


def test_impl_task_baseline_dep_skips_a_tail_kind_predecessor(tmp_path):
    """A tail-kind (e2e/cleanup) task that happens to be first in its group must
    not become the baseline `deps` anchor for the impl tasks that follow it.

    `runnable_frontier()` never dispatches a tail-kind task during the main
    fan-out (`coordinator.py`'s `tail_ids` skip) -- it only runs in the later,
    strictly-serialized tail phase, once every non-tail task is already
    terminal. If an impl task's own baseline dep still points at that tail
    task, `deps` can never be satisfied during the fan-out: the impl task
    waits on the tail task, and the tail task waits on the impl task (plus
    every other non-tail task) to finish first -- a permanent deadlock that
    quarantines the whole group. Repro: worktrail's own gracefully-giving-back
    run full-1787585323, group "1. Provider setup".
    """
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=TAIL_FIRST_IN_GROUP)).load(
        "add-export"
    )
    by_id = {t["id"]: t for t in tasks}
    assert by_id["1.1"]["kind"] == "cleanup"
    assert by_id["1.2"]["deps"] == []
    # the next impl task still chains off the nearest non-tail sibling
    assert by_id["1.3"]["deps"] == ["1.2"]


# --------------------------------------------------------------------------- #
# inline `depends:` declarations
# --------------------------------------------------------------------------- #
DECLARED_DEPENDS = textwrap.dedent(
    """\
    ## 1. Schema

    - [ ] 1.1 Parse depends line
    - [ ] 1.2 Union depends into deps
      depends: 1.1

    ## 2. Compile

    - [ ] 2.1 Infer import edges
      depends: 1.2
    - [ ] 2.2 Wire inference into compile
      depends: 1.1, 2.1
    """
)


def test_load_unions_cross_group_depends_with_baseline_predecessor(tmp_path):
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=DECLARED_DEPENDS)).load(
        "add-export"
    )
    by_id = {t["id"]: t for t in tasks}
    # cross-group declaration alongside the baseline within-group predecessor
    assert by_id["2.2"]["deps"] == ["1.1", "2.1"]
    # a first-in-group task has no baseline; its declaration stands alone
    assert by_id["2.1"]["deps"] == ["1.2"]
    # a declaration that repeats the baseline predecessor does not duplicate it
    assert by_id["1.2"]["deps"] == ["1.1"]


def test_load_tail_task_keeps_declared_extra_dependency(tmp_path):
    md = textwrap.dedent(
        """\
        ## 1. Impl

        - [ ] 1.1 Build it

        ## 2. Verify

        - [ ] 2.1 Something else
        - [ ] 2.2 [e2e] Check it
          depends: 1.1, 3.1

        ## 3. Docs

        - [ ] 3.1 Write docs
        """
    )
    _, tasks = OpenSpecTaskSource(_change(tmp_path, tasks=md)).load("add-export")
    by_id = {t["id"]: t for t in tasks}
    assert by_id["2.2"]["kind"] == "e2e"
    # baseline: preceding non-tail tasks (1.1, 2.1) plus the declared 3.1, no dupes
    assert by_id["2.2"]["deps"] == ["1.1", "2.1", "3.1"]


def test_validate_dependencies_reports_declared_id_naming_no_task(tmp_path):
    md = textwrap.dedent(
        """\
        ## 1. Impl

        - [ ] 1.1 Build it
          depends: 9.9
        """
    )
    src = OpenSpecTaskSource(_change(tmp_path, tasks=md))
    _, tasks = src.load("add-export")
    assert tasks[0]["deps"] == ["9.9"]
    diagnostics = src.validate_dependencies("add-export", tasks)
    assert len(diagnostics) == 1
    assert diagnostics[0].startswith("1.1 — unresolved same-spec dependency '9.9'")
