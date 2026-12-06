#!/usr/bin/env python3
"""Tests for work_queue.py -- the work-queue lifecycle owner.

Run: python3 -m pytest tests/workqueue/test_work_queue.py -q
"""

from __future__ import annotations

import datetime
import importlib
import io
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worktrail.conductor import compile as runplan_compile
from worktrail.conductor import runplan
from worktrail.shared.brief_frontmatter import is_canonical_style, serialize_frontmatter
from worktrail.workqueue import work_queue as q


def _brief(
    focus: str,
    brief_id: str = "",
    extra: str = "",
    blocked_by: list | None = None,
    related: list | None = None,
) -> str:
    fm = [f"focus: {focus}", "status: queued"]
    if brief_id:
        fm.append(f"id: {brief_id}")
    if extra:
        fm.append(extra)
    if blocked_by:
        fm.append("blocked-by:")
        for dep in blocked_by:
            fm.append(f"  - {dep}")
    if related:
        fm.append("related:")
        for rel in related:
            fm.append(f"  - {rel}")
    return "---\n" + "\n".join(fm) + "\n---\n\n## Focus\n\n" + focus + "\n"


def _picked_brief(focus: str, status: str = "picked") -> str:
    fm = [f"focus: {focus}", f"status: {status}"]
    return "---\n" + "\n".join(fm) + "\n---\n\n## Focus\n\n" + focus + "\n"


def _write_verified_run_record(
    tmp_dir: str,
    *,
    final_status: str = "completed_and_merged",
    pr: str = "https://github.com/behindthedash/worktrail/pull/999",
    worktree: str | None = None,
) -> str:
    """A run record already stamped by run_record.py `finish()` with a
    PR-owning `final_status` and `pull_request` -- the fixture
    `_run_record_implementation_evidence_missing`'s tests verify against, in
    the same key: value format `run_record._load`/`_render` use."""
    path = Path(tmp_dir) / "run.yaml"
    lines = ["status: done", f"final_status: {final_status}", f"pull_request: {pr}"]
    if worktree:
        lines.append(f"worktree: {worktree}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _consolidated_brief(focus: str, member_ids: list, status: str = "picked") -> str:
    """A picked brief carrying a `## Consolidated from` section, mirroring
    `_build_consolidated_brief_content` in `consolidate_cluster.py`."""
    fm = [f"focus: {focus}", f"status: {status}"]
    lines = ["---", *fm, "---", "", "## Consolidated from", ""]
    lines.extend(f"- {m}" for m in member_ids)
    lines.append("")
    return "\n".join(lines)


def _a_pid_that_is_gone() -> int:
    """A pid that has certainly exited: spawn a trivial child and reap it.

    Reaped children leave no entry for `os.kill(pid, 0)` to find, and pid
    reuse would need the whole pid space to wrap within this test.
    """
    proc = subprocess.Popen(["true"])
    pid = proc.pid
    proc.wait()
    return pid


class QueueTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        os.environ["WORK_QUEUE_DIR"] = str(self.base)
        importlib.reload(q)  # pick up the env var
        self.queue = self.base / "queue"
        self.picked = self.base / "picked"
        self.queue.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        os.environ.pop("WORK_QUEUE_DIR", None)
        self._tmp.cleanup()

    def write(self, name: str, **kw):
        p = self.queue / name
        p.write_text(_brief(**kw), encoding="utf-8")
        return p


class TestLocation(QueueTestBase):
    def test_base_dir_honors_env(self):
        self.assertEqual(q.base_dir(), self.base)
        self.assertEqual(q.queue_dir(), self.base / "queue")
        self.assertEqual(q.picked_dir(), self.base / "picked")

    def test_default_is_home_work_queue(self):
        os.environ.pop("WORK_QUEUE_DIR", None)
        importlib.reload(q)
        self.assertEqual(q.base_dir(), Path("~/work-queue").expanduser())


class TestBriefKind(unittest.TestCase):
    def test_intake_when_no_seeded_from(self):
        self.assertEqual(q.brief_kind({}), "intake")

    def test_execution_when_seeded_from_present(self):
        self.assertEqual(q.brief_kind({"seeded-from": "some-source-id"}), "execution")

    def test_intake_when_seeded_from_empty(self):
        self.assertEqual(q.brief_kind({"seeded-from": ""}), "intake")

    def test_intake_for_consolidated_batch_frontmatter(self):
        """related: alone (no seeded-from) is still intake."""
        self.assertEqual(q.brief_kind({"related": ["a", "b"]}), "intake")


class TestList(QueueTestBase):
    def test_empty_and_missing(self):
        self.assertEqual(q.list_queue()["briefs"], [])
        # missing dir
        for f in self.queue.iterdir():
            f.unlink()
        self.queue.rmdir()
        self.assertEqual(q.list_queue()["briefs"], [])

    def test_focus_surfaced(self):
        self.write("20260101-000000-a.md", focus="fix the thing")
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["focus"], "fix the thing")

    def test_related_field_present(self):
        """Brief with related in frontmatter surfaces it in list_queue() (AC-004)."""
        self.write("20260101-000000-a.md", focus="some work", related=["id-a", "id-b"])
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["related"], ["id-a", "id-b"])

    def test_related_field_absent(self):
        """Brief without related field has related: [] in list_queue() (AC-004)."""
        self.write("20260101-000000-a.md", focus="some work")
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["related"], [])

    def test_related_stale_id_returned_verbatim(self):
        """Stale related IDs are returned verbatim without error (AC-005)."""
        self.write("20260101-000000-a.md", focus="some work", related=["stale-xyz-999"])
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["related"], ["stale-xyz-999"])
        self.assertFalse(briefs[0]["blocked"])

    def test_related_does_not_affect_blocked_no_blocked_by(self):
        """related set but no blocked-by -> blocked: false (AC-006)."""
        self.write("20260101-000000-a.md", focus="some work", related=["some-id"])
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["blocked"])

    def test_related_does_not_affect_blocked_with_blocked_by_in_queue(self):
        """related + blocked-by dep in queue -> blocked: true; blocked-by drives it (AC-006)."""
        self.write("20260101-000000-dep.md", focus="the dep", brief_id="dep-id")
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            related=["some-id"],
            blocked_by=["dep-id"],
        )
        briefs = {b["filename"]: b for b in q.list_queue()["briefs"]}
        self.assertTrue(briefs["20260101-000001-main.md"]["blocked"])
        self.assertEqual(briefs["20260101-000001-main.md"]["related"], ["some-id"])

    def test_related_malformed_scalar_handled_leniently(self):
        """Brief with scalar (malformed) related field is handled without error (AC-005)."""
        p = self.queue / "20260101-000000-a.md"
        p.write_text(
            "---\nfocus: some work\nstatus: queued\nrelated: not-a-list\n---\n\n## Focus\n\nsome work\n",
            encoding="utf-8",
        )
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["related"], [])

    def test_kind_intake_for_plain_handoff_brief(self):
        """A raw handoff brief with no seeded-from carries kind: intake."""
        self.write("20260101-000000-a.md", focus="fix the thing")
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["kind"], "intake")

    def test_kind_execution_for_seeded_brief(self):
        """A brief with a non-empty seeded-from carries kind: execution."""
        self.write(
            "20260101-000000-a.md",
            focus="do the task",
            extra="seeded-from: some-source-id",
        )
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["kind"], "execution")

    def test_kind_intake_for_consolidated_brief(self):
        """A consolidated batch (## Consolidated from + related:) carries no
        seeded-from and so classifies as intake, not execution."""
        p = self.queue / "20260101-000000-batch.md"
        p.write_text(
            _consolidated_brief(
                "batch work", ["member-a", "member-b"], status="queued"
            ),
            encoding="utf-8",
        )
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["kind"], "intake")

    def test_frontmatter_without_trailing_newline_still_parses(self):
        p = self.queue / "20260101-000000-a.md"
        p.write_text(
            "---\nfocus: some work\nstatus: queued\nrelated:\n  - id-a\n---",
            encoding="utf-8",
        )
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["focus"], "some work")
        self.assertEqual(briefs[0]["related"], ["id-a"])


class TestResolve(QueueTestBase):
    def setUp(self):
        super().setUp()
        self.write("20260531-141200-auth.md", focus="auth", brief_id="auth-id-1")

    def test_full_stem_prefix_id(self):
        for ident in (
            "20260531-141200-auth.md",
            "20260531-141200-auth",
            "20260531-141200",
            "auth-id-1",
        ):
            self.assertEqual(q.resolve(ident, self.queue)["status"], "match", ident)

    def test_none_and_ambiguous(self):
        self.assertEqual(q.resolve("nope", self.queue)["status"], "none")
        self.write("20260531-999999-other.md", focus="other")
        self.assertEqual(q.resolve("2026", self.queue)["status"], "ambiguous")

    def test_slug_suffix_single_match(self):
        """Slug without its date-time prefix resolves via stem suffix match."""
        self.write(
            "20260604-113700-handoff-related-field-autodetect.md", focus="autodetect"
        )
        res = q.resolve("handoff-related-field-autodetect", self.queue)
        self.assertEqual(res["status"], "match")
        self.assertIn("handoff-related-field-autodetect.md", res["candidates"][0])

    def test_slug_suffix_ambiguous(self):
        """Two files whose stems both end with the same slug → ambiguous (not none)."""
        self.write("20260604-100000-handoff-related-field-autodetect.md", focus="a")
        self.write("20260604-110000-handoff-related-field-autodetect.md", focus="b")
        res = q.resolve("handoff-related-field-autodetect", self.queue)
        self.assertEqual(res["status"], "ambiguous")

    def test_prefix_takes_precedence_over_suffix(self):
        """A prefix match is used; a file that only matches by suffix is not included."""
        # existing setUp file "20260531-141200-auth.md" matches "20260531" by prefix
        # a new file whose stem ENDS WITH "20260531" would also match by suffix,
        # but the prefix pass found a hit so the suffix pass must not run
        self.write("20260601-000000-test-20260531.md", focus="suffix only")
        res = q.resolve("20260531", self.queue)
        self.assertEqual(res["status"], "match")
        self.assertIn("20260531-141200-auth.md", res["candidates"][0])

    def test_existing_forms_regression_with_suffix_candidate(self):
        """Adding a suffix-matchable file does not break the four original match forms."""
        self.write("20260604-113700-handoff-related-field-autodetect.md", focus="slug")
        for ident in (
            "20260531-141200-auth.md",
            "20260531-141200-auth",
            "20260531-141200",
            "auth-id-1",
        ):
            res = q.resolve(ident, self.queue)
            self.assertEqual(
                res["status"], "match", f"regression: {ident!r} should still match"
            )

    def test_empty_identifier_no_crash(self):
        """Empty string identifier does not raise an exception."""
        try:
            res = q.resolve("", self.queue)
            self.assertIn(res["status"], ("match", "ambiguous", "none"))
        except Exception as exc:  # noqa: BLE001
            self.fail(f"resolve('') raised {exc!r}")

    def test_middle_substring_no_match_via_suffix(self):
        """A slug that appears in the middle of a stem (not as suffix) does not match."""
        self.write("20260604-113700-foo-middle-bar.md", focus="test")
        res = q.resolve("middle", self.queue)
        self.assertEqual(res["status"], "none")

    def test_absolute_path_directly_inside_folder_matches(self):
        """An identifier that is itself resolve()'s own candidates[0] output (a
        full absolute path) must resolve -- callers throughout worktrail (the
        `/go` skill's own $BRIEF_ID, decisions.py `ask --brief`, the staleness/
        resumable-state checkers) commonly hold that path rather than a bare
        id/filename/prefix. Regression for the 2026-08-14 `worktrail-decision
        ask --release` silent-failure bug."""
        p = self.write("20260531-141200-auth.md", focus="auth")
        res = q.resolve(str(p), self.queue)
        self.assertEqual(res["status"], "match")
        self.assertEqual(res["candidates"], [str(p.resolve())])

    def test_absolute_path_in_wrong_folder_does_not_match(self):
        """An absolute path pointing at a file in a DIFFERENT folder than the
        one being searched must not match -- direct-path resolution is scoped
        to `folder`, same as every other match form."""
        p = self.write("20260531-141200-auth.md", focus="auth")
        res = q.resolve(str(p), self.picked)  # picked/, not queue/
        self.assertEqual(res["status"], "none")

    def test_absolute_path_to_nonexistent_file_does_not_match(self):
        res = q.resolve(str(self.queue / "20260531-999999-nope.md"), self.queue)
        self.assertEqual(res["status"], "none")


class TestDependencyReferenceResolution(QueueTestBase):
    def test_queue_reference_is_active_and_preserves_raw_and_candidates(self):
        dep = self.write(
            "20260101-000000-dep.md", focus="the prereq", brief_id="dep-id"
        )

        res = q.classify_dependency_reference("dep-id")

        self.assertEqual(res["raw"], "dep-id")
        self.assertEqual(res["reference"], "dep-id")
        self.assertEqual(res["state"], "active")
        self.assertFalse(res["satisfied"])
        self.assertEqual(res["candidates"], [str(dep.resolve())])

    def test_picked_reference_is_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        dep = self.picked / "dep.md"
        dep.write_text(_picked_brief("dep", status="done"), encoding="utf-8")

        res = q.classify_dependency_reference("dep")

        self.assertEqual(res["state"], "done")
        self.assertTrue(res["satisfied"])
        self.assertEqual(res["candidates"], [str(dep.resolve())])

    def test_picked_reference_is_active_when_not_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        dep = self.picked / "dep.md"
        dep.write_text(_picked_brief("dep", status="picked"), encoding="utf-8")

        res = q.classify_dependency_reference("dep")

        self.assertEqual(res["state"], "active")
        self.assertFalse(res["satisfied"])
        self.assertEqual(res["candidates"], [str(dep.resolve())])

    def test_stale_reference_is_satisfied(self):
        res = q.classify_dependency_reference("stale-id-xyz")

        self.assertEqual(res["state"], "stale")
        self.assertTrue(res["satisfied"])
        self.assertEqual(res["candidates"], [])

    def test_ambiguous_reference_preserves_all_candidates(self):
        first = self.write(
            "20260604-100000-handoff-related-field-autodetect.md", focus="a"
        )
        second = self.write(
            "20260604-110000-handoff-related-field-autodetect.md", focus="b"
        )

        res = q.classify_dependency_reference("handoff-related-field-autodetect")

        self.assertEqual(res["state"], "ambiguous")
        self.assertFalse(res["satisfied"])
        self.assertCountEqual(
            res["candidates"], [str(first.resolve()), str(second.resolve())]
        )

    def test_malformed_reference_states_preserve_raw_value(self):
        cases = [
            (123, "dependency reference must be a string"),
            ("   ", "dependency reference must not be blank"),
            ("dep-a, dep-b", "dependency reference must not be comma-joined"),
        ]
        for raw, expected_error in cases:
            with self.subTest(raw=raw):
                res = q.classify_dependency_reference(raw)
                self.assertEqual(res["state"], "malformed")
                self.assertFalse(res["satisfied"])
                self.assertEqual(res["raw"], raw)
                self.assertEqual(res["candidates"], [])
                self.assertEqual(res["error"], expected_error)


