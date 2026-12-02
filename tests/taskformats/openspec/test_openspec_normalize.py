from pathlib import Path

import pytest

from worktrail.taskformats.openspec.normalize import (
    AmbiguousTaskIdError,
    main,
    normalize_untrackable_task_ids,
)


def test_assigns_group_ids_above_existing_suffix_without_renumbering():
    text = (
        "## 1. First\n- [ ] missing\n- [ ] 1.4 existing\n"
        "## 2. Second\n- [x] 2.1 done\n- [ ] missing too\n"
    )
    assert normalize_untrackable_task_ids(text) == (
        "## 1. First\n- [ ] 1.5 missing\n- [ ] 1.4 existing\n"
        "## 2. Second\n- [x] 2.1 done\n- [ ] 2.2 missing too\n"
    )


def test_preserves_state_continuations_and_unrelated_bytes():
    text = "lead\r\n## 3. Group\r\n- [x] Keep me\r\n  files: src/a.py\r\n"
    assert normalize_untrackable_task_ids(text) == (
        "lead\r\n## 3. Group\r\n- [x] 3.1 Keep me\r\n  files: src/a.py\r\n"
    )


def test_leaves_ungrouped_checkboxes_unchanged_and_is_idempotent():
    text = "- [ ] orphan\n## 1. Group\n- [ ] item\n"
    normalized = normalize_untrackable_task_ids(text)
    assert normalized == "- [ ] orphan\n## 1. Group\n- [ ] 1.1 item\n"
    assert normalize_untrackable_task_ids(normalized) == normalized


def test_letter_suffixed_group_with_no_existing_ids_starts_at_one():
    text = "## 3A. Extended\n- [ ] first\n- [ ] second\n"
    assert normalize_untrackable_task_ids(text) == (
        "## 3A. Extended\n- [ ] 3A.1 first\n- [ ] 3A.2 second\n"
    )


def test_letter_suffixed_group_continues_above_existing_ids_without_renumbering():
    text = (
        "## 3A. Extended\n"
        "- [ ] 3A.2 existing\n"
        "- [ ] 3A.7 also existing\n"
        "- [ ] missing\n"
    )
    assert normalize_untrackable_task_ids(text) == (
        "## 3A. Extended\n"
        "- [ ] 3A.2 existing\n"
        "- [ ] 3A.7 also existing\n"
        "- [ ] 3A.8 missing\n"
    )


def test_fully_letter_suffixed_file_normalizes_to_itself():
    text = (
        "## 1A. Extension\n- [ ] 1A.1 first\n- [x] 1A.2 second\n"
        "## 3B. More\n- [ ] 3B.10 tenth\n"
    )
    assert normalize_untrackable_task_ids(text) == text


def test_numeric_and_letter_suffixed_groups_keep_separate_sequences():
    text = (
        "## 1. First\n"
        "- [ ] 1.1 existing\n"
        "- [ ] missing\n"
        "## 1A. Extended\n"
        "- [ ] 1A.1 existing\n"
        "- [ ] missing too\n"
    )
    assert normalize_untrackable_task_ids(text) == (
        "## 1. First\n"
        "- [ ] 1.1 existing\n"
        "- [ ] 1.2 missing\n"
        "## 1A. Extended\n"
        "- [ ] 1A.1 existing\n"
        "- [ ] 1A.2 missing too\n"
    )


def test_letter_suffixed_id_does_not_advance_numeric_group():
    text = "## 1. First\n- [ ] 1A.1 other group\n- [ ] missing\n"
    assert normalize_untrackable_task_ids(text) == (
        "## 1. First\n- [ ] 1A.1 other group\n- [ ] 1.1 missing\n"
    )


@pytest.mark.parametrize("ambiguous", ["3.1A gamma", "3.1.2 nested"])
def test_ambiguous_id_like_text_raises_before_rewriting(ambiguous):
    text = f"## 3. Group\n- [ ] fixable\n- [ ] {ambiguous}\n"
    with pytest.raises(AmbiguousTaskIdError):
        normalize_untrackable_task_ids(text)


@pytest.mark.parametrize("ambiguous", ["3.1A gamma", "3.1.2 nested"])
def test_cli_refuses_ambiguous_id_like_text_without_writing(
    tmp_path: Path, capsys, ambiguous
):
    tasks = tmp_path / "tasks.md"
    # CRLF bytes: `read_text()` translates CRLF to LF, so it would hide a
    # rewrite that only changed line endings. Compare the raw bytes instead.
    original = f"## 3. Group\r\n- [ ] {ambiguous}\r\n".encode()
    tasks.write_bytes(original)
    assert main([str(tasks)]) == 2
    assert tasks.read_bytes() == original
    assert "line 2" in capsys.readouterr().err


def test_cli_check_refuses_ambiguous_id_like_text(tmp_path: Path, capsys):
    tasks = tmp_path / "tasks.md"
    original = b"## 3. Group\r\n- [ ] 3.1A gamma\r\n"
    tasks.write_bytes(original)
    assert main([str(tasks), "--check"]) == 2
    assert tasks.read_bytes() == original
    assert "line 2" in capsys.readouterr().err


def test_cli_does_not_write_fixable_sibling_when_ambiguous_line_present(
    tmp_path: Path,
):
    tasks = tmp_path / "tasks.md"
    original = b"## 3. Group\r\n- [ ] fixable\r\n- [ ] 3.1.2 nested\r\n"
    tasks.write_bytes(original)
    assert main([str(tasks)]) == 2
    assert tasks.read_bytes() == original


def test_letter_suffixed_id_does_not_trigger_refusal(tmp_path: Path):
    text = "## 3A. Extended\n- [ ] 3A.1 first\n- [ ] second\n"
    assert normalize_untrackable_task_ids(text) == (
        "## 3A. Extended\n- [ ] 3A.1 first\n- [ ] 3A.2 second\n"
    )
    tasks = tmp_path / "tasks.md"
    tasks.write_text(text, encoding="utf-8")
    assert main([str(tasks)]) == 0


def test_ungrouped_id_like_checkbox_still_writes_fixable_lines(tmp_path: Path, capsys):
    tasks = tmp_path / "tasks.md"
    original = "- [ ] 3.1A orphan\n## 3. Group\n- [ ] no id\n"
    tasks.write_text(original, encoding="utf-8")
    assert main([str(tasks)]) == 0
    assert tasks.read_text(encoding="utf-8") == (
        "- [ ] 3.1A orphan\n## 3. Group\n- [ ] 3.1 no id\n"
    )
    assert "line 1" in capsys.readouterr().out


def test_cli_default_rewrites_change_directory_and_check_is_read_only(
    tmp_path: Path, capsys
):
    change = tmp_path / "change"
    change.mkdir()
    tasks = change / "tasks.md"
    original = "## 1. Group\n- [ ] no id\n"
    tasks.write_text(original, encoding="utf-8")

    assert main([str(change), "--check"]) == 1
    assert tasks.read_text(encoding="utf-8") == original
    assert "line 2" in capsys.readouterr().out

    assert main([str(change)]) == 0
    normalized = "## 1. Group\n- [ ] 1.1 no id\n"
    assert tasks.read_text(encoding="utf-8") == normalized
    assert main([str(tasks), "--check"]) == 0


def test_cli_check_reports_ungrouped_checkbox_without_writing(tmp_path: Path, capsys):
    tasks = tmp_path / "tasks.md"
    original = "- [ ] orphan\n"
    tasks.write_text(original, encoding="utf-8")
    assert main([str(tasks), "--check"]) == 1
    assert tasks.read_text(encoding="utf-8") == original
    assert "line 1" in capsys.readouterr().out