class TestClaim(QueueTestBase):
    def test_claim_moves_and_stamps(self):
        self.write("20260531-141200-auth.md", focus="auth")
        res = q.claim("20260531-141200-auth", by="agent-x")
        self.assertEqual(res["status"], "claimed")
        moved = self.picked / "20260531-141200-auth.md"
        self.assertTrue(moved.exists())
        self.assertFalse((self.queue / "20260531-141200-auth.md").exists())
        fm = q._read_frontmatter(moved)
        self.assertEqual(fm["status"], "picked")
        self.assertEqual(fm["claimed-by"], "agent-x")
        self.assertIn("claimed-at", fm)

    def test_claim_stamps_the_owning_process(self):
        """Even with an explicit constant `--by` label. Without the pid/host a
        later `already-claimed` cannot tell a live run from an abandoned one
        (brief 20260918-180921)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="queue-triage")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["claimed-by"], "queue-triage")
        self.assertEqual(int(fm["claimed-by-pid"]), os.getpid())
        self.assertEqual(fm["claimed-by-host"], socket.gethostname())

    def test_claim_liveness_reports_live_for_this_process(self):
        self.write("live.md", focus="x")
        res = q.claim("live.md", by="queue-triage")
        self.assertEqual(q.claim_liveness(Path(res["path"])), "live")
        self.assertEqual(
            q.claim("live.md", by="queue-triage")["owner_liveness"], "live"
        )

    def test_claim_liveness_reports_dead_for_a_gone_pid(self):
        """The interrupted-apply shape: the claim survived, the process did
        not."""
        self.write("dead.md", focus="x")
        res = q.claim("dead.md", by="queue-triage")
        gone_pid = _a_pid_that_is_gone()
        q._set_fm_fields(Path(res["path"]), {"claimed-by-pid": str(gone_pid)})
        self.assertEqual(q.claim_liveness(Path(res["path"])), "dead")
        self.assertEqual(
            q.claim("dead.md", by="queue-triage")["owner_liveness"], "dead"
        )

    def test_claim_liveness_is_unknown_for_another_host(self):
        """A pid number from another machine says nothing about a pid here, so
        it must never read as dead."""
        self.write("elsewhere.md", focus="x")
        res = q.claim("elsewhere.md", by="queue-triage")
        q._set_fm_fields(
            Path(res["path"]),
            {"claimed-by-host": "some-other-box", "claimed-by-pid": "424242"},
        )
        self.assertEqual(q.claim_liveness(Path(res["path"])), "unknown")

    def test_claim_liveness_is_unknown_for_a_pre_stamp_brief(self):
        """Briefs claimed before this stamp existed carry neither field."""
        self.picked.mkdir(parents=True, exist_ok=True)
        old = self.picked / "legacy.md"
        old.write_text(_picked_brief("claimed long ago"), encoding="utf-8")
        self.assertEqual(q.claim_liveness(old), "unknown")

    def test_claim_none_and_ambiguous(self):
        self.assertEqual(q.claim("missing")["status"], "none")
        self.write("a-1.md", focus="a")
        self.write("a-2.md", focus="b")
        self.assertEqual(q.claim("a-")["status"], "ambiguous")

    def test_second_claim_is_already_claimed(self):
        """The atomic-rename arbiter: once claimed, a second claim cannot win."""
        self.write("20260531-141200-auth.md", focus="auth")
        first = q.claim("20260531-141200-auth")
        self.assertEqual(first["status"], "claimed")
        # the brief now lives in picked/, so a second attempt reports the normal
        # already-claimed condition (not "none", which would surface a red error).
        second = q.claim("20260531-141200-auth")
        self.assertEqual(second["status"], "already-claimed")
        self.assertEqual(second["path"], str(self.picked / "20260531-141200-auth.md"))

    def test_dst_already_present_is_already_claimed(self):
        self.write("dup.md", focus="x")
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dup.md").write_text(_brief("already"), encoding="utf-8")
        self.assertEqual(q.claim("dup.md")["status"], "already-claimed")

    def test_claim_of_picked_only_brief_is_already_claimed(self):
        """A brief that exists only in picked/ (never in queue/ for this session)
        resolves to already-claimed, not none -- the /sdd-workflow conductor calls claim on
        briefs a prior session already moved, and must not see a red 'none' error."""
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "20260603-201545-prior.md").write_text(
            _brief("prior work", brief_id="20260603-201545-prior"), encoding="utf-8"
        )
        res = q.claim("20260603-201545-prior")
        self.assertEqual(res["status"], "already-claimed")
        self.assertEqual(res["path"], str(self.picked / "20260603-201545-prior.md"))

    def test_fresh_claim_is_same_owner_true(self):
        self.write("20260531-141200-auth.md", focus="auth")
        res = q.claim("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(res["status"], "claimed")
        self.assertIs(res["same_owner"], True)

    def test_same_dispatch_reclaim_is_same_owner_true(self):
        """The documented intra-session pattern: go's own claim, then
        sdd-workflow's handoff-seed claim, passing the identical --by value."""
        self.write("20260531-141200-auth.md", focus="auth")
        first = q.claim("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(first["status"], "claimed")
        second = q.claim("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(second["status"], "already-claimed")
        self.assertIs(second["same_owner"], True)

    def test_cross_dispatch_reclaim_is_same_owner_false(self):
        """A different /go dispatch (different --by identity) hitting a brief
        someone else already claimed must be told it is NOT theirs."""
        self.write("20260531-141200-auth.md", focus="auth")
        first = q.claim("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(first["status"], "claimed")
        second = q.claim("20260531-141200-auth", by="go-dispatch-2")
        self.assertEqual(second["status"], "already-claimed")
        self.assertIs(second["same_owner"], False)

    def test_already_claimed_without_by_is_same_owner_none(self):
        """Callers that omit --by get an explicit 'unknown', never a guessed True."""
        self.write("20260531-141200-auth.md", focus="auth")
        first = q.claim("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(first["status"], "claimed")
        second = q.claim("20260531-141200-auth")
        self.assertEqual(second["status"], "already-claimed")
        self.assertIsNone(second["same_owner"])

    def test_race_lost_before_rename_is_same_owner_false(self):
        """The FileNotFoundError TOCTOU branch: no path to compare against, so
        same_owner is a definite False, never None."""
        self.write("20260531-141200-auth.md", focus="auth")
        src = self.queue / "20260531-141200-auth.md"
        orig_rename = q.os.rename

        def fake_rename(a, b):
            src.unlink(missing_ok=True)  # simulate the racing winner
            raise FileNotFoundError()

        q.os.rename = fake_rename
        try:
            res = q.claim("20260531-141200-auth", by="go-dispatch-1")
        finally:
            q.os.rename = orig_rename
        self.assertEqual(res["status"], "already-claimed")
        self.assertIsNone(res["path"])
        self.assertIs(res["same_owner"], False)

    def test_dst_already_present_same_owner_compares_by(self):
        self.write("dup.md", focus="x")
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dup.md").write_text(
            _brief("already", extra="claimed-by: go-dispatch-1"), encoding="utf-8"
        )
        same = q.claim("dup.md", by="go-dispatch-1")
        self.assertIs(same["same_owner"], True)
        (self.picked / "dup.md").write_text(
            _brief("already", extra="claimed-by: go-dispatch-1"), encoding="utf-8"
        )
        different = q.claim("dup.md", by="go-dispatch-2")
        self.assertIs(different["same_owner"], False)


class TestDoneRelease(QueueTestBase):
    def test_done_stamps_in_picked(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.done("20260531-141200-auth")
        self.assertEqual(res["status"], "done")
        moved = self.picked / "20260531-141200-auth.md"
        self.assertTrue(moved.exists())  # stays in picked/
        fm = q._read_frontmatter(moved)
        self.assertEqual(fm["status"], "done")
        self.assertIn("completed-at", fm)

    def _write_route_c_picked(self, name="20260531-141200-feature.md"):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / name
        path.write_text(
            _picked_brief("add the feature").replace(
                "status: picked", "status: picked\nrecommended-route: C"
            ),
            encoding="utf-8",
        )
        return path

    def test_route_c_done_requires_explicit_transition(self):
        path = self._write_route_c_picked()
        res = q.done("20260531-141200-feature")
        self.assertEqual(res["status"], "awaiting_implementation_decision")
        self.assertEqual(q._read_frontmatter(path)["status"], "picked")

    def test_route_c_triage_closure_bypasses_transition_gate(self):
        """A stale-close verdict from queue-triage is neither planning nor
        implementation, so the Route-C decision gate must not apply (live
        2026-09-02: 9 of 27 applied verdicts rolled back on this gate)."""
        path = self._write_route_c_picked()
        res = q.done(
            "20260531-141200-feature", note="superseded by PR #77", triaged=True
        )
        self.assertEqual(res["status"], "done")
        self.assertEqual(q._read_frontmatter(path)["status"], "done")

    def test_route_c_triaged_to_closure_bypasses_transition_gate(self):
        path = self._write_route_c_picked()
        res = q.done(
            "20260531-141200-feature",
            note="folded",
            triaged_to="https://github.com/acme/widgets/pull/9",
        )
        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "done")
        self.assertEqual(fm["triaged-to"], "https://github.com/acme/widgets/pull/9")

    def test_duplicate_of_stamps_frontmatter_and_bypasses_route_c_gate(self):
        path = self._write_route_c_picked()
        res = q.done(
            "20260531-141200-feature",
            note="same defect as the newer brief",
            duplicate_of="20260601-000000-newer",
        )
        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "done")
        self.assertEqual(fm["duplicate-of"], "20260601-000000-newer")

    def test_duplicate_of_waives_consolidation_evidence_gate(self):
        """A consolidated batch closed as a duplicate has its sub-items carried
        by the surviving brief; demanding per-sub-item shipping evidence here
        is the wrong question (live 2026-09-02: 2 verdicts rolled back)."""
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260531-141200-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["member-a", "member-b"]), encoding="utf-8"
        )
        blocked = q.done("20260531-141200-batch", note="dup of the newer batch")
        self.assertEqual(blocked["status"], "unverified_consolidation_closure")

        res = q.done(
            "20260531-141200-batch",
            note="dup of the newer batch",
            duplicate_of="20260601-000000-newer-batch",
        )
        self.assertEqual(res["status"], "done")
        content = path.read_text(encoding="utf-8")
        self.assertEqual(
            q._read_frontmatter(path)["duplicate-of"], "20260601-000000-newer-batch"
        )
        self.assertIn(
            "member-a, member-b are carried by 20260601-000000-newer-batch", content
        )

    def test_route_c_can_explicitly_stop_planning_only(self):
        path = self._write_route_c_picked()
        res = q.done("20260531-141200-feature", planning_only=True)
        self.assertEqual(res["status"], "done")
        self.assertEqual(q._read_frontmatter(path)["status"], "done")

    def test_route_c_can_complete_after_implementation(self):
        path = self._write_route_c_picked()
        res = q.done(
            "20260531-141200-feature",
            implementation_complete=True,
            note="Implemented in PR #123",
        )
        self.assertEqual(res["status"], "done")
        self.assertEqual(q._read_frontmatter(path)["status"], "done")

    def test_release_returns_to_queue(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.release("20260531-141200-auth")
        self.assertEqual(res["status"], "released")
        back = self.queue / "20260531-141200-auth.md"
        self.assertTrue(back.exists())
        self.assertEqual(q._read_frontmatter(back)["status"], "queued")

    def test_release_with_next_check_after_writes_field(self):
        """release --next-check-after writes the frontmatter date (AC-006)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.release("20260531-141200-auth", next_check_after="2099-01-01")
        self.assertEqual(res["status"], "released")
        fm = q._read_frontmatter(self.queue / "20260531-141200-auth.md")
        # YAML auto-parses an unquoted ISO date into a date object -- compare via str(),
        # matching how the rest of this codebase handles frontmatter date fields (e.g.
        # dashboard.py's _hours_since_claim casts `claimed_at` the same way).
        self.assertEqual(str(fm["next-check-after"]), "2099-01-01")

    def test_release_without_flag_leaves_field_untouched(self):
        """release with no --next-check-after neither adds nor removes the field (AC-007)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.release("20260531-141200-auth")
        self.assertEqual(res["status"], "released")
        fm = q._read_frontmatter(self.queue / "20260531-141200-auth.md")
        self.assertNotIn("next-check-after", fm)


class TestDoneSupersededBy(QueueTestBase):
    """`superseded_by=` closes a brief as absorbed elsewhere, not shipped:
    stamps `status: superseded` + `superseded-by:` instead of `status: done`."""

    def test_superseded_by_stamps_status_and_field(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.done("20260531-141200-auth", superseded_by="20260601-000000-wrapper")
        self.assertEqual(res["status"], "superseded")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "superseded")
        self.assertEqual(fm["superseded-by"], "20260601-000000-wrapper")
        self.assertNotEqual(fm["status"], "done")
        self.assertIn("completed-at", fm)

    def test_superseded_by_combined_with_planning_only_refused(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.done(
            "20260531-141200-auth",
            superseded_by="20260601-000000-wrapper",
            planning_only=True,
        )
        self.assertEqual(res["status"], "error")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "picked")

    def test_superseded_by_combined_with_implementation_complete_refused(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        res = q.done(
            "20260531-141200-auth",
            superseded_by="20260601-000000-wrapper",
            implementation_complete=True,
        )
        self.assertEqual(res["status"], "error")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "picked")

    def _write_route_c_picked(self, name="20260531-141200-feature.md"):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / name
        path.write_text(
            _picked_brief("add the feature").replace(
                "status: picked", "status: picked\nrecommended-route: C"
            ),
            encoding="utf-8",
        )
        return path

    def test_superseded_by_bypasses_route_c_gate(self):
        path = self._write_route_c_picked()
        res = q.done("20260531-141200-feature", superseded_by="20260601-000000-wrapper")
        self.assertEqual(res["status"], "superseded")
        self.assertEqual(q._read_frontmatter(path)["status"], "superseded")

    def test_superseded_by_waives_consolidation_evidence_gate(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260531-141200-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["member-a", "member-b"]), encoding="utf-8"
        )
        blocked = q.done("20260531-141200-batch")
        self.assertEqual(blocked["status"], "unverified_consolidation_closure")

        res = q.done(
            "20260531-141200-batch", superseded_by="20260601-000000-newer-batch"
        )
        self.assertEqual(res["status"], "superseded")
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "superseded")
        self.assertEqual(fm["superseded-by"], "20260601-000000-newer-batch")

    def test_superseded_sibling_not_reported_in_related_still_open(self):
        self.write(
            "20260824-164124-alpha.md",
            focus="alpha",
            related=["20260825-152530-beta"],
        )
        self.write("20260825-152530-beta.md", focus="beta")
        q.claim("20260825-152530-beta")
        q.done("20260825-152530-beta", superseded_by="20260601-000000-wrapper")
        q.claim("20260824-164124-alpha")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        self.assertNotIn("related_still_open", res)

    def test_superseded_dependency_reference_resolves_like_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        dep = self.picked / "dep.md"
        dep.write_text(_picked_brief("dep", status="superseded"), encoding="utf-8")

        res = q.classify_dependency_reference("dep")

        self.assertEqual(res["state"], "done")
        self.assertTrue(res["satisfied"])

    def test_plain_planning_only_unaffected(self):
        path = self._write_route_c_picked()
        res = q.done("20260531-141200-feature", planning_only=True)
        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "done")
        self.assertNotIn("superseded-by", fm)


class TestDoneTriagedTo(QueueTestBase):
    """`triaged_to=` (3.5): stamps `triaged-to:` frontmatter alongside `status: done`."""

    def test_done_with_triaged_to_stamps_frontmatter(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth", triaged_to="042-example-change")

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "done")
        self.assertEqual(fm["triaged-to"], "042-example-change")

    def test_done_with_triaged_to_and_note_both_apply(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            note="Folded into 042-example",
            triaged_to="https://github.com/behindthedash/worktrail/pull/999",
        )

        self.assertEqual(res["status"], "done")
        path = self.picked / "20260531-141200-auth.md"
        fm = q._read_frontmatter(path)
        self.assertEqual(
            fm["triaged-to"], "https://github.com/behindthedash/worktrail/pull/999"
        )
        body = path.read_text(encoding="utf-8")
        self.assertIn("## Closure Note", body)
        self.assertIn("Folded into 042-example", body)

    def test_done_without_triaged_to_leaves_field_absent(self):
        """Omitting triaged_to entirely changes nothing about existing done()
        behavior -- no `triaged-to:` field appears."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth")

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertNotIn("triaged-to", fm)

    def test_done_triaged_to_cli_round_trip(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        out = io.StringIO()
        with patch("sys.stdout", out):
            rc = q.main(["done", "20260531-141200-auth", "--triaged-to", "042-example"])

        self.assertEqual(rc, 0)
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["triaged-to"], "042-example")


class TestDoneReleaseOwnership(QueueTestBase):
    """`--by`/`--force` ownership enforcement on done/release (mirrors claim's
    `_same_owner`, but blocks instead of just reporting -- see `_ownership_block`)."""

    def test_done_without_by_unaffected(self):
        """Omitted --by (every existing caller today) proceeds exactly as before."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.done("20260531-141200-auth")
        self.assertEqual(res["status"], "done")

    def test_release_without_by_unaffected(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.release("20260531-141200-auth")
        self.assertEqual(res["status"], "released")

    def test_done_matching_by_proceeds(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.done("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(res["status"], "done")

    def test_release_matching_by_proceeds(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.release("20260531-141200-auth", by="go-dispatch-1")
        self.assertEqual(res["status"], "released")

    def test_done_mismatched_by_is_rejected_without_mutation(self):
        """A different fork's --by calling done on a brief it doesn't own is
        blocked -- the tool-layer gap the brief describes."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.done("20260531-141200-auth", by="rogue-fork")
        self.assertEqual(res["status"], "ownership-mismatch")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "picked")  # untouched

    def test_release_mismatched_by_is_rejected_without_mutation(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.release("20260531-141200-auth", by="rogue-fork")
        self.assertEqual(res["status"], "ownership-mismatch")
        self.assertFalse((self.queue / "20260531-141200-auth.md").exists())
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "picked")  # untouched

    def test_done_mismatched_by_with_force_proceeds(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.done("20260531-141200-auth", by="rogue-fork", force=True)
        self.assertEqual(res["status"], "done")

    def test_release_mismatched_by_with_force_proceeds(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        res = q.release("20260531-141200-auth", by="rogue-fork", force=True)
        self.assertEqual(res["status"], "released")

    def test_done_by_supplied_but_brief_has_no_claimed_by_proceeds(self):
        """A brief claimed without --by (claimed-by absent or from a bare
        claim() call) has nothing to compare against, so a supplied --by
        never blocks it."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim(
            "20260531-141200-auth"
        )  # no --by -> claimed-by is _agent_label()'s default
        fm_path = self.picked / "20260531-141200-auth.md"
        q._remove_fm_field(fm_path, "claimed-by")
        res = q.done("20260531-141200-auth", by="any-dispatch")
        self.assertEqual(res["status"], "done")

    def test_done_cli_exit_code_is_one_on_ownership_mismatch(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        rc = q.main(["done", "20260531-141200-auth", "--by", "rogue-fork", "--json"])
        self.assertEqual(rc, 1)

    def test_release_cli_exit_code_is_one_on_ownership_mismatch(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        rc = q.main(["release", "20260531-141200-auth", "--by", "rogue-fork", "--json"])
        self.assertEqual(rc, 1)

    def test_done_cli_force_flag_overrides(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="go-dispatch-1")
        rc = q.main(
            ["done", "20260531-141200-auth", "--by", "rogue-fork", "--force", "--json"]
        )
        self.assertEqual(rc, 0)


class TestDoneNote(QueueTestBase):
    """Tests for the `--note` / `note=` closure-note flag added to `done()` (TASK-003)."""

    def test_done_with_note_stamps_and_appends_closure_note(self):
        """implementation_complete + note stamps status/completed-at and appends a
        ## Closure Note section containing the exact note text (AC-012)."""
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260531-141200-feature.md"
        path.write_text(_picked_brief("add the feature"), encoding="utf-8")

        res = q.done(
            "20260531-141200-feature",
            implementation_complete=True,
            note="Superseded by spec-042, PR #123",
        )

        self.assertEqual(res["status"], "done")
        self.assertTrue(path.exists())
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "done")
        self.assertIn("completed-at", fm)
        body = path.read_text(encoding="utf-8")
        self.assertIn("## Closure Note", body)
        self.assertIn("Superseded by spec-042", body)

    def test_done_closure_note_survives_disk_reread(self):
        """The appended ## Closure Note section is present when the brief is
        re-read from disk after the call returns, not only in the function's
        return value (AC-013)."""
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260531-141200-feature.md"
        path.write_text(_picked_brief("add the feature"), encoding="utf-8")

        q.done(
            "20260531-141200-feature",
            implementation_complete=True,
            note="Superseded by spec-042, PR #123",
        )

        # Independent read from disk, not the buffer done() wrote from.
        reread = Path(str(path)).read_text(encoding="utf-8")
        self.assertIn("## Closure Note", reread)
        self.assertIn("Superseded by spec-042", reread)

    def test_done_with_note_no_completion_mode_on_non_route_c_brief(self):
        """note= with no completion-mode flag, on a brief whose recommended-route
        is not C (absent here), stamps status/completed-at exactly like today's
        done() plus the note section (AC-014)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        moved = self.picked / "20260531-141200-auth.md"

        res = q.done("20260531-141200-auth", note="fixed via PR #123")

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(moved)
        self.assertEqual(fm["status"], "done")
        self.assertIn("completed-at", fm)
        body = moved.read_text(encoding="utf-8")
        self.assertIn("## Closure Note", body)
        self.assertIn("fixed via PR #123", body)

    def test_done_without_note_argument_leaves_no_closure_note(self):
        """Omitting note entirely changes nothing about existing done() behavior --
        no ## Closure Note section appears (AC-014)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        moved = self.picked / "20260531-141200-auth.md"

        res = q.done("20260531-141200-auth")

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(moved)
        self.assertEqual(fm["status"], "done")
        self.assertIn("completed-at", fm)
        body = moved.read_text(encoding="utf-8")
        self.assertNotIn("## Closure Note", body)

    def test_done_with_note_rolls_back_completely_on_validation_failure(self):
        """note provided but validate_brief fails post-write (reusing the
        pre-broken-brief fixture) -- the file is rolled back to its exact
        original content, with no partial ## Closure Note section left behind."""
        self.picked.mkdir(parents=True, exist_ok=True)
        p = self.picked / "20260701-000000-broken.md"
        p.write_text(TestWriteVerification._INVALID_YAML, encoding="utf-8")

        res = q.done("20260701-000000-broken", note="should not survive")

        self.assertEqual(res["status"], "write-verification-failed")
        self.assertTrue(p.exists())
        content = p.read_text(encoding="utf-8")
        self.assertEqual(content, TestWriteVerification._INVALID_YAML)
        self.assertNotIn("## Closure Note", content)

    def test_done_with_empty_string_note_appends_nothing(self):
        """--note "" (empty string) is treated as no note -- no ## Closure Note
        section is appended."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        moved = self.picked / "20260531-141200-auth.md"

        res = q.done("20260531-141200-auth", note="")

        self.assertEqual(res["status"], "done")
        body = moved.read_text(encoding="utf-8")
        self.assertNotIn("## Closure Note", body)

    def test_done_note_cli_round_trip_matches_direct_call(self):
        """`done <id> --implementation-complete --note "..."` via main() produces
        the same on-disk result as calling done() directly with equivalent
        kwargs (CLI round-trip)."""
        # Pin the clock across both branches (claim + done) so claimed-at/
        # completed-at can't drift a second apart between the two calls and
        # make an otherwise-identical comparison flaky.
        with patch.object(q, "_now_iso", return_value="2026-05-31T14:20:00+00:00"):
            self.write("20260531-141200-cli.md", focus="cli path")
            q.claim("20260531-141200-cli")
            self.write("20260531-141200-direct.md", focus="cli path")
            q.claim("20260531-141200-direct")

            out = io.StringIO()
            with patch("sys.stdout", out):
                code = q.main(
                    [
                        "done",
                        "20260531-141200-cli",
                        "--implementation-complete",
                        "--note",
                        "closed via CLI, PR #123",
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            q.done(
                "20260531-141200-direct",
                implementation_complete=True,
                note="closed via CLI, PR #123",
            )

        cli_content = (self.picked / "20260531-141200-cli.md").read_text(
            encoding="utf-8"
        )
        direct_content = (self.picked / "20260531-141200-direct.md").read_text(
            encoding="utf-8"
        )
        # filenames differ but are not embedded in either file's content, so a
        # byte-for-byte compare is valid once the clock is pinned identically.
        self.assertEqual(cli_content, direct_content)


class TestDoneCheckboxSync(QueueTestBase):
    """Tests for the closure-time checkbox-sync check `done()` runs when the
    closing brief carries both `target-spec:` and `target-task:` (5.1): a
    best-effort, cache-only `RunPlan` lookup of that task's `tasks.md`
    checkbox state, mirroring dashboard.py's `_pending_openspec_stale`."""

    def setUp(self):
        super().setUp()
        self._repo_tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._repo_tmp.name)
        for cmd in (
            ["init", "-q"],
            ["config", "user.email", "t@t"],
            ["config", "user.name", "t"],
        ):
            subprocess.run(["git", "-C", str(self.repo), *cmd], check=True)

    def tearDown(self):
        self._repo_tmp.cleanup()
        super().tearDown()

    def _change(self, tasks: str = "- [ ] 1.1 Implement exporter\n") -> Path:
        change = self.repo / "openspec" / "changes" / "add-export"
        change.mkdir(parents=True)
        (change / "proposal.md").write_text("# Add exporter\n")
        (change / "tasks.md").write_text(f"## 1. Export\n\n{tasks}")
        return change

    def _cache(self, change: Path) -> None:
        spec_id, tasks = q._taskformats.load_spec(change)
        fp = runplan.fingerprint(change, tasks)
        plan = runplan.RunPlan(
            spec_id=spec_id,
            fingerprint=fp,
            source=runplan.SOURCE_COMPILED,
            tasks=tuple(
                runplan.TaskPlan(id=str(t["id"]), files=("src/export.py",))
                for t in tasks
            ),
        )
        runplan.store(runplan_compile.default_cache_dir(self.repo), plan)

    def _write_picked(self, name: str, target_task: str = "1.1") -> Path:
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / name
        fm = (
            "focus: implement export\n"
            "status: picked\n"
            f"repo: {self.repo}\n"
            "target-spec: add-export\n"
            f"target-task: {target_task}\n"
        )
        path.write_text(
            f"---\n{fm}---\n\n## Focus\n\nimplement export\n", encoding="utf-8"
        )
        return path

    def test_unticked_task_surfaces_warning_and_note_without_writing_tasks_md(self):
        change = self._change()  # 1.1 left unticked
        self._cache(change)
        path = self._write_picked("20260801-000000-brief.md")
        original_tasks_md = (change / "tasks.md").read_text(encoding="utf-8")

        res = q.done(
            "20260801-000000-brief",
            implementation_complete=True,
            note="Implemented, PR #123",
        )

        self.assertEqual(res["status"], "done")
        self.assertTrue(res.get("checkbox_out_of_sync"))
        body = path.read_text(encoding="utf-8")
        self.assertIn("## Closure Note", body)
        self.assertIn("checkbox-sync", body)
        self.assertIn("1.1", body)
        self.assertIn("add-export", body)
        # the target spec's tasks.md is never written
        self.assertEqual(
            (change / "tasks.md").read_text(encoding="utf-8"), original_tasks_md
        )

    def test_already_ticked_task_surfaces_no_warning(self):
        change = self._change("- [x] 1.1 Implement exporter\n")
        self._cache(change)
        path = self._write_picked("20260801-000000-brief.md")
        run = _write_verified_run_record(tempfile.mkdtemp())

        res = q.done("20260801-000000-brief", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "done")
        self.assertNotIn("checkbox_out_of_sync", res)
        body = path.read_text(encoding="utf-8")
        self.assertNotIn("## Closure Note", body)

    def test_no_target_task_field_is_unchanged(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        moved = self.picked / "20260531-141200-auth.md"
        run = _write_verified_run_record(tempfile.mkdtemp())

        res = q.done("20260531-141200-auth", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "done")
        self.assertNotIn("checkbox_out_of_sync", res)
        body = moved.read_text(encoding="utf-8")
        self.assertNotIn("## Closure Note", body)

    def test_cache_miss_degrades_to_no_signal(self):
        self._change()  # no RunPlan ever cached for this change
        path = self._write_picked("20260801-000000-brief.md")
        run = _write_verified_run_record(tempfile.mkdtemp())

        res = q.done("20260801-000000-brief", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "done")
        self.assertNotIn("checkbox_out_of_sync", res)
        self.assertNotIn("## Closure Note", path.read_text(encoding="utf-8"))

    def test_missing_target_spec_directory_degrades_to_no_signal(self):
        # No openspec/changes/add-export directory exists at all.
        path = self._write_picked("20260801-000000-brief.md")
        run = _write_verified_run_record(tempfile.mkdtemp())

        res = q.done("20260801-000000-brief", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "done")
        self.assertNotIn("checkbox_out_of_sync", res)
        self.assertNotIn("## Closure Note", path.read_text(encoding="utf-8"))


class TestDoneClosureEvidenceGate(QueueTestBase):
    """`done(..., note=...)` rejects a re-verification claim ("disproven",
    "re-verified", "no longer flags", ...) that shows no actual re-run output,
    instead of stamping the brief done on prose alone."""

    def test_done_rejects_disproven_claim_with_no_evidence(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            note="disproven -- corrected detector no longer flags this file",
        )

        self.assertEqual(res["status"], "unverified_reverification_claim")
        self.assertIsNotNone(res["error"])
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(
            fm["status"], "picked", "must not stamp done on a rejected note"
        )
        body = (self.picked / "20260531-141200-auth.md").read_text(encoding="utf-8")
        self.assertNotIn("## Closure Note", body)

    def test_done_accepts_negated_claim_phrase_with_no_evidence(self):
        """A cue phrase inside a negation asserts the OPPOSITE of a
        re-verification result, so it must not trip the gate. Brief
        20261002-221651: queue_triage applies a propose-change/fold-into-change
        verdict by handing the evaluator's raw evidence prose to
        `done(..., note=...)` (queue_triage.py:3323), and that evidence says
        "Not already fixed: ...". The bare `already fixed` alternation matched
        inside the negated phrase, so `done()` returned
        `unverified_reverification_claim` and queue_triage released the brief
        back to `queue/` after its pull request had already merged -- observed
        live 2026-10-02 on brief 20261002-203443 (PR #1385)."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            note=(
                "Premise confirmed in-repo. Not already fixed: git log --all "
                "--grep=verdict -i --since=2026-09-20 is empty and no mktemp "
                "uniqueness exists in the path."
            ),
        )

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "done")

    def test_done_accepts_negated_forms_of_each_claim_phrase(self):
        """The negation guard covers the alternation as a class -- every cue
        phrase is equally negation-blind, not just the `already fixed` instance
        seen in the wild (e.g. "Not disproven" reports the finding still
        stands)."""
        for name, note in (
            ("20260531-141201-a.md", "Not disproven: the detector still flags it"),
            ("20260531-141202-b.md", "never re-verified against the base branch"),
            ("20260531-141203-c.md", "not corrected detector; no change was made"),
        ):
            with self.subTest(note=note):
                self.write(name, focus="auth")
                q.claim(name[:-3])

                res = q.done(name[:-3], note=note)

                self.assertEqual(res["status"], "done")

    def test_done_accepts_disproven_claim_with_fenced_evidence(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            note=(
                "disproven -- re-ran the detector against the live file:\n\n"
                "```\n$ python3 fleet-workflow-hygiene-guard.py check foo.yml\nfalse\n```"
            ),
        )

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "done")

    def test_done_accepts_disproven_claim_with_labeled_evidence(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            note=(
                "disproven -- corrected detector no longer flags this file.\n"
                "Command: python3 fleet-workflow-hygiene-guard.py check foo.yml\n"
                "Output: false"
            ),
        )

        self.assertEqual(res["status"], "done")

    def test_done_ordinary_closure_note_unaffected(self):
        """A closure note with no re-verification claim (e.g. a plain
        duplicate/superseded note) is unaffected -- the gate only fires on
        the specific trigger phrases."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth", note="Superseded by spec-042")

        self.assertEqual(res["status"], "done")

    def test_done_cli_exit_code_is_one_on_rejected_claim(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        code = q.main(
            [
                "done",
                "20260531-141200-auth",
                "--note",
                "disproven -- corrected detector no longer flags this file",
                "--json",
            ]
        )

        self.assertEqual(code, 1)


class TestDoneImplementationEvidenceGate(QueueTestBase):
    """`done(implementation_complete=True)` refuses to close on prose alone.

    With no `--run`, `--note` must cite a landed PR or use the established
    pre-existing-collision sentinel. With `--run`, the named run record must
    have reached a PR-owning `finish()` state -- reproducing (and closing)
    brief 20260825-205045-worktrail-skill-dispatch-should-strip's false
    closure: `--implementation-complete` on a note naming neither, while its
    worktree still held uncommitted changes and no PR was ever opened."""

    def test_rejects_no_note_no_run(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth", implementation_complete=True)

        self.assertEqual(res["status"], "unverified_implementation_closure")
        self.assertIsNotNone(res["error"])
        fm = q._read_frontmatter(self.picked / "20260531-141200-auth.md")
        self.assertEqual(fm["status"], "picked", "must not stamp done unverified")

    def test_rejects_note_with_no_pr_reference(self):
        """Reproduces the exact false-closure note shape: real prose,
        real evidence of *something* verified, but no PR ever cited."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            implementation_complete=True,
            note="Scrub WORKTRAIL_* dispatch bookkeeping; verified with pytest",
        )

        self.assertEqual(res["status"], "unverified_implementation_closure")

    def test_accepts_note_with_pr_url(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            implementation_complete=True,
            note="Landed in https://github.com/behindthedash/worktrail/pull/824",
        )

        self.assertEqual(res["status"], "done")

    def test_accepts_note_with_pr_number(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            implementation_complete=True,
            note="Fixed via PR #824",
        )

        self.assertEqual(res["status"], "done")

    def test_accepts_collision_closure_sentinel_with_no_pr(self):
        """spec-collision-check.md's Route C/D auto-close: closes as
        already covered by separate, prior work -- legitimately has no PR
        of its own to cite."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done(
            "20260531-141200-auth",
            implementation_complete=True,
            note="Closed as a pre-existing collision with 042-example "
            "(Example) -- Status: Implemented, files: src/x.py all git-tracked on main.",
        )

        self.assertEqual(res["status"], "done")

    def test_rejects_run_with_no_final_status(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        tmp = tempfile.mkdtemp()
        run = Path(tmp) / "run.yaml"
        run.write_text("status: executing\n", encoding="utf-8")

        res = q.done("20260531-141200-auth", implementation_complete=True, run=str(run))

        self.assertEqual(res["status"], "implementation_run_not_verified")
        self.assertIn("never reached finish()", res["error"])

    def test_rejects_run_with_non_pr_owning_final_status(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        run = _write_verified_run_record(
            tempfile.mkdtemp(), final_status="investigation_complete"
        )

        res = q.done("20260531-141200-auth", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "implementation_run_not_verified")
        self.assertIn("not a PR-owning completion state", res["error"])

    def test_rejects_run_with_no_pull_request(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        tmp = tempfile.mkdtemp()
        run = Path(tmp) / "run.yaml"
        run.write_text(
            "status: done\nfinal_status: completed_pr_open\n", encoding="utf-8"
        )

        res = q.done("20260531-141200-auth", implementation_complete=True, run=str(run))

        self.assertEqual(res["status"], "implementation_run_not_verified")
        self.assertIn("no pull_request field", res["error"])

    def test_rejects_run_with_uncommitted_worktree(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        worktree = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", worktree], check=True)
        (Path(worktree) / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        run = _write_verified_run_record(tempfile.mkdtemp(), worktree=worktree)

        res = q.done("20260531-141200-auth", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "implementation_run_not_verified")
        self.assertIn("uncommitted changes", res["error"])

    def test_accepts_verified_run(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        run = _write_verified_run_record(tempfile.mkdtemp())

        res = q.done("20260531-141200-auth", implementation_complete=True, run=run)

        self.assertEqual(res["status"], "done")

    def test_run_takes_precedence_over_note(self):
        """--run is authoritative -- a satisfying note does not paper over
        a run that never reached finish()."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        tmp = tempfile.mkdtemp()
        run = Path(tmp) / "run.yaml"
        run.write_text("status: executing\n", encoding="utf-8")

        res = q.done(
            "20260531-141200-auth",
            implementation_complete=True,
            note="Fixed via PR #824",
            run=str(run),
        )

        self.assertEqual(res["status"], "implementation_run_not_verified")

    def test_planning_only_is_unaffected(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth", planning_only=True)

        self.assertEqual(res["status"], "done")


class TestConsolidationClosureEvidenceGate(QueueTestBase):
    """`done()` rejects closing a consolidation-batch brief (one carrying a
    `## Consolidated from` section) unless the closure note names and
    evidences every listed sub-item."""

    def test_done_rejects_consolidation_brief_with_no_note(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260714-120001-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["20260710-000000-a", "20260711-000000-b"]),
            encoding="utf-8",
        )

        res = q.done("20260714-120001-batch")

        self.assertEqual(res["status"], "unverified_consolidation_closure")
        self.assertIn("20260710-000000-a", res["error"])
        self.assertIn("20260711-000000-b", res["error"])
        fm = q._read_frontmatter(path)
        self.assertEqual(
            fm["status"], "picked", "must not stamp done on a rejected closure"
        )

    def test_done_rejects_consolidation_brief_with_prose_only_note(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260714-120001-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["20260710-000000-a"]),
            encoding="utf-8",
        )

        res = q.done("20260714-120001-batch", note="Everything in this batch shipped.")

        self.assertEqual(res["status"], "unverified_consolidation_closure")

    def test_done_rejects_consolidation_brief_missing_one_of_two_members(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260714-120001-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["20260710-000000-a", "20260711-000000-b"]),
            encoding="utf-8",
        )

        res = q.done(
            "20260714-120001-batch",
            note=(
                "20260710-000000-a shipped:\n```\n$ grep -rn foo src/\nsrc/foo.py:1:foo\n```"
            ),
        )

        self.assertEqual(res["status"], "unverified_consolidation_closure")
        self.assertIn("20260711-000000-b", res["error"])

    def test_done_accepts_consolidation_brief_with_per_member_evidence(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260714-120001-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["20260710-000000-a", "20260711-000000-b"]),
            encoding="utf-8",
        )

        res = q.done(
            "20260714-120001-batch",
            note=(
                "20260710-000000-a shipped in PR #100:\n"
                "```\n$ git log --oneline -1\nabc123 fix\n```\n"
                "20260711-000000-b shipped in PR #101:\n"
                "```\n$ git log --oneline -1\ndef456 fix\n```"
            ),
        )

        self.assertEqual(res["status"], "done")
        fm = q._read_frontmatter(path)
        self.assertEqual(fm["status"], "done")

    def test_done_ordinary_brief_without_consolidated_from_unaffected(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")

        res = q.done("20260531-141200-auth")

        self.assertEqual(res["status"], "done")

    def test_done_cli_exit_code_is_one_on_rejected_consolidation_closure(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        path = self.picked / "20260714-120001-batch.md"
        path.write_text(
            _consolidated_brief("batch", ["20260710-000000-a"]),
            encoding="utf-8",
        )

        code = q.main(["done", "20260714-120001-batch", "--json"])

        self.assertEqual(code, 1)


class TestWriteVerification(QueueTestBase):
    """A mutation that would leave a broken brief on disk fails loudly
    (`status: write-verification-failed`) and rolls back instead of
    reporting a false success -- the systemic gap surfaced by the
    consolidate_cluster.py bug that silently wrote empty/YAML-invalid
    briefs (see the linked root-cause brief)."""

    _INVALID_YAML = (
        '---\nid: broken\nfocus: "unterminated\nstatus: queued\n---\n\nbody\n'
    )
    _MISSING_STATUS = "---\nid: broken\nfocus: no status field\n---\n\nbody\n"

    def test_claim_rejects_pre_broken_yaml_and_leaves_it_in_queue(self):
        p = self.queue / "20260701-000000-broken.md"
        p.write_text(self._INVALID_YAML, encoding="utf-8")

        res = q.claim("20260701-000000-broken")

        self.assertEqual(res["status"], "write-verification-failed")
        self.assertIsNotNone(res["error"])
        self.assertTrue(p.exists(), "must roll back to queue/, not vanish")
        self.assertFalse((self.picked / "20260701-000000-broken.md").exists())
        self.assertEqual(p.read_text(encoding="utf-8"), self._INVALID_YAML)

    def test_claim_always_stamps_status_even_if_source_lacked_it(self):
        """`claim()` unconditionally sets `status: picked` as part of its own
        stamp, so a pre-existing missing-`status` source brief is not a
        validation failure here -- the claim itself supplies the field
        (`validate_brief_text`'s own missing-required-field behavior is
        covered directly in test_brief_frontmatter.py)."""
        p = self.queue / "20260701-000000-nostatus.md"
        p.write_text(self._MISSING_STATUS, encoding="utf-8")

        res = q.claim("20260701-000000-nostatus")

        self.assertEqual(res["status"], "claimed")

    def test_claim_cli_exit_code_is_six(self):
        p = self.queue / "20260701-000000-broken.md"
        p.write_text(self._INVALID_YAML, encoding="utf-8")
        code = q.main(["claim", "20260701-000000-broken", "--json"])
        self.assertEqual(code, 6)

    def test_done_rejects_pre_broken_picked_brief_and_reports_but_leaves_it(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        p = self.picked / "20260701-000000-broken.md"
        p.write_text(self._INVALID_YAML, encoding="utf-8")

        res = q.done("20260701-000000-broken")

        self.assertEqual(res["status"], "write-verification-failed")
        self.assertTrue(p.exists())
        # rolled back to the pre-stamp (still-broken) content, not left
        # half-stamped with status: done on top of invalid YAML.
        self.assertEqual(p.read_text(encoding="utf-8"), self._INVALID_YAML)

    def test_release_rejects_pre_broken_picked_brief_and_leaves_it_in_picked(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        p = self.picked / "20260701-000000-broken.md"
        p.write_text(self._INVALID_YAML, encoding="utf-8")

        res = q.release("20260701-000000-broken")

        self.assertEqual(res["status"], "write-verification-failed")
        self.assertTrue(p.exists(), "must stay in picked/, not move to queue/")
        self.assertFalse((self.queue / "20260701-000000-broken.md").exists())

    def test_link_rejects_when_either_side_is_pre_broken_and_rolls_back_both(self):
        good = self.queue / "20260701-000000-good.md"
        good.write_text(_brief("good side"), encoding="utf-8")
        bad = self.queue / "20260701-000000-bad.md"
        bad.write_text(self._INVALID_YAML, encoding="utf-8")
        good_before = good.read_text(encoding="utf-8")

        res = q.link("20260701-000000-good", "20260701-000000-bad")

        self.assertEqual(res["status"], "write-verification-failed")
        # the good side must not end up half-linked while the bad side failed
        self.assertEqual(good.read_text(encoding="utf-8"), good_before)
        self.assertNotIn("related:", bad.read_text(encoding="utf-8"))


class TestUnterminatedFenceFallback(QueueTestBase):
    """A brief with an opening `---` but no closing fence is a different
    failure shape than invalid-YAML-inside-a-closed-fence (TestWriteVerification
    above): `_FM_RE` never matches at all, so the stamping helpers used to fall
    through to their "no frontmatter -> create a minimal block" branch and
    prepend a fresh, independently well-formed block on top of the broken
    content -- `validate_brief` only re-parses that new block, so it reported
    success while the original `id`/`focus`/etc. fields were demoted to inert
    body text. Confirmed by reproducing this against a real corrupted brief
    from the live queue during the investigation that motivated this fix
    (see docs/specs/research/work-queue-brief-corruption-sweep.md)."""

    _UNTERMINATED_FENCE = (
        "---\nid: broken\nfocus: no closing fence\nstatus: queued\n\n"
        "body text that was never meant to be body text\n"
    )

    def test_set_fm_fields_raises_instead_of_prepending_a_duplicate_block(self):
        p = self.queue / "20260701-000000-nofence.md"
        p.write_text(self._UNTERMINATED_FENCE, encoding="utf-8")

        with self.assertRaises(ValueError):
            q._set_fm_fields(p, {"status": "picked"})

        # nothing was written -- the raise happens before any write
        self.assertEqual(p.read_text(encoding="utf-8"), self._UNTERMINATED_FENCE)

    def test_set_fm_list_field_raises_instead_of_prepending_a_duplicate_block(self):
        p = self.queue / "20260701-000000-nofence2.md"
        p.write_text(self._UNTERMINATED_FENCE, encoding="utf-8")

        with self.assertRaises(ValueError):
            q._set_fm_list_field(p, "related", ["some-other-brief"])

        self.assertEqual(p.read_text(encoding="utf-8"), self._UNTERMINATED_FENCE)

    def test_claim_rejects_unterminated_fence_and_leaves_it_in_queue(self):
        p = self.queue / "20260701-000000-nofence.md"
        p.write_text(self._UNTERMINATED_FENCE, encoding="utf-8")

        res = q.claim("20260701-000000-nofence")

        self.assertEqual(res["status"], "write-verification-failed")
        self.assertTrue(p.exists(), "must roll back to queue/, not vanish")
        self.assertFalse((self.picked / "20260701-000000-nofence.md").exists())
        # exactly the original content -- no duplicate frontmatter block on top
        self.assertEqual(p.read_text(encoding="utf-8"), self._UNTERMINATED_FENCE)
        self.assertEqual(p.read_text(encoding="utf-8").count("---"), 1)

    def test_done_rejects_unterminated_fence_and_leaves_it_untouched(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        p = self.picked / "20260701-000000-nofence.md"
        p.write_text(self._UNTERMINATED_FENCE, encoding="utf-8")

        res = q.done("20260701-000000-nofence")

        self.assertEqual(res["status"], "error")
        self.assertEqual(p.read_text(encoding="utf-8"), self._UNTERMINATED_FENCE)


class TestUnparsableFrontmatterIsVisible(QueueTestBase):
    """A brief whose block doesn't parse must not read as an unconstrained one.

    `split_frontmatter` is deliberately lenient (a caller merely listing briefs
    must not crash on a malformed one), so an unparsable block degrades to `{}`
    -- and every scheduling gate then reads as absent: no `next-check-after`,
    no `blocked-by`, no `triage`. That inverts the file's meaning, making a
    corrupt brief *maximally* eligible. Observed live on
    `20260623-093000-datalena-deferred-dep-upgrades`, whose `focus:` carried an
    unquoted `": "`; `/go auto` picked it on 2026-08-10 despite
    `next-check-after: 2026-08-31`.
    """

    BROKEN = (
        "---\n"
        "focus: eslint 10 blocked by a different root cause: eslint-plugin-react#3977\n"
        "status: queued\n"
        "next-check-after: 2099-01-01\n"
        "---\n\n## Focus\n\nbody\n"
    )

    def test_unparsable_block_is_flagged(self):
        p = self.queue / "20260101-000000-broken.md"
        p.write_text(self.BROKEN, encoding="utf-8")

        briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["unparsable"])
        # the gates really do read as absent -- that is the harm being flagged
        self.assertFalse(briefs[0]["not_yet_due"])

    def test_wellformed_block_is_not_flagged(self):
        self.write("20260101-000000-a.md", focus="ordinary work")

        self.assertFalse(q.list_queue()["briefs"][0]["unparsable"])

    def test_brief_with_no_frontmatter_at_all_is_not_flagged(self):
        """Absent frontmatter is a different (supported) shape, not corruption."""
        p = self.queue / "20260101-000000-plain.md"
        p.write_text("just a body, no fences\n", encoding="utf-8")

        self.assertFalse(q.list_queue()["briefs"][0]["unparsable"])


class TestFrontmatterScalarQuoting(QueueTestBase):
    """`_set_fm_fields` must render values as YAML, not interpolate them raw.

    No caller stamps free text today, so this is not the path that corrupted
    the live brief (every mutation post-validates -- see TestWriteVerification).
    But the helper is documented as writing "simple scalar fields" and is called
    from another module, and `f"{key}: {value}"` silently breaks the block for
    any value a parser would read as structure.
    """

    def test_value_containing_a_colon_stays_parsable(self):
        p = self.write("20260101-000000-a.md", focus="placeholder")
        colon = "blocked by a different root cause: eslint-plugin-react#3977"
        q._set_fm_fields(p, {"focus": colon})

        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("focus"), colon)
        self.assertEqual(fm.get("status"), "queued")

    def test_ordinary_values_are_not_gratuitously_quoted(self):
        """Quote only what a parser would otherwise misread -- no churn."""
        p = self.write("20260101-000000-a.md", focus="ordinary work")
        q._set_fm_fields(p, {"status": "picked", "claimed-by": "interactive-session"})

        block = p.read_text(encoding="utf-8")
        self.assertIn("status: picked\n", block)
        self.assertIn("claimed-by: interactive-session\n", block)

    def test_list_values_round_trip(self):
        p = self.write("20260101-000000-a.md", focus="ordinary work")
        q._set_fm_list_field(p, "watch", ["npm:typescript-eslint@8.66.0"])

        self.assertEqual(
            q._read_frontmatter(p).get("watch"), ["npm:typescript-eslint@8.66.0"]
        )


class TestFrontmatterBlockScalarRewrite(QueueTestBase):
    """Replacing or removing a key whose value is a YAML block scalar must
    drop the indented continuation lines too, and the result must be verified
    before the write stands.

    Observed live 2026-09-04: `queue_triage`'s mechanical `needs-update`
    rewrite called `_set_fm_fields(path, {"focus": ...})` on a brief whose
    `focus:` was a `|-` block scalar. Only the `focus:` line was replaced; the
    continuation lines survived and PyYAML silently folded them into the new
    plain scalar, so the brief's focus became "<new text> <old line one> <old
    line two>" -- valid-but-corrupted frontmatter that no post-write check
    caught even though the helper's docstring promised one.
    """

    BLOCK = (
        "---\nid: 20260101-000000-a\nfocus: |-\n  line one\n  line two\n"
        "repo: /r\nstatus: queued\n---\n\nbody\n"
    )

    def _write_block_scalar_brief(self) -> Path:
        p = self.queue / "20260101-000000-a.md"
        p.write_text(self.BLOCK, encoding="utf-8")
        return p

    def test_replacing_block_scalar_focus_drops_continuation_lines(self):
        p = self._write_block_scalar_brief()
        q._set_fm_fields(p, {"focus": "new focus"})

        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("focus"), "new focus")
        self.assertEqual(fm.get("status"), "queued")
        self.assertEqual(fm.get("repo"), "/r")
        self.assertNotIn("line one", p.read_text(encoding="utf-8"))

    def test_rewritten_focus_keeps_canonical_block_scalar_style(self):
        """The rewrite must not downgrade a canonical brief to quoted style."""
        p = self._write_block_scalar_brief()
        q._set_fm_fields(p, {"focus": "new focus: with a colon"})

        content = p.read_text(encoding="utf-8")
        self.assertTrue(is_canonical_style(content), content)
        self.assertEqual(q._read_frontmatter(p).get("focus"), "new focus: with a colon")
        self.assertIn("\nbody\n", content)

    def test_removing_block_scalar_field_drops_continuation_lines(self):
        p = self._write_block_scalar_brief()
        q._remove_fm_field(p, "focus")

        fm = q._read_frontmatter(p)
        self.assertNotIn("focus", fm)
        self.assertEqual(fm.get("status"), "queued")
        self.assertNotIn("line one", p.read_text(encoding="utf-8"))

    def test_unparsable_result_is_rejected_before_the_write(self):
        p = self._write_block_scalar_brief()
        before = p.read_text(encoding="utf-8")
        with (
            patch.object(q, "_yaml_scalar", return_value="a: b: c"),
            self.assertRaises(ValueError),
        ):
            q._set_fm_fields(p, {"status": "picked"})
        self.assertEqual(p.read_text(encoding="utf-8"), before)


class TestNotYetDue(QueueTestBase):
    """Tests for the `next-check-after` backoff field (REQ-CHG-001..003, AC-001, AC-005)."""

    def test_future_date_is_not_yet_due(self):
        self.write(
            "20260101-000000-a.md",
            focus="blocked upstream",
            extra="next-check-after: 2099-01-01",
        )
        briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["not_yet_due"])

    def test_past_date_is_due(self):
        self.write(
            "20260101-000000-a.md",
            focus="blocked upstream",
            extra="next-check-after: 2000-01-01",
        )
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["not_yet_due"])

    def test_no_field_is_due(self):
        """No next-check-after field -> not_yet_due False (REQ-CHG-002, backward compatible)."""
        self.write("20260101-000000-a.md", focus="ordinary work")
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["not_yet_due"])

    def test_unparsable_date_is_lenient(self):
        """Malformed next-check-after is treated as due, not an error (AC-005)."""
        self.write(
            "20260101-000000-a.md",
            focus="blocked upstream",
            extra="next-check-after: not-a-date",
        )
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["not_yet_due"])

    def test_not_yet_due_independent_of_blocked(self):
        """A brief can be not-yet-due without being blocked, and vice versa."""
        self.write(
            "20260101-000000-a.md",
            focus="blocked upstream",
            extra="next-check-after: 2099-01-01",
        )
        briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["not_yet_due"])
        self.assertFalse(briefs[0]["blocked"])


class TestRecentlyReleased(QueueTestBase):
    """Tests for the `released-at` recently-released guard."""

    def test_release_stamps_released_at(self):
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth")
        q.release("20260531-141200-auth")
        fm = q._read_frontmatter(self.queue / "20260531-141200-auth.md")
        self.assertIn("released-at", fm)

    def test_claim_release_then_immediate_list_flags_recently_released(self):
        """claim + release then an immediate list -- the exact race the guard
        exists for -- must flag the brief rather than presenting it as an
        ordinary, unremarkable pick."""
        self.write("20260531-141200-auth.md", focus="auth")
        q.claim("20260531-141200-auth", by="agent-a")
        q.release("20260531-141200-auth")
        briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["recently_released"])
        self.assertEqual(briefs[0]["recently_released_by"], "agent-a")
        self.assertIsNotNone(briefs[0]["recently_released_at"])

    def test_old_released_at_is_not_recently_released(self):
        old = (
            datetime.datetime.now().astimezone()
            - datetime.timedelta(minutes=q.RECENTLY_RELEASED_MINUTES + 5)
        ).isoformat(timespec="seconds")
        self.write(
            "20260531-141200-auth.md", focus="auth", extra=f"released-at: '{old}'"
        )
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["recently_released"])
        self.assertIsNone(briefs[0]["recently_released_by"])

    def test_no_released_at_field_is_not_recently_released(self):
        self.write("20260531-141200-auth.md", focus="auth")
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["recently_released"])

    def test_unparsable_released_at_is_lenient(self):
        self.write(
            "20260531-141200-auth.md",
            focus="auth",
            extra="released-at: not-a-timestamp",
        )
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["recently_released"])


class TestClaimBatch(QueueTestBase):
    """Tests for claim-batch -- batch consumption of related briefs."""

    def test_batch_claims_primary_and_companions(self):
        self.write("20260701-000001-primary.md", focus="primary work")
        self.write("20260701-000002-comp-a.md", focus="companion a")
        self.write("20260701-000003-comp-b.md", focus="companion b")
        res = q.claim_batch(
            "20260701-000001-primary",
            ["20260701-000002-comp-a", "20260701-000003-comp-b"],
            by="agent-x",
        )
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(
            [c["status"] for c in res["companions"]], ["claimed", "claimed"]
        )
        fm = q._read_frontmatter(self.picked / "20260701-000001-primary.md")
        self.assertEqual(fm["status"], "picked")
        self.assertEqual(
            fm["batch"], ["20260701-000002-comp-a", "20260701-000003-comp-b"]
        )
        for comp in ("20260701-000002-comp-a", "20260701-000003-comp-b"):
            cfm = q._read_frontmatter(self.picked / f"{comp}.md")
            self.assertEqual(cfm["status"], "picked")
            self.assertEqual(cfm["batch-primary"], "20260701-000001-primary")
            self.assertEqual(cfm["claimed-by"], "agent-x")

    def test_companion_failure_never_aborts_batch(self):
        self.write("20260701-000001-primary.md", focus="primary work")
        self.write("20260701-000002-comp-a.md", focus="companion a")
        res = q.claim_batch(
            "20260701-000001-primary",
            ["20260701-000002-comp-a", "20260701-999999-missing"],
        )
        self.assertEqual(res["status"], "claimed")
        statuses = {c["identifier"]: c["status"] for c in res["companions"]}
        self.assertEqual(statuses["20260701-000002-comp-a"], "claimed")
        self.assertEqual(statuses["20260701-999999-missing"], "none")
        # only the actually-claimed companion is recorded on the primary
        fm = q._read_frontmatter(self.picked / "20260701-000001-primary.md")
        self.assertEqual(fm["batch"], ["20260701-000002-comp-a"])

    def test_failed_primary_aborts_batch_companions_untouched(self):
        self.write("20260701-000002-comp-a.md", focus="companion a")
        res = q.claim_batch("20260701-000001-missing", ["20260701-000002-comp-a"])
        self.assertEqual(res["status"], "none")
        self.assertEqual(res["companions"], [])
        self.assertTrue((self.queue / "20260701-000002-comp-a.md").exists())

    def test_release_strips_batch_primary(self):
        self.write("20260701-000001-primary.md", focus="primary work")
        self.write("20260701-000002-comp-a.md", focus="companion a")
        q.claim_batch("20260701-000001-primary", ["20260701-000002-comp-a"])
        res = q.release("20260701-000002-comp-a")
        self.assertEqual(res["status"], "released")
        fm = q._read_frontmatter(self.queue / "20260701-000002-comp-a.md")
        self.assertEqual(fm["status"], "queued")
        self.assertNotIn("batch-primary", fm)

    def test_cli_exit_codes_keyed_off_primary(self):
        self.write("20260701-000001-primary.md", focus="p")
        self.write("20260701-000002-comp.md", focus="c")
        self.assertEqual(
            q.main(
                [
                    "claim-batch",
                    "20260701-000001-primary",
                    "20260701-000002-comp",
                    "--json",
                ]
            ),
            0,
        )
        # primary already in picked/ -> exit 4, same contract as single claim
        self.assertEqual(
            q.main(["claim-batch", "20260701-000001-primary", "--json"]), 4
        )


class TestCli(QueueTestBase):
    def test_claim_exit_codes(self):
        self.write("20260531-141200-auth.md", focus="auth")
        self.assertEqual(q.main(["claim", "20260531-141200-auth", "--json"]), 0)
        self.assertEqual(
            q.main(["claim", "20260531-141200-auth", "--json"]), 4
        )  # now in picked/ -> already-claimed
        self.assertEqual(q.main(["list", "--json"]), 0)


class TestBlockedBy(QueueTestBase):
    """Tests for the blocked-by dependency tracking feature."""

    def test_list_not_blocked_when_no_deps(self):
        self.write("20260101-000000-a.md", focus="no deps")
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["blocked"])

    def test_list_blocked_when_dep_in_queue(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])
        briefs = {b["filename"]: b for b in q.list_queue()["briefs"]}
        self.assertFalse(briefs["20260101-000000-dep.md"]["blocked"])
        self.assertTrue(briefs["20260101-000001-main.md"]["blocked"])

    def test_list_blocked_when_dep_picked_but_not_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dep.md").write_text(
            _picked_brief("dep", status="picked"), encoding="utf-8"
        )
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep"])
        briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["blocked"])

    def test_list_not_blocked_when_dep_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dep.md").write_text(
            _picked_brief("dep", status="done"), encoding="utf-8"
        )
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep"])
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["blocked"])

    def test_list_not_blocked_when_dep_not_found(self):
        """Lenient: a missing (stale) dep ID is treated as satisfied."""
        self.write(
            "20260101-000001-main.md", focus="needs dep", blocked_by=["stale-id-xyz"]
        )
        briefs = q.list_queue()["briefs"]
        self.assertFalse(briefs[0]["blocked"])

    def test_claim_warns_when_dep_unresolved(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])
        res = q.claim("20260101-000001-main")
        self.assertEqual(res["status"], "claimed")
        self.assertTrue(
            any(
                "blocked by dep-id (active dependency reference)" in w
                for w in res["warnings"]
            )
        )

    def test_claim_no_warnings_when_dep_done(self):
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dep.md").write_text(
            _picked_brief("dep", status="done"), encoding="utf-8"
        )
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep"])
        res = q.claim("20260101-000001-main")
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["warnings"], [])

    def test_claim_no_warnings_when_dep_not_found(self):
        """Lenient: stale dep IDs do not produce warnings."""
        self.write(
            "20260101-000001-main.md", focus="needs dep", blocked_by=["stale-id-xyz"]
        )
        res = q.claim("20260101-000001-main")
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["warnings"], [])

    def test_claim_always_has_warnings_key(self):
        """All claim outcomes include a warnings key."""
        self.write("20260101-000000-a.md", focus="plain")
        res = q.claim("20260101-000000-a")
        self.assertIn("warnings", res)
        self.assertEqual(res["warnings"], [])

    def test_list_blocks_on_malformed_and_ambiguous_dependencies(self):
        self.write(
            "20260101-000000-dep.md",
            focus="the prereq",
            brief_id="dep-id",
        )
        self.write(
            "20260604-100000-handoff-related-field-autodetect.md",
            focus="ambiguous a",
        )
        self.write(
            "20260604-110000-handoff-related-field-autodetect.md",
            focus="ambiguous b",
        )
        self.write(
            "20260101-000003-main.md",
            focus="needs dep",
            blocked_by=[
                "dep-id",
                "handoff-related-field-autodetect",
                "dep-id, other-dep",
                42,
            ],
        )
        briefs = {b["filename"]: b for b in q.list_queue()["briefs"]}
        self.assertFalse(briefs["20260101-000000-dep.md"]["blocked"])
        self.assertTrue(briefs["20260101-000003-main.md"]["blocked"])

    def test_claim_warnings_include_state_bearing_dependency_diagnostics(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])

        res = q.claim("20260101-000001-main")

        self.assertEqual(res["status"], "claimed")
        self.assertTrue(
            any(
                "blocked by dep-id (active dependency reference)" in w
                for w in res["warnings"]
            )
        )

    def test_claim_warnings_include_ambiguous_dependency_diagnostics(self):
        self.write(
            "20260604-100000-handoff-related-field-autodetect.md", focus="ambiguous a"
        )
        self.write(
            "20260604-110000-handoff-related-field-autodetect.md", focus="ambiguous b"
        )
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["handoff-related-field-autodetect"],
        )

        res = q.claim("20260101-000001-main")

        self.assertEqual(res["status"], "claimed")
        self.assertTrue(
            any("ambiguous dependency reference" in w for w in res["warnings"])
        )

    def test_claim_warnings_include_malformed_raw_value(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["dep-id, other-dep"],
        )

        res = q.claim("20260101-000001-main")

        self.assertEqual(res["status"], "claimed")
        self.assertTrue(
            any(
                "blocked by dep-id, other-dep (malformed dependency reference" in w
                for w in res["warnings"]
            )
        )

    def test_resolution_does_not_mutate_dependency_bytes(self):
        dep = self.write(
            "20260101-000000-dep.md", focus="the prereq", brief_id="dep-id"
        )
        before = dep.read_bytes()
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])

        q.list_queue()
        q.claim("20260101-000001-main")

        self.assertEqual(dep.read_bytes(), before)

    def test_comma_joined_dependency_with_active_head_is_still_malformed(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["dep-id, other-dep"],
        )

        listed = q.list_queue()["briefs"][0]
        self.assertTrue(listed["blocked"])
        res = q.claim("20260101-000001-main")
        self.assertEqual(res["status"], "claimed")
        self.assertTrue(
            any(
                "blocked by dep-id, other-dep (malformed dependency reference" in w
                for w in res["warnings"]
            )
        )


class TestExternalBlocker(QueueTestBase):
    """The optional `blocked-on:` external blocker: listing, claim warnings,
    and the `unblock` subcommand."""

    _BLOCKER = "upstream datalena release must land"

    def _one(self, filename: str = "20260101-000001-main.md") -> dict:
        return {b["filename"]: b for b in q.list_queue()["briefs"]}[filename]

    def test_list_reports_blocked_and_exposes_blocked_on(self):
        self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        brief = self._one()
        self.assertTrue(brief["blocked"])
        self.assertEqual(brief["blocked_on"], self._BLOCKER)

    def test_list_without_field_is_unchanged(self):
        self.write("20260101-000001-main.md", focus="plain work")
        brief = self._one()
        self.assertIsNone(brief["blocked_on"])
        self.assertFalse(brief["blocked"])
        self.assertEqual(brief["focus"], "plain work")
        self.assertEqual(brief["dependency_diagnostics"], [])

    def test_list_blank_value_treated_as_absent(self):
        self.write("20260101-000001-empty.md", focus="empty", extra='blocked-on: ""')
        self.write(
            "20260101-000002-space.md", focus="spaces", extra='blocked-on: "   "'
        )
        briefs = {b["filename"]: b for b in q.list_queue()["briefs"]}
        self.assertIsNone(briefs["20260101-000001-empty.md"]["blocked_on"])
        self.assertFalse(briefs["20260101-000001-empty.md"]["blocked"])
        self.assertIsNone(briefs["20260101-000002-space.md"]["blocked_on"])
        self.assertFalse(briefs["20260101-000002-space.md"]["blocked"])

    def test_list_blocked_by_only_brief_unchanged(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])
        brief = self._one()
        self.assertIsNone(brief["blocked_on"])
        self.assertTrue(brief["blocked"])

    def test_claim_succeeds_and_warns_naming_the_blocker(self):
        self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        res = q.claim("20260101-000001-main")
        self.assertEqual(res["status"], "claimed")
        self.assertTrue(any(self._BLOCKER in w for w in res["warnings"]))

    def test_unblock_removes_field_and_preserves_every_other_key(self):
        p = self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            brief_id="main-id",
            extra=f"blocked-on: {self._BLOCKER}",
            blocked_by=["dep-id"],
        )
        res = q.unblock("20260101-000001-main")
        self.assertEqual(res["status"], "unblocked")
        self.assertTrue(res["cleared"])
        self.assertEqual(res["id"], "main-id")
        self.assertEqual(res["path"], str(p))
        fm = q._read_frontmatter(p)
        self.assertNotIn("blocked-on", fm)
        self.assertEqual(fm.get("blocked-by"), ["dep-id"])
        self.assertEqual(fm.get("id"), "main-id")
        self.assertEqual(fm.get("focus"), "waiting on another repo")
        self.assertEqual(fm.get("status"), "queued")
        self.assertIn("## Focus", p.read_text(encoding="utf-8"))
        listed = self._one()
        self.assertIsNone(listed["blocked_on"])
        self.assertFalse(listed["blocked"])  # stale dep-id is satisfied; external gone

    def test_second_unblock_is_noop_reporting_nothing_cleared(self):
        p = self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        self.assertTrue(q.unblock("20260101-000001-main")["cleared"])
        before = p.read_bytes()
        res = q.unblock("20260101-000001-main")
        # A distinct status from a real clear (`unblocked`): the no-op changed
        # nothing on disk, so `_BACKUP_ON` must not match it.
        self.assertEqual(res["status"], "nothing-to-clear")
        self.assertFalse(res["cleared"])
        self.assertEqual(p.read_bytes(), before)

    def test_unblock_unknown_id_reports_none(self):
        res = q.unblock("missing-id-xyz")
        self.assertEqual(res["status"], "none")
        self.assertFalse(res["cleared"])
        self.assertIsNone(res["path"])

    def test_human_list_shows_blocker_text(self):
        self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(q.main(["list"]), 0)
        printed = out.getvalue()
        self.assertIn("[blocked — waiting on prerequisites]", printed)
        self.assertIn(f"blocked-on: {self._BLOCKER}", printed)

    def test_cli_unblock_json_reports_cleared(self):
        p = self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            brief_id="main-id",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = q.main(["unblock", "20260101-000001-main", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "unblocked")
        self.assertTrue(data["cleared"])
        self.assertEqual(data["id"], "main-id")
        self.assertEqual(data["path"], str(p))
        self.assertNotIn("blocked-on", q._read_frontmatter(p))

    def test_cli_unblock_human_reports_cleared_id_and_path(self):
        p = self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            brief_id="main-id",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(q.main(["unblock", "20260101-000001-main"]), 0)
            self.assertEqual(q.main(["unblock", "20260101-000001-main"]), 0)
        printed = out.getvalue()
        self.assertIn(f"unblocked: main-id (cleared: true) {p}", printed)
        self.assertIn(f"nothing-to-clear: main-id (cleared: false) {p}", printed)

    def test_noop_unblock_does_not_trigger_git_backup(self):
        """A no-op changed nothing on disk, so `_BACKUP_ON` must not match it
        (`_git_backup` would `git add -A` unrelated pending queue changes)."""
        self.write("20260101-000001-main.md", focus="plain work")
        out = io.StringIO()
        with patch.object(q, "_git_backup") as backup, patch("sys.stdout", out):
            code = q.main(["unblock", "20260101-000001-main", "--json"])
        self.assertEqual(code, 0)
        backup.assert_not_called()

    def test_real_unblock_triggers_git_backup(self):
        self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        out = io.StringIO()
        with patch.object(q, "_git_backup") as backup, patch("sys.stdout", out):
            code = q.main(["unblock", "20260101-000001-main", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(backup.called)

    def test_unblock_rolls_back_when_post_write_validation_fails(self):
        """A brief that parses but lacks `status` fails `validate_brief` after
        the field is removed; the pre-mutation content is restored."""
        original = (
            "---\nfocus: external blocker only\n"
            "blocked-on: upstream datalena release must land\n"
            "---\n\n## Focus\n\nexternal blocker only\n"
        )
        p = self.queue / "20260101-000001-nostatus.md"
        p.write_text(original, encoding="utf-8")
        res = q.unblock("20260101-000001-nostatus")
        self.assertEqual(res["status"], "write-verification-failed")
        self.assertFalse(res["cleared"])
        self.assertIsNotNone(res["error"])
        self.assertEqual(p.read_text(encoding="utf-8"), original)

    def test_unblock_restores_original_when_removal_write_fails(self):
        """An OSError from a partial/truncating write must not leave the brief
        damaged: the error path restores the pre-mutation content."""
        p = self.write(
            "20260101-000001-main.md",
            focus="waiting on another repo",
            extra=f"blocked-on: {self._BLOCKER}",
        )
        original = p.read_text(encoding="utf-8")

        def _truncate_then_fail(path, key):
            Path(path).write_text("", encoding="utf-8")
            raise OSError("simulated partial write")

        with patch.object(q, "_remove_fm_field", side_effect=_truncate_then_fail):
            res = q.unblock("20260101-000001-main")
        self.assertEqual(res["status"], "error")
        self.assertFalse(res["cleared"])
        self.assertIn("simulated partial write", res["error"])
        self.assertEqual(p.read_text(encoding="utf-8"), original)


class TestPremiseDriftWarning(QueueTestBase):
    """Tests for the claim-time premise-drift age warning."""

    def _created(self, days_ago: float) -> str:
        when = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=days_ago)
        return when.isoformat()

    def test_claim_warns_when_brief_older_than_threshold(self):
        self.write(
            "20260101-000000-old.md",
            focus="stale ask",
            extra=f"created: {self._created(q.PREMISE_DRIFT_THRESHOLD_DAYS + 1)}",
        )
        res = q.claim("20260101-000000-old")
        self.assertEqual(res["status"], "claimed")
        self.assertTrue(any("premise may have drifted" in w for w in res["warnings"]))

    def test_claim_no_warning_when_brief_recent(self):
        self.write(
            "20260101-000000-fresh.md",
            focus="new ask",
            extra=f"created: {self._created(1)}",
        )
        res = q.claim("20260101-000000-fresh")
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["warnings"], [])

    def test_claim_no_warning_when_created_missing(self):
        """Lenient: no created field never produces a drift warning."""
        self.write("20260101-000000-nodate.md", focus="no created field")
        res = q.claim("20260101-000000-nodate")
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["warnings"], [])

    def test_claim_no_warning_when_created_unparsable(self):
        """Lenient: a malformed created value never produces a drift warning."""
        self.write(
            "20260101-000000-badd.md",
            focus="bad date",
            extra="created: not-a-date",
        )
        res = q.claim("20260101-000000-badd")
        self.assertEqual(res["status"], "claimed")
        self.assertEqual(res["warnings"], [])


class TestSetFmListField(QueueTestBase):
    """Tests for the _set_fm_list_field helper."""

    def test_write_new_list_field(self):
        """Writing a new list field to a brief that has none adds it to frontmatter."""
        p = self.write("20260101-000000-a.md", focus="some work")
        q._set_fm_list_field(p, "related", ["id-a", "id-b"])
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["id-a", "id-b"])

    def test_replace_existing_list_field(self):
        """Writing to a brief that already has a related list replaces it (idempotent)."""
        p = self.write("20260101-000000-a.md", focus="some work", related=["old-id"])
        q._set_fm_list_field(p, "related", ["new-id"])
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["new-id"])

    def test_idempotent_same_values(self):
        """Writing the same values twice produces no duplicates."""
        p = self.write("20260101-000000-a.md", focus="some work", related=["id-a"])
        q._set_fm_list_field(p, "related", ["id-a"])
        q._set_fm_list_field(p, "related", ["id-a"])
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["id-a"])

    def test_preserves_other_fields_and_body(self):
        """Writing leaves all other frontmatter fields and body unchanged."""
        p = self.write("20260101-000000-a.md", focus="some work", blocked_by=["dep-id"])
        q._set_fm_list_field(p, "related", ["id-a"])
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["id-a"])
        self.assertEqual(fm.get("blocked-by"), ["dep-id"])
        self.assertEqual(fm.get("focus"), "some work")
        content = p.read_text(encoding="utf-8")
        self.assertIn("## Focus", content)
        self.assertIn("some work", content)

    def test_empty_list_omits_field_when_present(self):
        """Writing an empty list removes a previously present field."""
        p = self.write("20260101-000000-a.md", focus="some work", related=["id-a"])
        q._set_fm_list_field(p, "related", [])
        fm = q._read_frontmatter(p)
        self.assertNotIn("related", fm)

    def test_empty_list_no_field_is_noop(self):
        """Writing an empty list when field is absent leaves frontmatter unchanged."""
        p = self.write("20260101-000000-a.md", focus="some work")
        q._set_fm_list_field(p, "related", [])
        fm = q._read_frontmatter(p)
        self.assertNotIn("related", fm)
        self.assertEqual(fm.get("focus"), "some work")

    def test_does_not_clobber_blocked_by(self):
        """Writing related list does not touch blocked-by entries."""
        p = self.write(
            "20260101-000000-a.md",
            focus="some work",
            blocked_by=["dep-id"],
            related=["old-id"],
        )
        q._set_fm_list_field(p, "related", ["new-id"])
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["new-id"])
        self.assertEqual(fm.get("blocked-by"), ["dep-id"])

    def test_zero_indent_existing_list_stays_valid_yaml(self):
        """A pre-existing list field rendered in PyYAML's zero-indent block-
        sequence style (`serialize_frontmatter`'s own canonical style -- the
        dash aligns with the key, no 2-space indent) must still be spliced
        out correctly, not left behind as an orphaned top-level line.

        Regression for a live incident (2026-09-14, brief
        20260914-183750-link-yaml-round-trip-block): `_is_fm_continuation`
        only recognized a 2-space-indented `  - item` as a continuation line,
        so a zero-indent `- item` following the field being replaced was
        treated as a new top-level line and left in place -- producing a
        bare `-` sequence item at the mapping's top level, which PyYAML
        cannot parse ("expected <block end>, but found '-'").
        """
        fm_text = serialize_frontmatter(
            {
                "id": "20260101-000000-a",
                "focus": "a fairly long focus line: with a colon, so it "
                "renders as a |- literal block scalar the way a real "
                "brief's focus does",
                "related": ["existing-id"],
                "status": "queued",
            }
        )
        p = self.queue / "20260101-000000-a.md"
        p.write_text(f"---\n{fm_text}---\n\n## Focus\n\nsome work\n", encoding="utf-8")

        # Sanity check: the fixture really does use the zero-indent style.
        self.assertIn("\nrelated:\n- existing-id\n", p.read_text(encoding="utf-8"))

        q._set_fm_list_field(p, "related", ["existing-id", "new-id"])

        content = p.read_text(encoding="utf-8")
        fm = q._read_frontmatter(p)
        self.assertEqual(fm.get("related"), ["existing-id", "new-id"])
        self.assertEqual(fm.get("status"), "queued")
        # No orphaned top-level "- existing-id" line left behind after the split.
        self.assertNotIn("\n- existing-id\n", content)


class TestLink(QueueTestBase):
    """Tests for work_queue.link() — AC-007..011."""

    def test_symmetric_write(self):
        """link(a, b) writes b into a.related and a into b.related (AC-007)."""
        self.write("20260101-000001-alpha.md", focus="alpha task")
        self.write("20260101-000002-beta.md", focus="beta task")
        result = q.link("20260101-000001-alpha", "20260101-000002-beta")
        self.assertEqual(result["status"], "linked")
        self.assertEqual(len(result["paths"]), 2)
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        fm_b = q._read_frontmatter(self.queue / "20260101-000002-beta.md")
        self.assertIn("20260101-000002-beta", fm_a.get("related", []))
        self.assertIn("20260101-000001-alpha", fm_b.get("related", []))

    def test_idempotent(self):
        """Calling link twice produces no duplicates and both calls succeed (AC-008)."""
        self.write("20260101-000001-alpha.md", focus="alpha task")
        self.write("20260101-000002-beta.md", focus="beta task")
        r1 = q.link("20260101-000001-alpha", "20260101-000002-beta")
        r2 = q.link("20260101-000001-alpha", "20260101-000002-beta")
        self.assertEqual(r1["status"], "linked")
        self.assertEqual(r2["status"], "linked")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        fm_b = q._read_frontmatter(self.queue / "20260101-000002-beta.md")
        self.assertEqual(fm_a.get("related", []).count("20260101-000002-beta"), 1)
        self.assertEqual(fm_b.get("related", []).count("20260101-000001-alpha"), 1)

    def test_no_clobber_existing_related(self):
        """Pre-existing related entries are preserved alongside the new link (AC-009)."""
        self.write(
            "20260101-000001-alpha.md", focus="alpha", extra="related:\n  - existing-id"
        )
        self.write("20260101-000002-beta.md", focus="beta")
        q.link("20260101-000001-alpha", "20260101-000002-beta")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        related_a = fm_a.get("related", [])
        self.assertIn("existing-id", related_a)
        self.assertIn("20260101-000002-beta", related_a)

    def test_no_clobber_blocked_by(self):
        """blocked-by entries on both files are unchanged by link (AC-009)."""
        self.write("20260101-000001-alpha.md", focus="alpha", blocked_by=["prereq-id"])
        self.write("20260101-000002-beta.md", focus="beta", blocked_by=["other-prereq"])
        q.link("20260101-000001-alpha", "20260101-000002-beta")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        fm_b = q._read_frontmatter(self.queue / "20260101-000002-beta.md")
        self.assertEqual(fm_a.get("blocked-by"), ["prereq-id"])
        self.assertEqual(fm_b.get("blocked-by"), ["other-prereq"])

    def test_none_identifier(self):
        """link with a missing identifier returns none and makes no changes (AC-010)."""
        self.write("20260101-000002-beta.md", focus="beta")
        result = q.link("missing-id-xyz", "20260101-000002-beta")
        self.assertEqual(result["status"], "none")
        self.assertEqual(result["paths"], [])
        fm_b = q._read_frontmatter(self.queue / "20260101-000002-beta.md")
        self.assertFalse(fm_b.get("related"))

    def test_ambiguous_identifier(self):
        """link with an ambiguous identifier returns ambiguous and makes no changes (AC-010)."""
        self.write("20260101-000001-shared-prefix-a.md", focus="a")
        self.write("20260101-000001-shared-prefix-b.md", focus="b")
        self.write("20260101-000002-target.md", focus="target")
        result = q.link("20260101-000001-shared-prefix", "20260101-000002-target")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["paths"], [])
        fm_t = q._read_frontmatter(self.queue / "20260101-000002-target.md")
        self.assertFalse(fm_t.get("related"))

    def test_resolve_across_queue_and_picked(self):
        """link resolves a in queue/ and b in picked/ (AC-007 across locations)."""
        self.write("20260101-000001-alpha.md", focus="alpha")
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "20260101-000002-beta.md").write_text(
            _picked_brief("beta", status="picked"), encoding="utf-8"
        )
        result = q.link("20260101-000001-alpha", "20260101-000002-beta")
        self.assertEqual(result["status"], "linked")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        fm_b = q._read_frontmatter(self.picked / "20260101-000002-beta.md")
        self.assertIn("20260101-000002-beta", fm_a.get("related", []))
        self.assertIn("20260101-000001-alpha", fm_b.get("related", []))

    def test_cli_json_linked(self):
        """--json output has status=linked and two paths on success (AC-011)."""
        self.write("20260101-000001-alpha.md", focus="alpha")
        self.write("20260101-000002-beta.md", focus="beta")
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = q.main(
                ["link", "20260101-000001-alpha", "20260101-000002-beta", "--json"]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "linked")
        self.assertEqual(len(data["paths"]), 2)
        self.assertIsNone(data["error"])

    def test_cli_json_none(self):
        """--json output has status=none and exit code 1 when identifier missing (AC-011)."""
        self.write("20260101-000002-beta.md", focus="beta")
        out = io.StringIO()
        with patch("sys.stdout", out):
            code = q.main(["link", "missing-id-xyz", "20260101-000002-beta", "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "none")

    def test_self_link_noop(self):
        """Self-link (same brief both args) is a no-op success — writes nothing."""
        self.write("20260101-000001-alpha.md", focus="alpha")
        result = q.link("20260101-000001-alpha", "20260101-000001-alpha")
        self.assertEqual(result["status"], "linked")
        fm = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        self.assertNotIn("20260101-000001-alpha", fm.get("related") or [])

    def test_picked_done_still_resolvable(self):
        """A picked brief with status=done can still be found and linked."""
        self.write("20260101-000001-alpha.md", focus="alpha")
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "20260101-000002-done-brief.md").write_text(
            _picked_brief("done work", status="done"), encoding="utf-8"
        )
        result = q.link("20260101-000001-alpha", "20260101-000002-done-brief")
        self.assertEqual(result["status"], "linked")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        self.assertIn("20260101-000002-done-brief", fm_a.get("related", []))

    def test_link_target_with_canonical_zero_indent_related_list(self):
        """link() against a target brief whose `related:` list was written in
        `serialize_frontmatter`'s canonical zero-indent style -- exactly the
        real-world shape of a brief already carrying `suggested-skills:` /
        `related:` from triage -- must not corrupt the target's frontmatter.

        Regression for 2026-09-14 live incident: `worktrail-work-queue link`
        against such a brief failed with "write verification failed (rolled
        back): invalid YAML frontmatter" and the link never happened.
        """
        self.write("20260101-000001-alpha.md", focus="alpha task")
        target_fm = serialize_frontmatter(
            {
                "id": "20260101-000002-beta",
                "focus": "a fairly long focus line: with a colon, so it "
                "renders as a |- literal block scalar the way a real "
                "brief's focus does",
                "related": ["some-other-brief"],
                "suggested-skills": ["worktrail-repo-init"],
                "status": "queued",
            }
        )
        target_path = self.queue / "20260101-000002-beta.md"
        target_path.write_text(
            f"---\n{target_fm}---\n\n## Focus\n\nbeta task\n", encoding="utf-8"
        )

        result = q.link("20260101-000001-alpha", "20260101-000002-beta")

        self.assertEqual(result["status"], "linked")
        fm_a = q._read_frontmatter(self.queue / "20260101-000001-alpha.md")
        fm_b = q._read_frontmatter(target_path)
        self.assertIn("20260101-000002-beta", fm_a.get("related", []))
        self.assertIn("20260101-000001-alpha", fm_b.get("related", []))
        self.assertIn("some-other-brief", fm_b.get("related", []))
        self.assertEqual(fm_b.get("suggested-skills"), ["worktrail-repo-init"])


class TestRelatedAndLink(QueueTestBase):
    """AC-021: test scenarios for the related field not covered by TestLink."""

    def test_stale_id_lenience_in_list(self):
        """list_queue() returns a brief with a stale related ID without error;
        the stale ID appears in the related array and blocked is false (AC-021)."""
        self.write("20260101-000001-alpha.md", focus="alpha", related=["stale-xyz-999"])
        briefs = q.list_queue()["briefs"]
        self.assertEqual(len(briefs), 1)
        self.assertFalse(briefs[0]["blocked"])
        self.assertEqual(briefs[0].get("related"), ["stale-xyz-999"])

    def test_list_json_related_array_empty_when_absent(self):
        """`list --json` emits related: [] for a brief with no related field (AC-021)."""
        self.write("20260101-000001-alpha.md", focus="alpha")
        briefs = q.list_queue()["briefs"]
        self.assertEqual(len(briefs), 1)
        self.assertEqual(briefs[0].get("related"), [])

    def test_list_json_related_array_present_when_set(self):
        """`list --json` emits the stored related IDs for a brief with related set (AC-021)."""
        self.write("20260101-000001-alpha.md", focus="alpha", related=["id-x", "id-y"])
        briefs = q.list_queue()["briefs"]
        self.assertEqual(len(briefs), 1)
        self.assertEqual(briefs[0].get("related"), ["id-x", "id-y"])


class TestDoneSurfacesRelatedStillOpen(QueueTestBase):
    """Closing a brief with `related:` entries surfaces siblings still open
    in queue/ or picked/ (non-blocking, advisory only)."""

    def test_done_surfaces_related_sibling_still_in_queue(self):
        self.write(
            "20260824-164124-alpha.md",
            focus="alpha",
            brief_id="20260824-164124-alpha",
            related=["20260825-152530-beta"],
        )
        self.write("20260825-152530-beta.md", focus="beta")
        q.claim("20260824-164124-alpha")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        self.assertEqual(len(res["related_still_open"]), 1)
        sibling = res["related_still_open"][0]
        self.assertEqual(sibling["id"], "20260825-152530-beta")
        self.assertEqual(sibling["status"], "queued")

    def test_done_surfaces_related_sibling_still_picked(self):
        self.write(
            "20260824-164124-alpha.md",
            focus="alpha",
            related=["20260825-152530-beta"],
        )
        self.write("20260825-152530-beta.md", focus="beta")
        q.claim("20260824-164124-alpha")
        q.claim("20260825-152530-beta")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        sibling = res["related_still_open"][0]
        self.assertEqual(sibling["id"], "20260825-152530-beta")
        self.assertEqual(sibling["status"], "picked")

    def test_done_omits_field_when_related_sibling_already_done(self):
        self.write(
            "20260824-164124-alpha.md",
            focus="alpha",
            related=["20260825-152530-beta"],
        )
        self.write("20260825-152530-beta.md", focus="beta")
        q.claim("20260825-152530-beta")
        q.done("20260825-152530-beta")
        q.claim("20260824-164124-alpha")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        self.assertNotIn("related_still_open", res)

    def test_done_omits_field_when_no_related_entries(self):
        self.write("20260824-164124-alpha.md", focus="alpha")
        q.claim("20260824-164124-alpha")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        self.assertNotIn("related_still_open", res)

    def test_done_skips_unresolvable_related_id(self):
        self.write(
            "20260824-164124-alpha.md",
            focus="alpha",
            related=["stale-id-that-does-not-resolve"],
        )
        q.claim("20260824-164124-alpha")
        res = q.done("20260824-164124-alpha")
        self.assertEqual(res["status"], "done")
        self.assertNotIn("related_still_open", res)


if __name__ == "__main__":
    unittest.main(verbosity=1)


class TriageSubcommand(unittest.TestCase):
    """feat/release-triage: `work_queue triage <id> blocker|deferred|clear`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "queue").mkdir()
        (self.base / "picked").mkdir()
        os.environ["WORK_QUEUE_DIR"] = str(self.base)
        self.brief = self.base / "queue" / "20260801-000000-triage-me.md"
        self.brief.write_text(
            "---\nid: 20260801-000000-triage-me\nstatus: queued\n---\n\n## Focus\n\nwork\n"
        )

    def tearDown(self):
        os.environ.pop("WORK_QUEUE_DIR", None)
        self._tmp.cleanup()

    def test_set_blocker_and_list_reports_it(self):
        res = q.set_triage("20260801-000000-triage-me", "blocker")
        self.assertEqual(res["status"], "triaged")
        self.assertIn("triage: blocker", self.brief.read_text())
        listed = q.list_queue()["briefs"][0]
        self.assertEqual(listed["triage"], "blocker")

    def test_reclassify_replaces_in_place(self):
        q.set_triage("20260801-000000-triage-me", "blocker")
        q.set_triage("20260801-000000-triage-me", "deferred")
        text = self.brief.read_text()
        self.assertIn("triage: deferred", text)
        self.assertNotIn("triage: blocker", text)

    def test_clear_removes_field(self):
        q.set_triage("20260801-000000-triage-me", "blocker")
        res = q.set_triage("20260801-000000-triage-me", "clear")
        self.assertEqual(res["status"], "triaged")
        self.assertNotIn("triage:", self.brief.read_text())
        self.assertIsNone(q.list_queue()["briefs"][0]["triage"])

    def test_invalid_value_rejected(self):
        res = q.set_triage("20260801-000000-triage-me", "urgent")
        self.assertEqual(res["status"], "error")

    def test_picked_brief_can_be_triaged(self):
        picked = self.base / "picked" / "20260801-000001-claimed.md"
        picked.write_text(
            "---\nid: 20260801-000001-claimed\nstatus: picked\n---\n\n## Focus\n\nwork\n"
        )
        res = q.set_triage("20260801-000001-claimed", "deferred")
        self.assertEqual(res["status"], "triaged")
        self.assertIn("triage: deferred", picked.read_text())

    def test_unknown_id_reports_none(self):
        res = q.set_triage("20269999-000000-nope", "blocker")
        self.assertEqual(res["status"], "none")

    def test_body_untouched_by_triage_write(self):
        before_body = self.brief.read_text().split("---", 2)[2]
        q.set_triage("20260801-000000-triage-me", "blocker")
        after_body = self.brief.read_text().split("---", 2)[2]
        self.assertEqual(before_body, after_body)


class TestDependencyDiagnostics(QueueTestBase):
    """`list_queue()`'s per-brief `dependency_diagnostics` field and the
    `list` human-output repair warnings it feeds.

    Regression for the 2026-08-18 incident: a brief whose single `blocked-by`
    item comma-joined three IDs read as an ordinary `blocked: True` with no
    signal anywhere that the value could never resolve.
    """

    def _entries(self, filename: str) -> list[dict]:
        briefs = {b["filename"]: b for b in q.list_queue()["briefs"]}
        return briefs[filename]["dependency_diagnostics"]

    def _list_output(self) -> str:
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(q.main(["list"]), 0)
        return out.getvalue()

    def test_list_queue_indexes_dependency_ids_once_per_folder(self):
        self.write("20260101-000000-dep.md", focus="prerequisite", brief_id="dep-id")
        self.write("20260101-000001-main-a.md", focus="first", blocked_by=["dep-id"])
        self.write("20260101-000002-main-b.md", focus="second", blocked_by=["dep-id"])
        with patch.object(
            q, "_resolution_index", wraps=q._resolution_index
        ) as build_index:
            briefs = q.list_queue()["briefs"]

        self.assertEqual(build_index.call_count, 2)
        blocked = {brief["filename"]: brief["blocked"] for brief in briefs}
        self.assertTrue(blocked["20260101-000001-main-a.md"])
        self.assertTrue(blocked["20260101-000002-main-b.md"])

    def test_malformed_reference_reported(self):
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["dep-id, other-dep"],
        )
        entries = self._entries("20260101-000001-main.md")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["raw"], "dep-id, other-dep")
        self.assertIsNone(entries[0]["reference"])
        self.assertEqual(entries[0]["state"], "malformed")
        self.assertEqual(entries[0]["candidates"], [])

    def test_ambiguous_reference_reported_with_candidates(self):
        self.write("20260604-100000-handoff-autodetect.md", focus="ambiguous a")
        self.write("20260604-110000-handoff-autodetect.md", focus="ambiguous b")
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["handoff-autodetect"],
        )
        entries = self._entries("20260101-000001-main.md")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["state"], "ambiguous")
        self.assertEqual(entries[0]["reference"], "handoff-autodetect")
        self.assertEqual(len(entries[0]["candidates"]), 2)

    def test_active_reference_reported(self):
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])
        entries = self._entries("20260101-000001-main.md")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["state"], "active")
        self.assertEqual(entries[0]["reference"], "dep-id")

    def test_satisfied_references_emit_nothing(self):
        """Done and valid-but-stale references contribute no entry."""
        self.picked.mkdir(parents=True, exist_ok=True)
        (self.picked / "dep.md").write_text(
            _picked_brief("dep", status="done"), encoding="utf-8"
        )
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["dep", "stale-id-xyz"],
        )
        briefs = q.list_queue()["briefs"]
        self.assertEqual(briefs[0]["dependency_diagnostics"], [])
        self.assertFalse(briefs[0]["blocked"])

    def test_open_decision_blocks_without_dependency_entries(self):
        self.write("20260101-000001-main.md", focus="awaiting an answer")
        with patch.object(
            q,
            "_awaiting_decision_info",
            return_value={"awaiting_decision": "dec-1", "decision_status": "open"},
        ):
            briefs = q.list_queue()["briefs"]
        self.assertTrue(briefs[0]["blocked"])
        self.assertEqual(briefs[0]["dependency_diagnostics"], [])

    def test_existing_fields_preserved(self):
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["a, b"])
        brief = q.list_queue()["briefs"][0]
        for key in (
            "filename",
            "path",
            "focus",
            "repo",
            "blocked",
            "not_yet_due",
            "awaiting_decision",
            "decision_status",
            "recently_released",
            "recently_released_by",
            "recently_released_at",
            "related",
            "triage",
            "unparsable",
            "kind",
        ):
            self.assertIn(key, brief)
        self.assertTrue(brief["blocked"])
        self.assertEqual(brief["focus"], "needs dep")
        self.assertFalse(brief["not_yet_due"])
        self.assertEqual(brief["related"], [])
        self.assertEqual(brief["kind"], "intake")

    def test_listing_stays_json_serializable_for_non_string_reference(self):
        """A bare `2026-08-18` parses as a `datetime.date`; the raw value must
        not reach `json.dumps()` unserialized and take the whole listing down."""
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["2026-08-18"],
        )
        entries = self._entries("20260101-000001-main.md")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["state"], "malformed")
        self.assertEqual(entries[0]["raw"], "2026-08-18")
        json.dumps(q.list_queue())

    def test_human_list_warns_about_malformed_raw_value(self):
        """The raw value is quoted, so an embedded comma and a trailing space
        stay unambiguous to the operator repairing the file."""
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=['"dep-id, other-dep "'],
        )
        printed = self._list_output()
        self.assertIn("20260101-000001-main.md", printed)
        self.assertIn("malformed blocked-by reference", printed)
        self.assertIn("'dep-id, other-dep '", printed)

    def test_human_list_warns_about_ambiguous_reference(self):
        self.write("20260604-100000-handoff-autodetect.md", focus="ambiguous a")
        self.write("20260604-110000-handoff-autodetect.md", focus="ambiguous b")
        self.write(
            "20260101-000001-main.md",
            focus="needs dep",
            blocked_by=["handoff-autodetect"],
        )
        printed = self._list_output()
        self.assertIn("ambiguous blocked-by reference", printed)
        self.assertIn("'handoff-autodetect'", printed)

    def test_human_list_silent_for_ordinary_blocking(self):
        """A still-active prerequisite is working as designed -- no warning."""
        self.write("20260101-000000-dep.md", focus="the prereq", brief_id="dep-id")
        self.write("20260101-000001-main.md", focus="needs dep", blocked_by=["dep-id"])
        printed = self._list_output()
        self.assertIn("[blocked — waiting on prerequisites]", printed)
        self.assertNotIn("blocked-by reference", printed)


class TestReconcileTerminalRun(QueueTestBase):
    def claim_brief(self, name, by="dispatch", extra=""):
        self.write(f"{name}.md", focus="work", brief_id=name, extra=extra)
        q.claim(name, by=by)
        return self.picked / f"{name}.md"

    def reconcile(self, ids, status, run=None, dispatch="dispatch"):
        return q.reconcile_terminal_run(
            ids, status, run or "missing.yaml", "run-1", dispatch
        )

    def test_terminal_classes_and_repeat(self):
        for status in q._IMPLEMENTATION_TERMINAL_STATES:
            with self.subTest(status=status):
                name = status
                path = self.claim_brief(name)
                run = _write_verified_run_record(str(self.base), final_status=status)
                result = self.reconcile([name], status, run)
                self.assertEqual(result["closed"], [name])
                self.assertEqual(q._read_frontmatter(path)["status"], "done")
                before = path.read_bytes()
                self.assertEqual(
                    self.reconcile([name], status, run)["skipped"][0]["id"], name
                )
                self.assertEqual(path.read_bytes(), before)
        path = self.claim_brief("planning", extra="route: C")
        self.assertEqual(
            self.reconcile(["planning"], "planned_ready_for_implementation")["closed"],
            ["planning"],
        )
        self.assertEqual(q._read_frontmatter(path)["status"], "done")
        self.claim_brief("investigation")
        self.assertEqual(
            self.reconcile(["investigation"], "investigation_complete")["closed"],
            ["investigation"],
        )
        for status in ("failed_recoverable", "blocked_external_dependency"):
            self.claim_brief(status)
            self.assertEqual(self.reconcile([status], status)["released"], [status])
            self.assertIn(
                "released-at", q._read_frontmatter(self.queue / f"{status}.md")
            )
            before = (self.queue / f"{status}.md").read_bytes()
            self.assertTrue(self.reconcile([status], status)["skipped"])
            self.assertEqual((self.queue / f"{status}.md").read_bytes(), before)

    def test_ownership_status_and_missing(self):
        self.claim_brief("own")
        live = self.claim_brief("live", by="foreign")
        unknown = self.claim_brief("unknown", by="foreign")
        q._set_fm_fields(unknown, {"claimed-by-host": "foreign-host"})
        done_path = self.claim_brief("already")
        q._set_fm_fields(done_path, {"status": "done"})
        result = self.reconcile(
            ["own", "live", "unknown", "already", "missing"], "failed_recoverable"
        )
        self.assertEqual(result["released"], ["own"])
        self.assertEqual(
            {x["id"] for x in result["skipped"]},
            {"live", "unknown", "already", "missing"},
        )
        self.assertEqual(q.claim_liveness(live), "live")
        self.assertEqual(q.claim_liveness(unknown), "unknown")

    def test_dead_claim_without_dispatch_and_refused_closure(self):
        dead = self.claim_brief("dead", by="foreign")
        q._set_fm_fields(dead, {"claimed-by-pid": str(_a_pid_that_is_gone())})
        self.assertEqual(
            self.reconcile(["dead"], "failed_recoverable", dispatch=None)["released"],
            ["dead"],
        )
        refused = self.claim_brief("refused")
        before = refused.read_bytes()
        result = self.reconcile(["refused"], "completed_and_merged")
        self.assertEqual(result["failed"][0]["id"], "refused")
        self.assertEqual(refused.read_bytes(), before)
        self.assertFalse((self.queue / "refused.md").exists())
