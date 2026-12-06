#!/usr/bin/env python3
"""Tests for run_record.py. Run: python3 test_run_record.py"""

import contextlib
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from worktrail.router import run_record
from worktrail.router.run_record import (
    ALLOWED_AGENTS,
    COMPLETION_STATES,
    DECISION_EVENTS,
    IMPLEMENTATION_COMPLETION_STATES,
    RemoteClaimError,
    _claim_ref,
    _extract_path_candidate,
    _is_stale,
    _load,
    _load_lock,
    _lock_path,
    _push_remote_claim,
    _run_liveness,
    main,
    record_decision_event,
)
from worktrail.router.run_record import (
    _active_conflicts as _active_conflicts_impl,
)


def _start(tmp, **over):
    argv = [
        "start",
        "--repo",
        over.get("repo", "/tmp/fake-repo"),
        "--request",
        over.get("request", "fix the receipt date"),
        "--route",
        over.get("route", "F"),
        "--risk",
        over.get("risk", "low"),
        "--dir",
        tmp,
    ]
    if "routing_decision" in over and over["routing_decision"] is not None:
        argv += ["--routing-decision", json.dumps(over["routing_decision"])]
    if "gates" in over and over["gates"] is not None:
        argv += ["--gates", over["gates"]]
    if "dispatch_id" in over and over["dispatch_id"] is not None:
        argv += ["--dispatch-id", over["dispatch_id"]]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    assert rc == 0
    return json.loads(out.getvalue())


def _complete_scope_review(path, item="implementation", evidence="tests pass"):
    """Record a passing scope-review entry so `finish` on an implementation-
    completion state clears the scope-completeness gate (`_enforce_scope_
    completeness_gate`). Call before any `finish` in these tests whose focus
    is unrelated to scope-completeness itself."""
    main(
        [
            "scope-review",
            path,
            "--item",
            item,
            "--status",
            "complete",
            "--evidence",
            evidence,
        ]
    )


def _legacy_record_text():
    return (
        "run_id: go-20260723-000000\n"
        "started_at: 2026-07-23T00:00:00+0000\n"
        "completed_at: null\n"
        "repository: /tmp/fake-repo\n"
        "base_branch: null\n"
        "base_commit: null\n"
        "worktree: null\n"
        "request_summary: legacy request\n"
        "selected_route: F\n"
        "route_reason: null\n"
        "risk_level: low\n"
        "agent: null\n"
        "status: route_selected\n"
        "epic: null\n"
        "feature: null\n"
        "specification: null\n"
        "handoffs_consumed:\n"
        "handoffs_created:\n"
        "skills_loaded:\n"
        "subagents_called:\n"
        "files_changed:\n"
        "tests_run:\n"
        "decisions:\n"
        "assumptions:\n"
        "deferred_work:\n"
        "scope_review:\n"
        "validation_evidence:\n"
        "failure_recovery:\n"
        "interventions:\n"
        "capacity_gate: null\n"
        "pull_request: null\n"
        "merge_decision: null\n"
        "merge_result: null\n"
        "final_status: null\n"
    )


class TestLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_start_creates_record_with_required_fields(self):
        res = _start(self.tmp)
        rec = _load(Path(res["path"]))
        for field in (
            "run_id",
            "started_at",
            "repository",
            "request_summary",
            "selected_route",
            "risk_level",
            "status",
            "decisions",
            "deferred_work",
            "final_status",
        ):
            self.assertIn(field, rec)
        self.assertEqual(rec["selected_route"], "F")
        self.assertEqual(rec["status"], "route_selected")
        self.assertIsNone(rec["final_status"])

    def test_agent_flag_accepted_values(self):
        for agent in ALLOWED_AGENTS:
            argv = [
                "start",
                "--repo",
                "/tmp/fake-repo",
                "--request",
                "test agent",
                "--route",
                "J",
                "--risk",
                "low",
                "--agent",
                agent,
                "--dir",
                self.tmp,
            ]
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(argv)
            self.assertEqual(rc, 0)
            res = json.loads(out.getvalue())
            rec = _load(Path(res["path"]))
            self.assertEqual(rec["agent"], agent)

    def test_agent_flag_invalid_value_rejected(self):
        with self.assertRaises(SystemExit):
            main(
                [
                    "start",
                    "--repo",
                    "/tmp/fake-repo",
                    "--request",
                    "test",
                    "--route",
                    "J",
                    "--risk",
                    "low",
                    "--agent",
                    "gemini",
                    "--dir",
                    self.tmp,
                ]
            )

    def test_agent_flag_omitted_defaults_to_null(self):
        res = _start(self.tmp)
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["agent"])

    def _start_with(self, *extra):
        argv = [
            "start",
            "--repo",
            "/tmp/fake-repo",
            "--request",
            "capability",
            "--route",
            "F",
            "--risk",
            "medium",
            "--dir",
            self.tmp,
            *extra,
        ]
        out = StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(main(argv), 0)
        return _load(Path(json.loads(out.getvalue())["path"]))

    def test_resolved_capability_and_dispatch_mode_are_persisted(self):
        rec = self._start_with(
            "--native-skill-available", "false", "--dispatch-mode", "adapter"
        )
        self.assertIs(rec["native_skill_available"], False)
        self.assertEqual(rec["dispatch_mode"], "adapter")

    def test_native_skill_true_roundtrips_as_a_boolean_not_a_string(self):
        rec = self._start_with(
            "--native-skill-available", "true", "--dispatch-mode", "native-skill"
        )
        self.assertIs(rec["native_skill_available"], True)

    def test_capability_fields_are_absent_when_not_supplied(self):
        rec = self._start_with()
        self.assertNotIn("native_skill_available", rec)
        self.assertNotIn("dispatch_mode", rec)

    def test_dispatch_mode_rejects_a_value_the_resolver_cannot_produce(self):
        with self.assertRaises(SystemExit):
            self._start_with("--dispatch-mode", "speculative-skill")

    def test_a_string_spelling_a_bool_literal_survives_as_a_string(self):
        # Bare `true`/`false` is now reserved for real booleans, so a request
        # summary that happens to spell one must not round-trip as a bool.
        argv = [
            "start",
            "--repo",
            "/tmp/fake-repo",
            "--request",
            "true",
            "--route",
            "F",
            "--risk",
            "medium",
            "--dir",
            self.tmp,
        ]
        out = StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(main(argv), 0)
        rec = _load(Path(json.loads(out.getvalue())["path"]))
        self.assertEqual(rec["request_summary"], "true")
        self.assertNotIsInstance(rec["request_summary"], bool)

    def test_every_resolver_dispatch_mode_is_accepted_by_the_record(self):
        for mode in run_record.DISPATCH_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(
                    self._start_with("--dispatch-mode", mode)["dispatch_mode"], mode
                )

    def test_start_with_routing_decision_roundtrips_decision_payload(self):
        routing_decision = {
            "agent_cli": "codex",
            "agent_model": "gpt-5.4-mini",
            "roles": {
                "reviewer": {"agent_cli": "claude", "agent_model": "sonnet"},
                "writer": {"agent_cli": "opencode", "agent_model": None},
            },
            "fallback": [
                {"agent_cli": "codex", "agent_model": None},
                {"agent_cli": "opencode", "agent_model": "safe/model"},
            ],
        }
        res = _start(self.tmp, routing_decision=routing_decision)
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["routing_decision"], routing_decision)
        self.assertEqual(rec["routing_decision"]["agent_cli"], "codex")
        self.assertEqual(
            rec["routing_decision"]["roles"]["reviewer"]["agent_model"], "sonnet"
        )
        self.assertEqual(
            rec["routing_decision"]["fallback"][1]["agent_model"], "safe/model"
        )

    def test_start_with_gates_persists_comma_split_list(self):
        res = _start(self.tmp, gates="never_automerge,require_human_approval")
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["gates"], ["never_automerge", "require_human_approval"])

    def test_start_with_empty_gates_flag_persists_explicit_empty_list(self):
        res = _start(self.tmp, gates="")
        rec = _load(Path(res["path"]))
        self.assertIn("gates", rec)
        self.assertEqual(rec["gates"], [])

    def test_start_without_gates_flag_omits_field(self):
        res = _start(self.tmp)
        rec = _load(Path(res["path"]))
        self.assertNotIn("gates", rec)

    def test_start_without_routing_args_keeps_current_shape(self):
        res = _start(self.tmp)
        rec = _load(Path(res["path"]))
        self.assertNotIn("routing_decision", rec)
        self.assertEqual(
            set(rec),
            {
                "run_id",
                "started_at",
                "completed_at",
                "repository",
                "base_branch",
                "base_commit",
                "worktree",
                "request_summary",
                "selected_route",
                "route_reason",
                "risk_level",
                "agent",
                "status",
                "epic",
                "feature",
                "specification",
                "expected_files",
                "handoffs_consumed",
                "handoffs_created",
                "skills_loaded",
                "subagents_called",
                "files_changed",
                "tests_run",
                "decisions",
                "pending_decisions",
                "assumptions",
                "deferred_work",
                "scope_review",
                "validation_evidence",
                "failure_recovery",
                "interventions",
                "capacity_gate",
                "pull_request",
                "merge_decision",
                "merge_result",
                "final_status",
                "updated_at",
            },
        )

    def test_same_second_starts_do_not_overwrite(self):
        first = _start(self.tmp, request="first request")
        second = _start(self.tmp, request="second request")
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(_load(Path(first["path"]))["request_summary"], "first request")
        self.assertEqual(
            _load(Path(second["path"]))["request_summary"], "second request"
        )

    def test_legacy_record_without_routing_fields_loads_and_renders(self):
        path = Path(self.tmp) / "legacy.yaml"
        path.write_text(_legacy_record_text(), encoding="utf-8")
        rec = _load(path)
        self.assertNotIn("routing_decision", rec)
        main(["set", str(path), "status", "executing"])
        main(["append", str(path), "decisions", "legacy record still renders"])
        reread = _load(path)
        self.assertEqual(reread["status"], "executing")
        self.assertEqual(reread["decisions"], ["legacy record still renders"])

    def test_set_and_append_roundtrip(self):
        res = _start(self.tmp)
        main(["set", res["path"], "status", "executing"])
        main(
            [
                "append",
                res["path"],
                "decisions",
                "classified F over G: spec contradicted",
            ]
        )
        main(["append", res["path"], "decisions", "single-worker orchestrate"])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["status"], "executing")
        self.assertEqual(len(rec["decisions"]), 2)

    def test_set_rejects_invalid_phase(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(["set", res["path"], "status", "almost-done"])

    def test_set_list_replaces_a_scalar_with_a_real_list(self):
        # `set` writes its VALUE verbatim, so a list-typed field holding a scalar
        # (e.g. a JSON blob written by `set handoffs_consumed '["a","b"]'`) had no
        # repair path; `set-list` is that path.
        res = _start(self.tmp)
        main(["set", res["path"], "handoffs_consumed", '["a","b"]'])
        self.assertEqual(_load(Path(res["path"]))["handoffs_consumed"], '["a","b"]')
        main(["set-list", res["path"], "handoffs_consumed", "a", "b"])
        self.assertEqual(_load(Path(res["path"]))["handoffs_consumed"], ["a", "b"])
        # Append works against the repaired field; the old refusal was a dead end.
        main(["append", res["path"], "handoffs_consumed", "c"])
        self.assertEqual(_load(Path(res["path"]))["handoffs_consumed"], ["a", "b", "c"])

    def test_set_list_with_no_values_writes_an_empty_list(self):
        res = _start(self.tmp)
        main(["set", res["path"], "handoffs_consumed", "[]"])
        main(["set-list", res["path"], "handoffs_consumed"])
        self.assertEqual(_load(Path(res["path"]))["handoffs_consumed"], [])

    def test_set_list_rejects_the_status_phase_field(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit) as ctx:
            main(["set-list", res["path"], "status", "executing"])
        self.assertIn("phase", str(ctx.exception))

    def test_append_scalar_refusal_names_set_list(self):
        res = _start(self.tmp)
        main(["set", res["path"], "handoffs_consumed", "one"])
        with self.assertRaises(SystemExit) as ctx:
            main(["append", res["path"], "handoffs_consumed", "two"])
        self.assertIn("set-list", str(ctx.exception))

    def test_sibling_appenders_name_set_list_on_a_scalar_field(self):
        res = _start(self.tmp)
        main(["set", res["path"], "pending_decisions", "not-a-list"])
        with self.assertRaises(SystemExit) as ctx:
            record_decision_event(res["path"], "asked", "dec-1")
        self.assertIn("set-list", str(ctx.exception))
        main(["set", res["path"], "interventions", "not-a-list"])
        with self.assertRaises(SystemExit) as ctx:
            main(
                [
                    "intervention",
                    res["path"],
                    "--category",
                    "other",
                    "--minutes",
                    "1",
                    "--tokens",
                    "1",
                    "--note",
                    "worked around a defect",
                ]
            )
        self.assertIn("set-list", str(ctx.exception))

    def test_finish_requires_explicit_completion_state(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(["finish", res["path"], "--status", "done-ish"])
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/1",
                ]
            )
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "completed_pr_open")
        self.assertEqual(rec["status"], "done")
        self.assertIsNotNone(rec["completed_at"])
        self.assertIn("pull/1", rec["pull_request"])

    def test_finish_applies_risk_label_correction_when_pr_provided(self):
        res = _start(self.tmp, route="F", risk="high")
        _complete_scope_review(res["path"])
        seen = []
        with patch(
            "worktrail.router.pr_labels.ensure_pr_risk_label",
            lambda repo, pr, risk: seen.append((repo, pr, risk)),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/3",
                    ]
                )
        self.assertEqual(
            seen,
            [(str(Path("/tmp/fake-repo")), "https://github.com/x/y/pull/3", "high")],
        )

    def test_finish_skips_label_correction_when_no_pr(self):
        res = _start(self.tmp)

        def unexpected(*_a, **_k):
            raise AssertionError("must not be called when finish carries no PR")

        with patch("worktrail.router.pr_labels.ensure_pr_risk_label", unexpected):
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", "investigation_complete"])

    def test_finish_applies_correction_for_pr_recorded_before_finish(self):
        """The correction keys off the run record's own `pull_request` field,
        not just a `--pr` flag passed to this `finish` call -- e.g. Route E
        resuming a PR opened in an earlier session."""
        res = _start(self.tmp, route="E", risk="medium")
        main(["set", res["path"], "pull_request", "https://github.com/x/y/pull/4"])
        _complete_scope_review(res["path"])
        seen = []
        with patch(
            "worktrail.router.pr_labels.ensure_pr_risk_label",
            lambda repo, pr, risk: seen.append((repo, pr, risk)),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", "completed_and_merged"])
        self.assertEqual(
            seen,
            [(str(Path("/tmp/fake-repo")), "https://github.com/x/y/pull/4", "medium")],
        )

    def test_finish_survives_label_correction_failure(self):
        """A `gh`/network failure in the post-hoc label correction must never
        crash `finish` or block writing the completion state -- reconcile_pr_
        labels.py's periodic sweep is the safety net for a correction that
        fails here."""
        res = _start(self.tmp)
        _complete_scope_review(res["path"])

        def boom(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "/tmp/fake-repo")

        with patch("worktrail.router.pr_labels.ensure_pr_risk_label", boom):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/5",
                    ]
                )
        self.assertEqual(rc, 0)
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "completed_pr_open")
        self.assertIn("pull/5", rec["pull_request"])

    def test_finish_applies_correction_when_repository_removed_after_start(self):
        """queue-triage tears down its landing worktree before `finish` runs;
        the correction must still reach `gh` (running without a cwd) rather
        than degrade into the 'risk-label correction failed' warning."""
        repo = tempfile.mkdtemp()
        res = _start(self.tmp, repo=repo, risk="medium")
        _complete_scope_review(res["path"])
        shutil.rmtree(repo)
        seen = []

        def fake_run(cmd, capture_output, text, cwd, timeout):
            seen.append((cmd[:2], cwd))
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(cmd, 0, '{"labels": []}', "")
            if cmd[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected command: {cmd}")

        out, err = StringIO(), StringIO()
        with (
            patch("worktrail.router.pr_labels.subprocess.run", fake_run),
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            rc = main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/6",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [(["gh", "pr"], None), (["gh", "api"], None)])
        self.assertNotIn("risk-label correction failed", err.getvalue())

    def test_finish_sanitizes_malformed_list_pull_request_instead_of_crashing(self):
        """A handful of pre-existing run records (older writer / hand-edited)
        hold `pull_request` as a list instead of a string. Confirmed live:
        `sweep-orphans` crashed with a raw `TypeError` deep in
        `subprocess.Popen` argv handling (not the graceful `OSError`/
        `SubprocessError` this module already documents) the first time
        anything called `finish` on such a record. `finish` must sanitize the
        field and complete instead of propagating that crash."""
        res = _start(self.tmp, request="legacy malformed pull_request")
        main(["append", res["path"], "pull_request", "https://github.com/x/y/pull/9"])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["pull_request"], ["https://github.com/x/y/pull/9"])

        def unexpected(*_a, **_k):
            raise AssertionError(
                "must not attempt a PR-label correction for malformed data"
            )

        with patch("worktrail.router.pr_labels.ensure_pr_risk_label", unexpected):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(["finish", res["path"], "--status", "failed_terminal"])
        self.assertEqual(rc, 0)
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "failed_terminal")
        self.assertIsNone(rec["pull_request"])

    def test_finish_blocks_on_blocked_merge_state(self):
        """`ci-watch-loop.md`'s merge-state guard documents `mergeStateStatus:
        BLOCKED` as a hard stop (worktrail PR #393: a stray CANCELLED run
        alongside a later SUCCESS run of the same context held branch
        protection at BLOCKED with every check green -- the loop finished
        anyway and the merge stalled indefinitely), but nothing previously
        re-checked it from here -- an agent that skipped the SKILL.md-prose
        guard could finish with the merge still blocked. This proves the
        code-enforced backstop actually blocks."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def blocked(*_a, **_k):
            return {"state": "OPEN", "mergeStateStatus": "BLOCKED"}

        with (
            patch("worktrail.router.run_record._query_merge_state", blocked),
            self.assertRaises(SystemExit),
        ):
            main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/10",
                ]
            )
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])
        self.assertEqual(rec["status"], "route_selected")

    def test_finish_proceeds_when_merge_state_clean(self):
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def clean(*_a, **_k):
            return {"state": "OPEN", "mergeStateStatus": "CLEAN"}

        def review_clean(*_a, **_k):
            return {
                "checked": True,
                "blocking": False,
                "unresolved_count": 0,
                "unaddressed": [],
            }

        with (
            patch("worktrail.router.run_record._query_merge_state", clean),
            patch("worktrail.router.check_review_threads.check", review_clean),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/11",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_proceeds_when_merge_state_check_unavailable(self):
        """`_query_merge_state` returning None (gh unavailable, network
        hiccup, unresolvable owner/repo) is 'no signal', never treated as
        'blocked' -- finish must not block on it."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def review_clean(*_a, **_k):
            return {
                "checked": True,
                "blocking": False,
                "unresolved_count": 0,
                "unaddressed": [],
            }

        with (
            patch(
                "worktrail.router.run_record._query_merge_state", lambda *a, **k: None
            ),
            patch("worktrail.router.check_review_threads.check", review_clean),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/12",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_proceeds_when_pr_already_merged_despite_blocked(self):
        """A merged PR is gone -- `mergeStateStatus` on a closed/merged PR is
        meaningless (GitHub can report a stale BLOCKED right up to the merge
        event); `state == MERGED` must short-circuit before the BLOCKED
        check, mirroring ci-watch-loop.md's own 'PR is gone' skip branch."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def merged_but_stale_blocked(*_a, **_k):
            return {"state": "MERGED", "mergeStateStatus": "BLOCKED"}

        def review_clean(*_a, **_k):
            return {
                "checked": True,
                "blocking": False,
                "unresolved_count": 0,
                "unaddressed": [],
            }

        with (
            patch(
                "worktrail.router.run_record._query_merge_state",
                merged_but_stale_blocked,
            ),
            patch("worktrail.router.check_review_threads.check", review_clean),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_and_merged",
                        "--pr",
                        "https://github.com/x/y/pull/13",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(
            _load(Path(res["path"]))["final_status"], "completed_and_merged"
        )

    def test_finish_skips_merge_state_check_when_no_pr(self):
        res = _start(self.tmp, route="F")

        def unexpected(*_a, **_k):
            raise AssertionError("must not be called when finish carries no PR")

        with patch("worktrail.router.run_record._query_merge_state", unexpected):
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", "investigation_complete"])

    def test_finish_survives_merge_state_check_crash(self):
        """A crash inside the check (import error, unexpected exception) must
        never block `finish` -- same fail-open posture as the review-thread
        gate; a query failure is the intended 'no signal' path, but an
        outright exception must not escalate into a block either."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def boom(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "gh")

        def review_clean(*_a, **_k):
            return {
                "checked": True,
                "blocking": False,
                "unresolved_count": 0,
                "unaddressed": [],
            }

        with (
            patch("worktrail.router.run_record._query_merge_state", boom),
            patch("worktrail.router.check_review_threads.check", review_clean),
        ):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/14",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_blocks_on_unresolved_review_threads(self):
        """The review-thread gate (`check_review_threads.py`) documents itself
        as meant to stop `finish()` the same way a failing check does, but
        nothing previously called it from here -- an agent that skipped the
        SKILL.md-prose step could finish with unresolved threads. This proves
        the code-enforced backstop actually blocks."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def blocking(*_a, **_k):
            return {
                "checked": True,
                "blocking": True,
                "unresolved_count": 1,
                "unaddressed": [{"path": "x.py", "line": 1}],
            }

        with (
            patch("worktrail.router.check_review_threads.check", blocking),
            self.assertRaises(SystemExit),
        ):
            main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/6",
                ]
            )
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])
        self.assertEqual(rec["status"], "route_selected")

    def test_finish_proceeds_when_review_threads_clean(self):
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def clean(*_a, **_k):
            return {
                "checked": True,
                "blocking": False,
                "unresolved_count": 0,
                "unaddressed": [],
            }

        with patch("worktrail.router.check_review_threads.check", clean):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/7",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_proceeds_when_review_thread_check_unavailable(self):
        """`checked: false` (gh unavailable, network hiccup, unresolvable
        owner/repo) is 'no signal', never treated as 'nothing unresolved' --
        finish must not block on it."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def unavailable(*_a, **_k):
            return {"checked": False, "blocking": False, "warning": "gh unavailable"}

        with patch("worktrail.router.check_review_threads.check", unavailable):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/8",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_skips_review_thread_check_when_no_pr(self):
        res = _start(self.tmp, route="F")

        def unexpected(*_a, **_k):
            raise AssertionError("must not be called when finish carries no PR")

        with patch("worktrail.router.check_review_threads.check", unexpected):
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", "investigation_complete"])

    def test_finish_survives_review_thread_check_crash(self):
        """A crash inside the check (import error, unexpected exception) must
        never block `finish` -- same fail-open posture as the label
        correction; `checked: false` is the intended 'no signal' path, but an
        outright exception must not escalate into a block either."""
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])

        def boom(*_a, **_k):
            raise FileNotFoundError(2, "No such file or directory", "gh")

        with patch("worktrail.router.check_review_threads.check", boom):
            out = StringIO()
            with patch("sys.stdout", out):
                rc = main(
                    [
                        "finish",
                        res["path"],
                        "--status",
                        "completed_pr_open",
                        "--pr",
                        "https://github.com/x/y/pull/9",
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_blocks_on_missing_scope_review(self):
        """Closes the orchestrator group-PR gate-parity gap
        (docs/specs/research/go-orchestrator-gate-parity-audit.md):
        `scope_review_failures()` previously only ran when a caller passed
        `--run` to `pre_pr_gate.py` directly, which `integrate.py`'s two
        orchestrator call sites (`--checks-only`, `--labels-only`) never did.
        `finish()` runs exactly once per run regardless of route or how many
        group PRs the orchestrator created, so enforcing the check here closes
        the gap uniformly."""
        res = _start(self.tmp, route="F")
        with self.assertRaises(SystemExit):
            main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/10",
                ]
            )
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])

    def test_finish_blocks_on_blocked_scope_item(self):
        res = _start(self.tmp, route="F")
        main(
            [
                "scope-review",
                res["path"],
                "--item",
                "edge case handling",
                "--status",
                "blocked",
                "--reason",
                "waiting on API access",
            ]
        )
        with self.assertRaises(SystemExit):
            main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_finish_blocks_on_out_of_scope_item_without_reason(self):
        # The CLI now rejects this reason at write time; inject it directly so
        # the gate-time check still covers a hand-edited record.
        res = _start(self.tmp, route="F")
        record = _load(Path(res["path"]))
        record["scope_review"] = ["out-of-scope | unrelated cleanup | not needed"]
        run_record._save(Path(res["path"]), record)
        with self.assertRaises(SystemExit):
            main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_finish_proceeds_with_complete_scope_review(self):
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")

    def test_finish_proceeds_with_properly_reasoned_out_of_scope_item(self):
        res = _start(self.tmp, route="F")
        main(
            [
                "scope-review",
                res["path"],
                "--item",
                "unrelated cleanup",
                "--status",
                "out-of-scope",
                "--reason",
                "different purpose: belongs in its own PR",
            ]
        )
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertEqual(rc, 0)

    def test_finish_skips_scope_completeness_check_for_non_implementation_states(self):
        res = _start(self.tmp, route="F")
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["finish", res["path"], "--status", "investigation_complete"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            _load(Path(res["path"]))["final_status"], "investigation_complete"
        )

    def test_scope_completeness_gate_unconditional_on_route(self):
        """Mirrors the label-correction/review-thread gates: this must not be
        route-specific -- Route F (single-worker orchestrate/`modify` pipeline)
        is exactly one of the routes that can reach the orchestrator path this
        gate exists to cover."""
        for route in ("D", "F", "G", "H"):
            res = _start(self.tmp, route=route)
            with self.assertRaises(SystemExit):
                main(["finish", res["path"], "--status", "completed_pr_open"])

    def test_route_a_blocks_implementation_completion_without_decision(self):
        res = _start(self.tmp, route="A")
        for state in (
            "completed_and_merged",
            "completed_pr_open",
            "completed_awaiting_human_approval",
        ):
            with self.assertRaises(SystemExit):
                main(["finish", res["path"], "--status", state])
            self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_route_a_allows_implementation_completion_with_recorded_decision(self):
        res = _start(self.tmp, route="A")
        main(
            [
                "append",
                res["path"],
                "decisions",
                "proceeding to Route D per user approval",
            ]
        )
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(
                [
                    "finish",
                    res["path"],
                    "--status",
                    "completed_pr_open",
                    "--pr",
                    "https://github.com/x/y/pull/2",
                ]
            )
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "completed_pr_open")

    def test_route_a_own_completions_allowed_without_decision(self):
        for state in ("investigation_complete", "planned_ready_for_implementation"):
            res = _start(self.tmp, route="A")
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", state])
            self.assertEqual(_load(Path(res["path"]))["final_status"], state)

    def test_non_route_a_unaffected_by_approval_gate(self):
        res = _start(self.tmp, route="F")
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", res["path"], "--status", "completed_and_merged"])
        self.assertEqual(
            _load(Path(res["path"]))["final_status"], "completed_and_merged"
        )

    def test_all_ten_completion_states_accepted(self):
        self.assertEqual(len(COMPLETION_STATES), 10)
        for state in COMPLETION_STATES:
            res = _start(self.tmp)
            if state in IMPLEMENTATION_COMPLETION_STATES:
                _complete_scope_review(res["path"])
            out = StringIO()
            with patch("sys.stdout", out):
                main(["finish", res["path"], "--status", state])
            self.assertEqual(_load(Path(res["path"]))["final_status"], state)

    def test_refuses_to_record_credentials(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(
                [
                    "append",
                    res["path"],
                    "decisions",
                    "set api_key=sk-live-123456 in env",
                ]
            )

    def test_values_with_special_chars_roundtrip(self):
        res = _start(self.tmp)
        tricky = 'route F: "receipt" shows #wrong date'
        main(["append", res["path"], "decisions", tricky])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["decisions"][0], tricky)

    def test_intervention_logs_structured_entries(self):
        res = _start(self.tmp)
        main(
            [
                "intervention",
                res["path"],
                "--category",
                "grounding",
                "--minutes",
                "12",
                "--tokens",
                "4000",
                "--note",
                "found existing module",
            ]
        )
        main(
            [
                "intervention",
                res["path"],
                "--category",
                "quota_wait",
                "--note",
                "session limit; slept until reset",
            ]
        )
        rec = _load(Path(res["path"]))
        self.assertEqual(len(rec["interventions"]), 2)
        self.assertIn("[grounding]", rec["interventions"][0])
        self.assertIn("found existing module", rec["interventions"][0])
        self.assertIn("[quota_wait]", rec["interventions"][1])

    def test_intervention_rejects_unknown_category(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(["intervention", res["path"], "--category", "bogus", "--note", "x"])

    def test_capacity_gate_is_structured(self):
        res = _start(self.tmp)
        main(
            [
                "capacity-gate",
                res["path"],
                "--provider",
                "claude:sonnet",
                "--provider",
                "opencode:safe/model",
                "--failure-class",
                "transport",
                "--retry-after",
                "2026-07-20T21:00:00+00:00",
                "--note",
                "all configured providers gated",
            ]
        )
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["capacity_gate"]["status"], "blocked")
        self.assertEqual(
            rec["capacity_gate"]["providers"], ["claude:sonnet", "opencode:safe/model"]
        )
        self.assertEqual(rec["capacity_gate"]["failure_class"], "transport")
        self.assertEqual(
            rec["capacity_gate"]["retry_after"], "2026-07-20T21:00:00+00:00"
        )

    def test_capacity_gate_retry_after_preserves_timezone_offset(self):
        res = _start(self.tmp)
        main(
            [
                "capacity-gate",
                res["path"],
                "--provider",
                "claude:sonnet",
                "--failure-class",
                "rate_limit",
                "--retry-after",
                "2026-09-06T02:37:55+00:00",
            ]
        )
        rec = _load(Path(res["path"]))
        stored = rec["capacity_gate"]["retry_after"]
        self.assertEqual(stored, "2026-09-06T02:37:55+00:00")
        # Consumers parse this back (agent_capacity._parse_time); it must round-trip.
        self.assertIsNotNone(datetime.fromisoformat(stored).tzinfo)

    def test_capacity_gate_rejects_non_iso_retry_after(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(
                [
                    "capacity-gate",
                    res["path"],
                    "--provider",
                    "claude:sonnet",
                    "--failure-class",
                    "rate_limit",
                    "--retry-after",
                    "tomorrow-ish",
                ]
            )

    def test_capacity_gate_handles_chain_exhaustion_same_as_single_provider(self):
        routing_decision = {
            "agent_cli": "claude",
            "agent_model": "sonnet",
            "roles": {},
            "fallback": [
                {"agent_cli": "claude", "agent_model": None},
                {"agent_cli": "codex", "agent_model": None},
                {"agent_cli": "opencode", "agent_model": None},
            ],
        }
        res = _start(self.tmp, routing_decision=routing_decision)
        main(
            [
                "capacity-gate",
                res["path"],
                "--provider",
                "claude:sonnet",
                "--provider",
                "codex:opus",
                "--provider",
                "opencode:safe/model",
                "--failure-class",
                "capacity",
                "--note",
                "all fallback providers exhausted",
            ]
        )
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["status"], "executing")
        self.assertEqual(
            rec["capacity_gate"]["providers"],
            ["claude:sonnet", "codex:opus", "opencode:safe/model"],
        )
        self.assertEqual(rec["routing_decision"], routing_decision)

    def test_scope_review_records_completion_evidence(self):
        res = _start(self.tmp)
        main(
            [
                "scope-review",
                res["path"],
                "--item",
                "seed handoff",
                "--status",
                "complete",
                "--evidence",
                "go_seed self-test",
            ]
        )
        rec = _load(Path(res["path"]))
        self.assertEqual(
            rec["scope_review"], ["complete | seed handoff | go_seed self-test"]
        )

    def test_scope_review_requires_detail(self):
        res = _start(self.tmp)
        with self.assertRaises(SystemExit):
            main(
                ["scope-review", res["path"], "--item", "smoke", "--status", "complete"]
            )


class TestScopeReviewWriteTimeValidation(unittest.TestCase):
    """`scope-review --status out-of-scope` rejects a reason that lacks the
    `different purpose:` / `user approved:` prefix at write time, so the
    mistake surfaces immediately instead of at gate time (brief 20260901-181247)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = _start(self.tmp, route="F")["path"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_out_of_scope_without_prefix_is_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            main(
                [
                    "scope-review",
                    self.path,
                    "--item",
                    "docs",
                    "--status",
                    "out-of-scope",
                    "--reason",
                    "adjacent cleanup",
                ]
            )
        self.assertIn("different purpose:", str(ctx.exception))
        self.assertEqual(run_record._load(Path(self.path))["scope_review"], [])

    def test_out_of_scope_with_prefix_is_recorded(self):
        for reason in ("different purpose: separate PR", "user approved: skip"):
            main(
                [
                    "scope-review",
                    self.path,
                    "--item",
                    "docs",
                    "--status",
                    "out-of-scope",
                    "--reason",
                    reason,
                ]
            )
        self.assertEqual(len(run_record._load(Path(self.path))["scope_review"]), 2)


class TestScopeReviewEmptyDiffCrossCheck(unittest.TestCase):
    """`_scope_review_worktree_empty_diff` cross-checks a `complete` scope-review
    entry against the actual worktree it describes -- the run-level counterpart
    to `#post-delegation-verification`'s own mandate (a self-reported string is
    not proof). Fail-open backstop: only fires when worktree + base_commit are
    both known and the worktree still exists on disk."""

    def setUp(self):
        # Run records live in a directory separate from the git repo being
        # diffed -- `_start(repo=...)` would otherwise write the run record
        # YAML itself as an untracked file inside `self.repo_dir`, masking a
        # true empty-diff case behind a `git status --porcelain` false positive.
        self.tmp = tempfile.mkdtemp()
        self.repo_dir = Path(tempfile.mkdtemp()) / "repo"
        self.repo_dir.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo_dir / "tracked.md").write_text("tracked", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "initial")
        self.base_commit = subprocess.run(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo_dir), *args], check=True, capture_output=True
        )

    def test_no_complete_entry_is_fail_open(self):
        record = {
            "scope_review": [],
            "worktree": str(self.repo_dir),
            "base_commit": self.base_commit,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_missing_worktree_field_is_fail_open(self):
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": None,
            "base_commit": self.base_commit,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_missing_base_commit_is_fail_open(self):
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": str(self.repo_dir),
            "base_commit": None,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_worktree_gone_is_fail_open(self):
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": str(Path(self.tmp) / "gone"),
            "base_commit": self.base_commit,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_real_diff_vs_base_passes(self):
        (self.repo_dir / "tracked.md").write_text("changed", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "real change")
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": str(self.repo_dir),
            "base_commit": self.base_commit,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_untracked_new_file_counts_as_real_diff(self):
        """The gap `#post-delegation-verification` names: `git diff` alone never
        shows a brand-new untracked file, so the check must also honor `git
        status --porcelain`."""
        (self.repo_dir / "new.md").write_text("new", encoding="utf-8")
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": str(self.repo_dir),
            "base_commit": self.base_commit,
        }
        self.assertIsNone(run_record._scope_review_worktree_empty_diff(record))

    def test_empty_diff_and_no_untracked_files_flags_mismatch(self):
        record = {
            "scope_review": ["complete | x | evidence"],
            "worktree": str(self.repo_dir),
            "base_commit": self.base_commit,
        }
        result = run_record._scope_review_worktree_empty_diff(record)
        self.assertIsNotNone(result)
        self.assertIn("empty diff", result)

    def test_finish_blocks_when_worktree_confirms_empty_diff(self):
        res = _start(self.tmp, repo=str(self.repo_dir))
        argv = ["set", res["path"], "worktree", str(self.repo_dir)]
        main(argv)
        main(["set", res["path"], "base_commit", self.base_commit])
        _complete_scope_review(res["path"])
        with self.assertRaises(SystemExit):
            main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_finish_proceeds_when_worktree_confirms_real_diff(self):
        (self.repo_dir / "tracked.md").write_text("changed", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "real change")
        res = _start(self.tmp, repo=str(self.repo_dir))
        main(["set", res["path"], "worktree", str(self.repo_dir)])
        main(["set", res["path"], "base_commit", self.base_commit])
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["finish", res["path"], "--status", "completed_pr_open"])
        self.assertEqual(rc, 0)
        self.assertEqual(_load(Path(res["path"]))["final_status"], "completed_pr_open")


class TestExtractPathCandidate(unittest.TestCase):
    def test_clean_path_returned_unchanged(self):
        self.assertEqual(
            _extract_path_candidate("docs/specs/foo/tasks.md"),
            "docs/specs/foo/tasks.md",
        )

    def test_trailing_descriptive_text_is_stripped(self):
        self.assertEqual(
            _extract_path_candidate(
                "docs/specs/foo/tasks.md (data-model, contracts, KG, 28 tasks)"
            ),
            "docs/specs/foo/tasks.md",
        )

    def test_empty_string_returns_empty_string(self):
        self.assertEqual(_extract_path_candidate(""), "")


class TestIsStale(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo_dir = Path(self.tmp) / "repo"
        self.repo_dir.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo_dir / "tracked.md").write_text("tracked", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "initial")
        self.worktree = Path(self.tmp) / "worktree-does-not-exist"

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo_dir), *args], check=True, capture_output=True
        )

    def test_worktree_exists_is_live(self):
        existing_worktree = Path(self.tmp) / "still-here"
        existing_worktree.mkdir()
        record = {
            "worktree": str(existing_worktree),
            "files_changed": ["tracked.md"],
        }
        self.assertFalse(_is_stale(record, self.repo_dir, "main"))

    def test_no_worktree_field_is_live(self):
        record = {"worktree": None, "files_changed": ["tracked.md"]}
        self.assertFalse(_is_stale(record, self.repo_dir, "main"))

    def test_worktree_gone_and_all_files_resolve_is_stale(self):
        record = {
            "worktree": str(self.worktree),
            "files_changed": ["tracked.md (data-model, contracts)"],
        }
        self.assertTrue(_is_stale(record, self.repo_dir, "main"))

    def test_worktree_gone_and_one_file_does_not_resolve_is_live(self):
        record = {
            "worktree": str(self.worktree),
            "files_changed": ["tracked.md", "never-committed.md"],
        }
        self.assertFalse(_is_stale(record, self.repo_dir, "main"))

    def test_worktree_gone_and_empty_files_changed_is_live(self):
        record = {"worktree": str(self.worktree), "files_changed": []}
        self.assertFalse(_is_stale(record, self.repo_dir, "main"))


def _active_conflicts(tmp, **over):
    argv = [
        "active-conflicts",
        "--dir",
        tmp,
        "--repo",
        over.get("repo", "/tmp/fake-repo"),
    ]
    specification = over.get("specification", "spec-a")
    if specification is not None:
        argv += ["--specification", specification]
    if "exclude" in over:
        argv += ["--exclude", over["exclude"]]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    assert rc == 0
    return json.loads(out.getvalue())


class TestActiveConflicts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_returns_non_terminal_record_and_excludes_finished_one(self):
        active = _start(self.tmp, request="active run")
        main(["set", active["path"], "specification", "spec-a"])
        finished = _start(self.tmp, request="finished run")
        main(["set", finished["path"], "specification", "spec-a"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", finished["path"], "--status", "investigation_complete"])

        results = _active_conflicts(self.tmp, specification="spec-a")

        self.assertEqual(results["stale"], [])
        self.assertEqual(len(results["live"]), 1)
        self.assertEqual(results["live"][0]["run_id"], active["run_id"])
        for field in ("run_id", "path", "started_at", "request_summary", "agent"):
            self.assertIn(field, results["live"][0])

    def test_no_match_for_different_specification(self):
        other = _start(self.tmp, request="unrelated run")
        main(["set", other["path"], "specification", "spec-b"])

        results = _active_conflicts(self.tmp, specification="spec-a")

        self.assertEqual(results, {"live": [], "stale": [], "warnings": []})

    def test_repo_wide_scan_classifies_every_specification_including_untagged(self):
        """`specification=None` drops the specification filter: two runs under
        different specifications plus one that never got one are classified in
        the same `live` partition, and each entry names its own record's
        specification (None for the untagged record) so a caller can tell which
        run belongs to which specification.
        """
        first = _start(self.tmp, request="spec a run")
        main(["set", first["path"], "specification", "spec-a"])
        second = _start(self.tmp, request="spec b run")
        main(["set", second["path"], "specification", "spec-b"])
        untagged = _start(self.tmp, request="never tagged run")
        finished = _start(self.tmp, request="finished spec c run")
        main(["set", finished["path"], "specification", "spec-c"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", finished["path"], "--status", "investigation_complete"])

        results = _active_conflicts(self.tmp, specification=None)

        self.assertEqual(results["stale"], [])
        self.assertEqual(
            {e["run_id"]: e["specification"] for e in results["live"]},
            {
                first["run_id"]: "spec-a",
                second["run_id"]: "spec-b",
                untagged["run_id"]: None,
            },
        )
        self.assertNotIn(finished["run_id"], {e["run_id"] for e in results["live"]})
        for entry in results["live"]:
            for field in (
                "run_id",
                "path",
                "started_at",
                "request_summary",
                "agent",
                "specification",
            ):
                self.assertIn(field, entry)

    def test_specification_filtered_scan_still_omits_other_specifications(self):
        matching = _start(self.tmp, request="matching run")
        main(["set", matching["path"], "specification", "spec-a"])
        other = _start(self.tmp, request="other spec run")
        main(["set", other["path"], "specification", "spec-b"])
        _start(self.tmp, request="untagged run")

        results = _active_conflicts(self.tmp, specification="spec-a")

        self.assertEqual(
            {e["run_id"] for e in results["live"] + results["stale"]},
            {matching["run_id"]},
        )
        self.assertEqual(results["stale"], [])
        self.assertEqual(results["live"][0]["specification"], "spec-a")

    def test_repo_wide_scan_still_skips_malformed_records_into_warnings(self):
        """The malformed-record tolerance is part of the scan, not the
        specification filter: a bad sibling file must be skipped into
        `warnings` without aborting the repo-wide scan.
        """
        active = _start(self.tmp, request="active run")
        main(["set", active["path"], "specification", "spec-a"])
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        results = _active_conflicts(self.tmp, specification=None)

        self.assertEqual({e["run_id"] for e in results["live"]}, {active["run_id"]})
        self.assertEqual(results["stale"], [])
        self.assertEqual(len(results["warnings"]), 1)
        self.assertIn(str(corrupted), results["warnings"][0])

    def test_cli_without_specification_prints_both_partitions(self):
        """`--specification` is optional: the CLI invoked without it exits 0
        and prints the repo-wide scan's live and stale partitions, each entry
        naming its own specification.
        """
        repo_root = Path(self.tmp) / "target-repo"
        repo_root.mkdir()
        for argv in (
            ["init", "-b", "main"],
            ["config", "user.email", "test@example.com"],
            ["config", "user.name", "Test"],
        ):
            subprocess.run(
                ["git", "-C", str(repo_root), *argv], check=True, capture_output=True
            )
        (repo_root / "tracked.md").write_text("tracked", encoding="utf-8")
        for argv in (["add", "tracked.md"], ["commit", "-m", "initial"]):
            subprocess.run(
                ["git", "-C", str(repo_root), *argv], check=True, capture_output=True
            )

        live = _start(self.tmp, repo=str(repo_root), request="live run")
        main(["set", live["path"], "specification", "spec-a"])
        stale = _start(self.tmp, repo=str(repo_root), request="stale run")
        main(["set", stale["path"], "specification", "spec-b"])
        main(["set", stale["path"], "base_branch", "main"])
        main(["set", stale["path"], "worktree", str(Path(self.tmp) / "gone-worktree")])
        main(["append", stale["path"], "files_changed", "tracked.md"])

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["active-conflicts", "--dir", self.tmp, "--repo", str(repo_root)])

        self.assertEqual(rc, 0)
        results = json.loads(out.getvalue())
        self.assertEqual(
            {e["run_id"]: e["specification"] for e in results["live"]},
            {live["run_id"]: "spec-a"},
        )
        self.assertEqual(
            {e["run_id"]: e["specification"] for e in results["stale"]},
            {stale["run_id"]: "spec-b"},
        )

    def test_exclude_omits_callers_own_record(self):
        mine = _start(self.tmp, request="my run")
        main(["set", mine["path"], "specification", "spec-a"])

        results = _active_conflicts(
            self.tmp, specification="spec-a", exclude=mine["path"]
        )

        self.assertEqual(results, {"live": [], "stale": [], "warnings": []})

    def test_missing_run_record_directory_returns_empty_list(self):
        """A records root that does not exist is not silently clean: the scan
        reports the exact `<dir>/<repo.name>` it could not read in `warnings`,
        and the CLI still prints the partitions + warning as JSON while
        exiting 1. Before the fix both partitions were empty with no trace and
        rc 0, so "could not look" was indistinguishable from "no conflicts".
        """
        empty_dir = tempfile.mkdtemp()
        missing_repo_dir = Path(empty_dir) / "never-seen-repo"

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "active-conflicts",
                    "--dir",
                    empty_dir,
                    "--repo",
                    "/tmp/never-seen-repo",
                    "--specification",
                    "spec-a",
                ]
            )

        results = json.loads(out.getvalue())
        self.assertEqual(results["live"], [])
        self.assertEqual(results["stale"], [])
        self.assertEqual(len(results["warnings"]), 1)
        self.assertTrue(results["warnings"][0].startswith(str(missing_repo_dir)))
        self.assertEqual(rc, 1)

    def test_existing_empty_run_record_directory_is_clean_and_exits_zero(self):
        """Unchanged behavior: a records root that exists but holds no records
        is a genuine clean scan -- no warnings, exit 0. The exit-1 path is
        reserved for a root that does not exist, never for an empty one.
        """
        repo_dir = Path(self.tmp) / "fake-repo"
        repo_dir.mkdir()

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "active-conflicts",
                    "--dir",
                    self.tmp,
                    "--repo",
                    "/tmp/fake-repo",
                    "--specification",
                    "spec-a",
                ]
            )

        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            {"live": [], "stale": [], "warnings": []},
        )

    def test_existing_root_with_malformed_sibling_still_exits_zero(self):
        """Unchanged behavior: the missing-root exit 1 is derived from the
        filesystem predicate alone, never from `warnings` being non-empty --
        a malformed record skipped on an existing root keeps exit 0, and the
        only warning is the malformed-record one (no missing-root warning
        leaks in).
        """
        active = _start(self.tmp, request="active run")
        main(["set", active["path"], "specification", "spec-a"])
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "active-conflicts",
                    "--dir",
                    self.tmp,
                    "--repo",
                    "/tmp/fake-repo",
                    "--specification",
                    "spec-a",
                ]
            )

        results = json.loads(out.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual({e["run_id"] for e in results["live"]}, {active["run_id"]})
        self.assertEqual(results["stale"], [])
        self.assertEqual(len(results["warnings"]), 1)
        self.assertIn(str(corrupted), results["warnings"][0])

    def test_malformed_sibling_record_is_skipped_not_fatal(self):
        """Regression for the field incident this fix addresses: a hand-edited
        run record used to make `_load` raise `RunRecordFormatError`, and
        since the CLI called `_load` unconditionally on every `*.yaml` file in
        the directory, the FIRST malformed file aborted the entire
        `active-conflicts` scan -- silently disabling the mandatory
        `#active-conflicts-scan` hard stop for every other run in the repo.
        """
        active = _start(self.tmp, request="active run")
        main(["set", active["path"], "specification", "spec-a"])
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        results = _active_conflicts(self.tmp, specification="spec-a")

        self.assertEqual(len(results["live"]), 1)
        self.assertEqual(results["live"][0]["run_id"], active["run_id"])
        self.assertEqual(len(results["warnings"]), 1)
        self.assertIn(str(corrupted), results["warnings"][0])

    def test_scan_is_read_only(self):
        res = _start(self.tmp, request="untouched run")
        main(["set", res["path"], "specification", "spec-a"])
        before = Path(res["path"]).read_text(encoding="utf-8")

        _active_conflicts(self.tmp, specification="spec-a")

        after = Path(res["path"]).read_text(encoding="utf-8")
        self.assertEqual(before, after)

    def test_toctou_two_sessions_both_pass_scan_before_either_sets_specification(self):
        """Reproduces the race described in the 2026-08-07 duplicate-orchestrator
        incident report: #active-conflicts-scan is read-only and a session's own
        record is only tagged with `specification` *after* the scan comes back
        clean. Two sessions can each start a run record and each pass the scan
        before either has written its own `specification` field, so both end up
        as non-terminal records targeting the same spec -- the scan alone cannot
        prevent this, only detect it once at least one write has landed.
        """
        session_a = _start(self.tmp, request="session A implement")
        session_b = _start(self.tmp, request="session B implement")

        # Both sessions scan before either has tagged its own record with the
        # spec_id it's about to implement -- this is the exact interleaving
        # that makes the read-only scan insufficient.
        scan_a = _active_conflicts(
            self.tmp, specification="spec-race", exclude=session_a["path"]
        )
        scan_b = _active_conflicts(
            self.tmp, specification="spec-race", exclude=session_b["path"]
        )
        empty = {"live": [], "stale": [], "warnings": []}
        self.assertEqual(scan_a, empty, "session A's scan should see no conflict yet")
        self.assertEqual(scan_b, empty, "session B's scan should see no conflict yet")

        # Both proceed to tag their own record with the spec_id, believing
        # they're first -- this is the bug: nothing stopped both from reaching
        # this point.
        main(["set", session_a["path"], "specification", "spec-race"])
        main(["set", session_b["path"], "specification", "spec-race"])

        record_a = _load(Path(session_a["path"]))
        record_b = _load(Path(session_b["path"]))
        self.assertEqual(record_a["specification"], "spec-race")
        self.assertEqual(record_b["specification"], "spec-race")
        self.assertIsNone(record_a["final_status"])
        self.assertIsNone(record_b["final_status"])
        # Two distinct non-terminal runs now target the same spec_id -- the
        # duplicate-orchestrator condition. `claim` (added by this change)
        # closes this gap by making the scan-and-tag one atomic step.


class TestActiveConflictsPartitioning(unittest.TestCase):
    """Exercises `_active_conflicts()` directly (not via the `active-conflicts`
    CLI) so the live/stale partitioning can be checked against a real git repo
    without depending on the CLI's own arg wiring.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo_root = Path(self.tmp) / "target-repo"
        self.repo_root.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo_root / "tracked.md").write_text("tracked", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "initial")
        self.runs_dir = Path(self.tmp) / "runs"
        self.repo_dir = self.runs_dir / "fake-repo"

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo_root), *args], check=True, capture_output=True
        )

    def test_partitions_live_stale_and_excludes_non_matching_and_terminal(self):
        live = _start(str(self.runs_dir), request="live run")
        main(["set", live["path"], "specification", "spec-a"])
        main(["set", live["path"], "base_branch", "main"])
        existing_worktree = Path(self.tmp) / "still-here"
        existing_worktree.mkdir()
        main(["set", live["path"], "worktree", str(existing_worktree)])
        main(["append", live["path"], "files_changed", "tracked.md"])

        stale = _start(str(self.runs_dir), request="stale run")
        main(["set", stale["path"], "specification", "spec-a"])
        main(["set", stale["path"], "base_branch", "main"])
        main(["set", stale["path"], "worktree", str(Path(self.tmp) / "worktree-gone")])
        main(["append", stale["path"], "files_changed", "tracked.md"])

        non_matching = _start(str(self.runs_dir), request="different specification")
        main(["set", non_matching["path"], "specification", "spec-b"])
        main(["set", non_matching["path"], "base_branch", "main"])
        main(
            [
                "set",
                non_matching["path"],
                "worktree",
                str(Path(self.tmp) / "worktree-gone-b"),
            ]
        )
        main(["append", non_matching["path"], "files_changed", "tracked.md"])

        terminal = _start(str(self.runs_dir), request="terminal run")
        main(["set", terminal["path"], "specification", "spec-a"])
        main(["set", terminal["path"], "base_branch", "main"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", terminal["path"], "--status", "investigation_complete"])

        result = _active_conflicts_impl(self.repo_dir, self.repo_root, "spec-a", None)

        self.assertEqual({e["run_id"] for e in result["live"]}, {live["run_id"]})
        self.assertEqual({e["run_id"] for e in result["stale"]}, {stale["run_id"]})
        seen_ids = {e["run_id"] for e in result["live"] + result["stale"]}
        self.assertNotIn(non_matching["run_id"], seen_ids)
        self.assertNotIn(terminal["run_id"], seen_ids)
        for field in ("run_id", "path", "started_at", "request_summary", "agent"):
            self.assertIn(field, result["live"][0])
            self.assertIn(field, result["stale"][0])

    def test_exclude_omits_the_matching_path_from_either_partition(self):
        mine = _start(str(self.runs_dir), request="my own run")
        main(["set", mine["path"], "specification", "spec-a"])

        result = _active_conflicts_impl(
            self.repo_dir, self.repo_root, "spec-a", Path(mine["path"]).resolve()
        )

        self.assertEqual(result, {"live": [], "stale": [], "warnings": []})

    def test_missing_run_record_directory_returns_empty_partitions(self):
        """Direct impl counterpart of the CLI regression: a missing records
        root yields empty partitions plus a warning naming that exact path
        (never a silent clean scan)."""
        missing = Path(self.tmp) / "never-created"

        result = _active_conflicts_impl(missing, self.repo_root, "spec-a", None)

        self.assertEqual(result["live"], [])
        self.assertEqual(result["stale"], [])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertTrue(result["warnings"][0].startswith(str(missing)))

    def test_malformed_record_is_skipped_not_fatal(self):
        """A hand-edited/generic-YAML record must never abort the scan for
        every other run in the directory (the #active-conflicts-scan hard
        stop this backs). It is skipped and reported in `warnings`, and a
        live conflict on a DIFFERENT valid record is still detected.
        """
        live = _start(str(self.runs_dir), request="live run")
        main(["set", live["path"], "specification", "spec-a"])
        main(["set", live["path"], "base_branch", "main"])
        main(["set", live["path"], "worktree", str(Path(self.tmp) / "still-here")])
        (Path(self.tmp) / "still-here").mkdir()
        main(["append", live["path"], "files_changed", "tracked.md"])

        corrupted = self.repo_dir / "go-corrupted.yaml"
        # Mirrors the field incident: an unquoted multi-line value wrapped
        # across lines. The wrapped continuation has no top-level `key:`
        # shape, so `_load` treats it as a new field whose name contains
        # spaces -- rejected by `_FIELD_KEY_RE`, raising RunRecordFormatError.
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        result = _active_conflicts_impl(self.repo_dir, self.repo_root, "spec-a", None)

        self.assertEqual({e["run_id"] for e in result["live"]}, {live["run_id"]})
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn(str(corrupted), result["warnings"][0])

    def test_repo_wide_scan_partitions_records_from_every_specification(self):
        """`specification=None` classifies every non-terminal record whatever
        its own specification, through the same `_is_stale()` rule: a record
        whose worktree is gone and whose `files_changed` resolve on its
        `base_branch` lands in `stale` even under a different specification
        than the live one.
        """
        live = _start(str(self.runs_dir), request="live run")
        main(["set", live["path"], "specification", "spec-a"])
        main(["set", live["path"], "base_branch", "main"])
        existing_worktree = Path(self.tmp) / "still-here"
        existing_worktree.mkdir()
        main(["set", live["path"], "worktree", str(existing_worktree)])
        main(["append", live["path"], "files_changed", "tracked.md"])

        stale = _start(str(self.runs_dir), request="stale run")
        main(["set", stale["path"], "specification", "spec-b"])
        main(["set", stale["path"], "base_branch", "main"])
        main(["set", stale["path"], "worktree", str(Path(self.tmp) / "worktree-gone")])
        main(["append", stale["path"], "files_changed", "tracked.md"])

        result = _active_conflicts_impl(self.repo_dir, self.repo_root, None, None)

        self.assertEqual(
            {e["run_id"]: e["specification"] for e in result["live"]},
            {live["run_id"]: "spec-a"},
        )
        self.assertEqual(result["warnings"], [])
        self.assertEqual(
            {e["run_id"]: e["specification"] for e in result["stale"]},
            {stale["run_id"]: "spec-b"},
        )


def _docstring_subcommand_entry(name):
    """Return the module docstring's block for one subcommand.

    The docstring is `argparse.ArgumentParser(description=__doc__)` for
    `worktrail-run-record`, so these blocks ARE the command's `--help` text --
    user-facing surface, not internal prose. An entry starts at exactly two
    spaces of indent; its continuation lines are indented further.
    """
    entry = []
    for line in run_record.__doc__.splitlines():
        if line.startswith(f"  {name} "):
            entry = [line]
            continue
        if not entry:
            continue
        if line.startswith("   "):
            entry.append(line)
        elif line.strip():
            break
    return "\n".join(entry)


class TestModuleDocstringAccuracy(unittest.TestCase):
    """The module docstring is the `--help` text (`description=__doc__`), so a
    stale entry misdocuments the command to every operator who runs
    `worktrail-run-record --help`. Regression for the archived
    `active-conflicts-staleness-reconciliation` change: its task 1.4 was
    ticked without applying the docstring edit it named.
    """

    def test_active_conflicts_entry_documents_the_partitioned_object(self):
        entry = _docstring_subcommand_entry("active-conflicts")

        self.assertTrue(entry, "no active-conflicts entry in the module docstring")
        self.assertIn("live", entry)
        self.assertIn("stale", entry)
        self.assertNotIn("JSON array", entry)

    def test_active_conflicts_entry_cites_no_missing_contract_file(self):
        entry = _docstring_subcommand_entry("active-conflicts")

        self.assertNotIn("contracts/", entry)

    def test_active_conflicts_entry_documents_the_missing_root_exit_status(self):
        entry = _docstring_subcommand_entry("active-conflicts")

        self.assertIn("exits 1", entry.lower())


def _reconcile(run_path, **over):
    argv = ["reconcile", run_path]
    if "note" in over and over["note"] is not None:
        argv += ["--note", over["note"]]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    return rc, json.loads(out.getvalue())


class TestReconcile(unittest.TestCase):
    """Exercises `cmd_reconcile` directly against a real git repo, mirroring
    `TestActiveConflictsPartitioning`'s fixture so `_is_stale()` sees a real
    tracked file resolving on `base_branch`.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo_root = Path(self.tmp) / "target-repo"
        self.repo_root.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo_root / "tracked.md").write_text("tracked", encoding="utf-8")
        self._git("add", "tracked.md")
        self._git("commit", "-m", "initial")
        self.runs_dir = Path(self.tmp) / "runs"

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo_root), *args], check=True, capture_output=True
        )

    def _stale_run(self, request):
        res = _start(str(self.runs_dir), request=request, repo=str(self.repo_root))
        main(["set", res["path"], "base_branch", "main"])
        main(["set", res["path"], "worktree", str(Path(self.tmp) / "worktree-gone")])
        main(["append", res["path"], "files_changed", "tracked.md"])
        _complete_scope_review(res["path"])
        return res

    def test_stale_at_call_time_closes_record_with_default_merge_result(self):
        run = self._stale_run("stale run, no note")

        rc, out = _reconcile(run["path"])

        self.assertEqual(rc, 0)
        self.assertEqual(out["final_status"], "completed_and_merged")
        rec = _load(Path(run["path"]))
        self.assertEqual(rec["final_status"], "completed_and_merged")
        self.assertEqual(rec["status"], "done")
        self.assertIsNotNone(rec["completed_at"])
        self.assertIn(run["run_id"], rec["merge_result"])
        self.assertIn("auto-reconciled", rec["merge_result"])

    def test_stale_at_call_time_closes_record_with_explicit_note(self):
        run = self._stale_run("stale run, with note")

        rc, _out = _reconcile(
            run["path"], note="auto-reconciled: custom staleness note"
        )

        self.assertEqual(rc, 0)
        rec = _load(Path(run["path"]))
        self.assertEqual(rec["final_status"], "completed_and_merged")
        self.assertEqual(rec["merge_result"], "auto-reconciled: custom staleness note")

    def test_no_longer_stale_leaves_record_unmodified(self):
        run = _start(str(self.runs_dir), request="live run", repo=str(self.repo_root))
        main(["set", run["path"], "base_branch", "main"])
        existing_worktree = Path(self.tmp) / "still-here"
        existing_worktree.mkdir()
        main(["set", run["path"], "worktree", str(existing_worktree)])
        main(["append", run["path"], "files_changed", "tracked.md"])
        before = Path(run["path"]).read_text(encoding="utf-8")

        rc, out = _reconcile(run["path"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            out,
            {
                "status": "not_stale",
                "run_id": run["run_id"],
                "path": run["path"],
            },
        )
        after = Path(run["path"]).read_text(encoding="utf-8")
        self.assertEqual(before, after)
        rec = _load(Path(run["path"]))
        self.assertIsNone(rec["final_status"])
        self.assertIsNone(rec["completed_at"])


def _claim(run, **over):
    argv = ["claim", run, "--specification", over.get("specification", "spec-a")]
    if over.get("expected_files") is not None:
        argv += ["--expected-files", "\n".join(over["expected_files"])]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    return rc, json.loads(out.getvalue())


class TestClaim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_second_claim_on_same_specification_fails_fast(self):
        session_a = _start(self.tmp, request="session A implement")
        session_b = _start(self.tmp, request="session B implement")

        rc_a, out_a = _claim(session_a["path"], specification="spec-race")
        rc_b, out_b = _claim(session_b["path"], specification="spec-race")

        self.assertEqual(rc_a, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertEqual(rc_b, 1)
        self.assertEqual(out_b["status"], "already-claimed")
        self.assertEqual(out_b["run_id"], session_a["run_id"])

        record_a = _load(Path(session_a["path"]))
        record_b = _load(Path(session_b["path"]))
        self.assertEqual(record_a["specification"], "spec-race")
        self.assertIsNone(record_b["specification"])

    def test_claim_on_different_specification_does_not_conflict(self):
        session_a = _start(self.tmp, request="session A implement")
        session_b = _start(self.tmp, request="session B implement")

        rc_a, out_a = _claim(session_a["path"], specification="spec-a")
        rc_b, out_b = _claim(session_b["path"], specification="spec-b")

        self.assertEqual(rc_a, 0)
        self.assertEqual(rc_b, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertEqual(out_b["status"], "claimed")

    def test_finish_releases_the_claim_so_a_later_session_can_claim(self):
        session_a = _start(self.tmp, request="session A implement")
        _claim(session_a["path"], specification="spec-race")

        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", session_a["path"], "--status", "investigation_complete"])

        session_b = _start(self.tmp, request="session B implement")
        rc_b, out_b = _claim(session_b["path"], specification="spec-race")

        self.assertEqual(rc_b, 0)
        self.assertEqual(out_b["status"], "claimed")

    def test_stale_claim_from_a_deleted_run_record_is_reclaimable(self):
        session_a = _start(self.tmp, request="session A implement, then crashes")
        _claim(session_a["path"], specification="spec-race")
        # Start session B's record before deleting A's, so `start`'s
        # same-second collision guard can't hand B the exact freed path A is
        # about to vacate (which would make this an accidental same-run-id
        # coincidence rather than a genuine second session).
        session_b = _start(self.tmp, request="session B implement")
        # Simulate a crashed session: its run record is gone but the lock
        # file it wrote survives on disk.
        Path(session_a["path"]).unlink()

        rc_b, out_b = _claim(session_b["path"], specification="spec-race")

        self.assertEqual(rc_b, 0)
        self.assertEqual(out_b["status"], "claimed")
        self.assertNotEqual(session_a["run_id"], session_b["run_id"])

    def test_claim_without_remote_makes_no_git_network_calls_and_behaves_as_before(
        self,
    ):
        """Regression guard: adding `--remote` must not change default `claim`
        behavior or introduce any git subprocess call on the plain path --
        `_run_remote_git` is the sole `subprocess.run` call site for the
        remote layer, so patching it and asserting zero calls proves the
        default path never touches git at all, while the claimed/
        already-claimed outcomes below match the pre-`--remote` behavior
        already covered by `test_second_claim_on_same_specification_fails_fast`.
        """
        session_a = _start(self.tmp, request="session A implement")
        session_b = _start(self.tmp, request="session B implement")

        with patch("worktrail.router.run_record.subprocess.run") as mock_run:
            rc_a, out_a = _claim(session_a["path"], specification="spec-no-remote")
            rc_b, out_b = _claim(session_b["path"], specification="spec-no-remote")

        mock_run.assert_not_called()

        self.assertEqual(rc_a, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertNotIn("scope", out_a)
        self.assertEqual(rc_b, 1)
        self.assertEqual(out_b["status"], "already-claimed")
        self.assertNotIn("scope", out_b)
        self.assertEqual(out_b["run_id"], session_a["run_id"])

        record_a = _load(Path(session_a["path"]))
        record_b = _load(Path(session_b["path"]))
        self.assertEqual(record_a["specification"], "spec-no-remote")
        self.assertIsNone(record_b["specification"])

    def test_claim_still_honors_pre_existing_non_terminal_conflicts(self):
        """A record tagged via plain `set` (not `claim`, e.g. from before this
        primitive existed) has no lock file, but is still a real conflict --
        `claim` must not blindly trust the absence of a lock file.
        """
        legacy = _start(self.tmp, request="legacy set-based session")
        main(["set", legacy["path"], "specification", "spec-race"])

        newcomer = _start(self.tmp, request="new claim-based session")
        rc, out = _claim(newcomer["path"], specification="spec-race")

        self.assertEqual(rc, 1)
        self.assertEqual(out["status"], "conflict")
        record_newcomer = _load(Path(newcomer["path"]))
        self.assertIsNone(record_newcomer["specification"])

    def test_claim_succeeds_despite_a_malformed_sibling_record(self):
        """Regression: a hand-edited/generic-YAML sibling record used to make
        `claim`'s `_active_conflicts` scan raise and abort the whole call,
        disabling the mandatory #active-conflicts-scan hard stop for the
        entire repo until a human found and renamed the offending file.
        """
        session_a = _start(self.tmp, request="session A implement")
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        rc, out = _claim(session_a["path"], specification="spec-a")

        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "claimed")
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn(str(corrupted), out["warnings"][0])

    def test_claim_with_overlapping_expected_files_under_different_specifications_is_a_conflict(
        self,
    ):
        """The gap `#fix-branch-worktree-setup`'s advisory sibling-diff scan
        only warned about: two `fix:$SLUG` claims under DIFFERENT slugs (so
        the specification-keyed lock/scan above never sees them) converging
        on the same file must hard stop, not just print a warning.
        """
        session_a = _start(self.tmp, request="session A fixes the null check")
        session_b = _start(self.tmp, request="session B fixes the same bug")

        rc_a, out_a = _claim(
            session_a["path"],
            specification="fix:slug-a",
            expected_files=["src/pkg/handler.py", "tests/test_handler.py"],
        )
        rc_b, out_b = _claim(
            session_b["path"],
            specification="fix:slug-b",
            expected_files=["src/pkg/handler.py"],
        )

        self.assertEqual(rc_a, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertEqual(rc_b, 1)
        self.assertEqual(out_b["status"], "conflict")
        self.assertEqual(out_b["reason"], "file-overlap")
        self.assertEqual(len(out_b["conflicts"]), 1)
        self.assertEqual(out_b["conflicts"][0]["run_id"], session_a["run_id"])
        self.assertEqual(out_b["conflicts"][0]["overlap"], ["src/pkg/handler.py"])

        # A rejected claim must not leave a partial specification write behind.
        record_b = _load(Path(session_b["path"]))
        self.assertIsNone(record_b["specification"])

    def test_claim_with_disjoint_expected_files_under_different_specifications_succeeds(
        self,
    ):
        session_a = _start(self.tmp, request="session A fixes bug one")
        session_b = _start(self.tmp, request="session B fixes bug two")

        rc_a, out_a = _claim(
            session_a["path"],
            specification="fix:slug-a",
            expected_files=["src/pkg/a.py"],
        )
        rc_b, out_b = _claim(
            session_b["path"],
            specification="fix:slug-b",
            expected_files=["src/pkg/b.py"],
        )

        self.assertEqual(rc_a, 0)
        self.assertEqual(rc_b, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertEqual(out_b["status"], "claimed")

    def test_claim_registers_expected_files_on_the_run_record(self):
        session = _start(self.tmp, request="session registers its file set")

        rc, out = _claim(
            session["path"],
            specification="fix:slug-a",
            expected_files=["src/pkg/a.py", "src/pkg/b.py"],
        )

        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "claimed")
        record = _load(Path(session["path"]))
        self.assertEqual(record["expected_files"], ["src/pkg/a.py", "src/pkg/b.py"])

    def test_claim_without_expected_files_never_engages_the_overlap_check(self):
        """Omitting `--expected-files` (the pre-existing call shape) must
        behave exactly as before this change, even against a sibling claim
        that registered an otherwise-overlapping file set.
        """
        session_a = _start(self.tmp, request="session A registers files")
        session_b = _start(self.tmp, request="session B registers none")

        rc_a, out_a = _claim(
            session_a["path"],
            specification="fix:slug-a",
            expected_files=["src/pkg/shared.py"],
        )
        rc_b, out_b = _claim(session_b["path"], specification="fix:slug-b")

        self.assertEqual(rc_a, 0)
        self.assertEqual(out_a["status"], "claimed")
        self.assertEqual(rc_b, 0)
        self.assertEqual(out_b["status"], "claimed")
        self.assertNotIn("reason", out_b)
        record_b = _load(Path(session_b["path"]))
        self.assertEqual(record_b.get("expected_files"), [])


class TestClaimFileOverlapStaleness(unittest.TestCase):
    """Mirrors `TestReconcile`'s real-git fixture: a sibling claim whose
    worktree is gone and whose registered files already landed on the base
    branch is stale, not a live contender, and must not block a new claim
    that overlaps its file set.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo_root = Path(self.tmp) / "target-repo"
        self.repo_root.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo_root / "shared.py").write_text("shared", encoding="utf-8")
        self._git("add", "shared.py")
        self._git("commit", "-m", "initial")
        self.runs_dir = Path(self.tmp) / "runs"

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo_root), *args], check=True, capture_output=True
        )

    def test_stale_sibling_file_overlap_does_not_block(self):
        session_a = _start(
            str(self.runs_dir), request="session A, now stale", repo=str(self.repo_root)
        )
        rc_a, _out_a = _claim(
            session_a["path"],
            specification="fix:slug-a",
            expected_files=["shared.py"],
        )
        self.assertEqual(rc_a, 0)
        main(["set", session_a["path"], "base_branch", "main"])
        main(
            [
                "set",
                session_a["path"],
                "worktree",
                str(Path(self.tmp) / "worktree-gone"),
            ]
        )
        main(["append", session_a["path"], "files_changed", "shared.py"])

        session_b = _start(
            str(self.runs_dir), request="session B, same file", repo=str(self.repo_root)
        )
        rc_b, out_b = _claim(
            session_b["path"],
            specification="fix:slug-b",
            expected_files=["shared.py"],
        )

        self.assertEqual(rc_b, 0)
        self.assertEqual(out_b["status"], "claimed")


@pytest.fixture()
def remote_origin(tmp_path: Path):
    """A local bare git repo standing in for `origin`, plus a working clone.

    Lets `--remote` claim tests exercise real `git push`/`fetch`/`ls-remote`
    against `_push_remote_claim`/`_read_remote_claim`/`_delete_remote_claim`
    with no network dependency and no reliance on a hosted remote's specific
    behavior. Returns `(bare_dir, clone_dir)`; pass `clone_dir` as the
    project repo (`record["repository"]`) the claim functions operate on.
    """
    bare_dir = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(bare_dir)], check=True)

    clone_dir = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "--quiet", str(bare_dir), str(clone_dir)], check=True
    )
    subprocess.run(
        ["git", "-C", str(clone_dir), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(clone_dir), "config", "user.name", "Test"], check=True
    )

    return bare_dir, clone_dir


class TestRemoteClaim:
    def test_first_claim_pushes_ref_and_records_remote_true(
        self, remote_origin, tmp_path
    ):
        bare_dir, clone_dir = remote_origin
        run_dir = tmp_path / "runs"
        run_dir.mkdir()
        res = _start(str(run_dir), repo=str(clone_dir), request="remote claim session")

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                ["claim", res["path"], "--specification", "spec-remote", "--remote"]
            )
        result = json.loads(out.getvalue())

        assert rc == 0
        assert result["status"] == "claimed"

        ref = _claim_ref("spec-remote")
        pushed = subprocess.run(
            ["git", "-C", str(bare_dir), "rev-parse", "--verify", ref],
            check=False,
            capture_output=True,
            text=True,
        )
        assert pushed.returncode == 0
        assert pushed.stdout.strip() != ""

        lock = _load_lock(_lock_path(Path(res["path"]), "spec-remote"))
        assert lock["remote"] is True
        assert lock["run_id"] == res["run_id"]

    def test_second_claim_while_first_is_fresh_fails_with_remote_scope_and_no_local_lock(
        self, remote_origin, tmp_path
    ):
        """Two machines never share a local run-record dir, so this uses two
        separate `--dir` roots (session A's, session B's) both pointing their
        `repository` field at the same clone -- session B's local lock
        acquisition succeeds (no visibility into session A's local lock),
        so it's the remote push conflict alone that must reject it.
        """
        _bare_dir, clone_dir = remote_origin
        run_dir_a = tmp_path / "runs-a"
        run_dir_a.mkdir()
        run_dir_b = tmp_path / "runs-b"
        run_dir_b.mkdir()
        res_a = _start(
            str(run_dir_a), repo=str(clone_dir), request="session A remote claim"
        )
        res_b = _start(
            str(run_dir_b), repo=str(clone_dir), request="session B remote claim"
        )

        out_a = StringIO()
        with patch("sys.stdout", out_a):
            rc_a = main(
                [
                    "claim",
                    res_a["path"],
                    "--specification",
                    "spec-remote-second",
                    "--remote",
                ]
            )
        result_a = json.loads(out_a.getvalue())
        assert rc_a == 0
        assert result_a["status"] == "claimed"

        out_b = StringIO()
        with patch("sys.stdout", out_b):
            rc_b = main(
                [
                    "claim",
                    res_b["path"],
                    "--specification",
                    "spec-remote-second",
                    "--remote",
                ]
            )
        result_b = json.loads(out_b.getvalue())

        assert rc_b == 1
        assert result_b["status"] == "already-claimed"
        assert result_b["scope"] == "remote"

        lock_path_b = _lock_path(Path(res_b["path"]), "spec-remote-second")
        assert not lock_path_b.exists()
        assert _load(Path(res_b["path"]))["specification"] is None

    def test_second_claim_after_ttl_expiry_succeeds_via_stale_reclaim(
        self, remote_origin, tmp_path
    ):
        """First claim publishes with `--remote-ttl-seconds 0`, so it's stale
        the instant a second reader checks it. A short sleep crosses the
        claim payload's second-precision `claimed_at` boundary, guaranteeing
        the freshness check (`age <= ttl_seconds`) sees `age > 0` rather than
        racing an exact-same-second read that would still count as fresh.
        """
        bare_dir, clone_dir = remote_origin
        run_dir_a = tmp_path / "runs-a"
        run_dir_a.mkdir()
        run_dir_b = tmp_path / "runs-b"
        run_dir_b.mkdir()
        res_a = _start(
            str(run_dir_a), repo=str(clone_dir), request="session A remote claim"
        )
        res_b = _start(
            str(run_dir_b), repo=str(clone_dir), request="session B remote claim"
        )

        out_a = StringIO()
        with patch("sys.stdout", out_a):
            rc_a = main(
                [
                    "claim",
                    res_a["path"],
                    "--specification",
                    "spec-remote-stale",
                    "--remote",
                    "--remote-ttl-seconds",
                    "0",
                ]
            )
        result_a = json.loads(out_a.getvalue())
        assert rc_a == 0
        assert result_a["status"] == "claimed"

        time.sleep(1.1)

        out_b = StringIO()
        with patch("sys.stdout", out_b):
            rc_b = main(
                [
                    "claim",
                    res_b["path"],
                    "--specification",
                    "spec-remote-stale",
                    "--remote",
                ]
            )
        result_b = json.loads(out_b.getvalue())

        assert rc_b == 0
        assert result_b["status"] == "claimed"

        ref = _claim_ref("spec-remote-stale")
        pushed = subprocess.run(
            ["git", "-C", str(bare_dir), "rev-parse", "--verify", ref],
            check=False,
            capture_output=True,
            text=True,
        )
        assert pushed.returncode == 0

        lock_b = _load_lock(_lock_path(Path(res_b["path"]), "spec-remote-stale"))
        assert lock_b["remote"] is True
        assert lock_b["run_id"] == res_b["run_id"]
        assert _load(Path(res_b["path"]))["specification"] == "spec-remote-stale"

    def test_concurrent_reclaim_of_same_stale_sha_exactly_one_succeeds(
        self, remote_origin, tmp_path
    ):
        """Two machines racing a reclaim both read the same stale claim SHA
        before either pushes, so both compute their `--force-with-lease`
        check against that identical pre-read SHA. Git's compare-and-swap on
        the ref means only whichever push lands first can still see that
        expected SHA remotely; the second's lease check is rejected -- this
        is what makes `--force-with-lease` sufficient without any additional
        locking, even for a true concurrent race.
        """
        bare_dir, clone_dir = remote_origin
        ref = _claim_ref("spec-remote-race")
        stale_sha = _push_remote_claim(clone_dir, ref, "run-stale", ttl_seconds=0)

        winner_sha = _push_remote_claim(
            clone_dir, ref, "run-winner", ttl_seconds=86400, expect_sha=stale_sha
        )

        with pytest.raises(RemoteClaimError) as exc_info:
            _push_remote_claim(
                clone_dir, ref, "run-loser", ttl_seconds=86400, expect_sha=stale_sha
            )
        assert exc_info.value.reason == "push_rejected"

        pushed = subprocess.run(
            ["git", "-C", str(bare_dir), "rev-parse", "--verify", ref],
            check=False,
            capture_output=True,
            text=True,
        )
        assert pushed.returncode == 0
        assert pushed.stdout.strip() == winner_sha

    def test_finish_on_remote_claim_deletes_the_remote_ref(
        self, remote_origin, tmp_path
    ):
        bare_dir, clone_dir = remote_origin
        run_dir = tmp_path / "runs"
        run_dir.mkdir()
        res = _start(str(run_dir), repo=str(clone_dir), request="remote claim session")

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "claim",
                    res["path"],
                    "--specification",
                    "spec-remote-finish",
                    "--remote",
                ]
            )
        result = json.loads(out.getvalue())
        assert rc == 0
        assert result["status"] == "claimed"

        ref = _claim_ref("spec-remote-finish")
        pushed = subprocess.run(
            ["git", "-C", str(bare_dir), "ls-remote", str(bare_dir), ref],
            check=False,
            capture_output=True,
            text=True,
        )
        assert pushed.stdout.strip() != ""

        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", res["path"], "--status", "completed_pr_open"])

        deleted = subprocess.run(
            ["git", "-C", str(bare_dir), "ls-remote", str(bare_dir), ref],
            check=False,
            capture_output=True,
            text=True,
        )
        assert deleted.returncode == 0
        assert deleted.stdout.strip() == ""

    def test_finish_still_completes_normally_when_remote_delete_fails(
        self, remote_origin, tmp_path
    ):
        """The bare repo backing `origin` is removed after the claim succeeds,
        so `_delete_remote_claim`'s `git push --delete` has nowhere to reach --
        this must stay confined to a logged warning and never surface in
        `finish`'s exit code or JSON output.
        """
        bare_dir, clone_dir = remote_origin
        run_dir = tmp_path / "runs"
        run_dir.mkdir()
        res = _start(str(run_dir), repo=str(clone_dir), request="remote claim session")

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "claim",
                    res["path"],
                    "--specification",
                    "spec-remote-delete-fails",
                    "--remote",
                ]
            )
        result = json.loads(out.getvalue())
        assert rc == 0
        assert result["status"] == "claimed"

        shutil.rmtree(bare_dir)

        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["finish", res["path"], "--status", "completed_pr_open"])
        result = json.loads(out.getvalue())

        assert rc == 0
        assert result == {"final_status": "completed_pr_open", "path": res["path"]}
        rec = _load(Path(res["path"]))
        assert rec["final_status"] == "completed_pr_open"
        assert rec["status"] == "done"
        assert rec["completed_at"] is not None


def _prune(tmp, **over):
    argv = ["prune", "--dir", tmp]
    if "repo" in over:
        argv += ["--repo", over["repo"]]
    argv += ["--keep-count", str(over.get("keep_count", 50))]
    argv += ["--keep-days", str(over.get("keep_days", 30))]
    if over.get("dry_run"):
        argv.append("--dry-run")
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    assert rc == 0
    return json.loads(out.getvalue())


class TestPrune(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _age(self, path, days_ago):
        ts = (
            f"2020-01-{max(1, 28 - days_ago):02d}T00:00:00+0000"
            if days_ago < 27
            else "2020-01-01T00:00:00+0000"
        )
        main(["set", path, "started_at", ts])
        main(["finish", path, "--status", "investigation_complete"])

    def test_keeps_only_keep_count_most_recent_by_default(self):
        paths = [_start(self.tmp, request=f"run {i}")["path"] for i in range(5)]
        for i, p in enumerate(paths):
            self._age(p, days_ago=i)  # run 0 newest, run 4 oldest

        result = _prune(self.tmp, keep_count=2, keep_days=0)

        repo = result["repos"][0]
        self.assertEqual(repo["kept"], 2)
        self.assertEqual(len(repo["pruned"]), 3)
        for p in paths[:2]:
            self.assertTrue(Path(p).exists())
        for p in paths[2:]:
            self.assertFalse(Path(p).exists())

    def test_keep_days_overrides_keep_count_for_recent_records(self):
        paths = [_start(self.tmp, request=f"run {i}")["path"] for i in range(3)]
        for p in paths:
            main(
                ["finish", p, "--status", "investigation_complete"]
            )  # started_at stays "now"

        result = _prune(self.tmp, keep_count=0, keep_days=30)

        repo = result["repos"][0]
        self.assertEqual(repo["kept"], 3)
        self.assertEqual(repo["pruned"], [])
        for p in paths:
            self.assertTrue(Path(p).exists())

    def test_never_prunes_a_non_terminal_run(self):
        active = _start(self.tmp, request="still running")["path"]
        main(["set", active, "started_at", "2020-01-01T00:00:00+0000"])

        result = _prune(self.tmp, keep_count=0, keep_days=0)

        self.assertEqual(result["repos"][0]["pruned"], [])
        self.assertTrue(Path(active).exists())

    def test_dry_run_reports_without_deleting(self):
        paths = [_start(self.tmp, request=f"run {i}")["path"] for i in range(3)]
        for i, p in enumerate(paths):
            self._age(p, days_ago=i)

        result = _prune(self.tmp, keep_count=1, keep_days=0, dry_run=True)

        self.assertEqual(len(result["repos"][0]["pruned"]), 2)
        for p in paths:
            self.assertTrue(Path(p).exists())

    def test_repo_filter_only_prunes_matching_repo_dir(self):
        mine = _start(self.tmp, repo="/tmp/repo-a", request="mine")["path"]
        other = _start(self.tmp, repo="/tmp/repo-b", request="other")["path"]
        for p in (mine, other):
            self._age(p, days_ago=90)

        result = _prune(self.tmp, repo="/tmp/repo-a", keep_count=0, keep_days=0)

        self.assertEqual(len(result["repos"]), 1)
        self.assertEqual(result["repos"][0]["repo"], "repo-a")
        self.assertFalse(Path(mine).exists())
        self.assertTrue(Path(other).exists())

    def test_missing_dir_returns_empty_repos_list(self):
        empty = tempfile.mkdtemp()
        result = _prune(Path(empty, "does-not-exist").as_posix())
        self.assertEqual(result, {"repos": []})

    def test_rejects_negative_keep_values(self):
        with self.assertRaises(SystemExit):
            main(["prune", "--dir", self.tmp, "--keep-count", "-1"])

    def test_malformed_record_is_skipped_and_never_pruned(self):
        """A malformed record must not abort the scan (previously: the whole
        `_load` call raised) and must not be silently deleted either -- it is
        left in place as an audit artifact, per `_HAND_EDIT_HINT`, and
        reported in `warnings` so an operator can find and recover it.
        """
        paths = [_start(self.tmp, request=f"run {i}")["path"] for i in range(2)]
        for p in paths:
            self._age(p, days_ago=90)
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        result = _prune(self.tmp, keep_count=0, keep_days=0)

        repo = result["repos"][0]
        self.assertEqual(len(repo["pruned"]), 2)
        self.assertNotIn(str(corrupted), repo["pruned"])
        self.assertTrue(corrupted.exists())
        self.assertEqual(len(repo["warnings"]), 1)
        self.assertIn(str(corrupted), repo["warnings"][0])


def _sweep_orphans(tmp, **over):
    argv = [
        "sweep-orphans",
        "--dir",
        tmp,
        "--status",
        over.get("status", "failed_terminal"),
    ]
    if "repo" in over:
        argv += ["--repo", over["repo"]]
    if "ttl_seconds" in over:
        argv += ["--ttl-seconds", str(over["ttl_seconds"])]
    if over.get("unknown_owner_ttl_seconds") is not None:
        argv += ["--unknown-owner-ttl-seconds", str(over["unknown_owner_ttl_seconds"])]
    if "note" in over and over["note"] is not None:
        argv += ["--note", over["note"]]
    if over.get("dry_run"):
        argv.append("--dry-run")
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    return rc, json.loads(out.getvalue())


@contextlib.contextmanager
def _stub_detach_status(state, pid=4242, exit_code=None, calls=None):
    """Hermetically replace the detach-status seam: no pid/exit files are read.
    `calls` (a list, if given) collects (name, state_dir) per probe."""

    def fake(name, sd, tail_lines=5):
        if calls is not None:
            calls.append((name, str(sd)))
        return {
            "name": name,
            "state": state,
            "pid": pid,
            "exit_code": exit_code,
            "log": str(sd / f"{name}.log"),
            "log_tail": [],
        }

    with patch.object(run_record, "_detach_status", fake):
        yield


class TestSweepOrphans(unittest.TestCase):
    """Bulk-close non-terminal run records -- the gap named in
    docs/specs/research/dead-dispatch-backlog-investigation.md: no existing
    tool bulk-closes a generic abandoned run record, since `reconcile`'s
    `_is_stale()` treats a record with no `base_branch` as live. Closure now
    requires a stale heartbeat AND a bound detached owner reporting exited/
    gone (design D3); the rest of the decision table lives in
    TestDetachedOwnerReconciliation."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._exit_stack = contextlib.ExitStack()
        self.addCleanup(self._exit_stack.close)

    def _backdate_updated_at(self, path, seconds_ago):
        record = _load(Path(path))
        then = datetime.now(UTC) - timedelta(seconds=seconds_ago)
        record["updated_at"] = then.strftime("%Y-%m-%dT%H:%M:%S%z")
        Path(path).write_text(run_record._render(record), encoding="utf-8")

    def test_closes_stale_non_terminal_record_with_default_note(self):
        res = _start(self.tmp, request="orphaned dispatch")
        main(["bind-detached-owner", res["path"], "--name", "go-orphan"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)

        with _stub_detach_status("exited", exit_code=1):
            rc, out = _sweep_orphans(self.tmp)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [res["path"]])
        self.assertEqual(repo["skipped_live"], [])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "failed_terminal")
        self.assertEqual(rec["status"], "done")
        self.assertIn(res["run_id"], rec["merge_result"])
        self.assertIn("auto-reconciled", rec["merge_result"])

    def test_leaves_fresh_record_untouched(self):
        res = _start(self.tmp, request="still actively worked")
        self._backdate_updated_at(res["path"], seconds_ago=60)

        rc, out = _sweep_orphans(self.tmp, ttl_seconds=1200)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_live"], [res["path"]])
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])

    def test_no_heartbeat_ever_recorded_is_unknown_owner_not_closed(self):
        # A record predating `updated_at` has no bound owner either: stale,
        # but with no affirmative dead-owner evidence -- retained (design D3).
        legacy_path = Path(self.tmp) / "legacy-repo" / "go-legacy.yaml"
        legacy_path.parent.mkdir(parents=True)
        legacy_path.write_text(_legacy_record_text(), encoding="utf-8")

        rc, out = _sweep_orphans(self.tmp)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_unknown_owner"], [str(legacy_path)])
        rec = _load(legacy_path)
        self.assertIsNone(rec.get("final_status"))

    def test_already_terminal_record_is_left_alone(self):
        res = _start(self.tmp, request="already done")
        _complete_scope_review(res["path"])
        main(["finish", res["path"], "--status", "completed_and_merged"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)

        rc, out = _sweep_orphans(self.tmp)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_live"], [])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "completed_and_merged")

    # --- opt-in bounded unknown-owner TTL ---

    def _unbound_past_ttl(self, request="unbound dispatch"):
        res = _start(self.tmp, request=request)
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        return res

    def test_unknown_owner_past_ttl_without_work_product_is_closed(self):
        res = self._unbound_past_ttl()

        rc, out = _sweep_orphans(
            self.tmp, status="failed_recoverable", unknown_owner_ttl_seconds=3600
        )

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [res["path"]])
        self.assertEqual(repo["skipped_unknown_owner"], [])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "failed_recoverable")
        self.assertIn("reconciliation=unknown_owner", rec["merge_result"])
        self.assertIn("unknown_owner_ttl_seconds=3600", rec["merge_result"])
        self.assertIn(res["run_id"], rec["merge_result"])

    def test_unknown_owner_younger_than_ttl_stays_skipped(self):
        res = _start(self.tmp, request="unbound dispatch")
        self._backdate_updated_at(res["path"], seconds_ago=5000)

        rc, out = _sweep_orphans(
            self.tmp, ttl_seconds=1200, unknown_owner_ttl_seconds=99999
        )

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_unknown_owner"], [res["path"]])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def _assert_past_ttl_stays_skipped(self, res):
        rc, out = _sweep_orphans(self.tmp, unknown_owner_ttl_seconds=3600)
        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_unknown_owner"], [res["path"]])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_unknown_owner_past_ttl_with_worktree_stays_skipped(self):
        res = self._unbound_past_ttl()
        main(["set", res["path"], "worktree", "/tmp/some-worktree"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._assert_past_ttl_stays_skipped(res)

    def test_unknown_owner_past_ttl_with_files_changed_stays_skipped(self):
        res = self._unbound_past_ttl()
        main(["append", res["path"], "files_changed", "src/x.py"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._assert_past_ttl_stays_skipped(res)

    def test_unknown_owner_past_ttl_with_pull_request_stays_skipped(self):
        res = self._unbound_past_ttl()
        main(["set", res["path"], "pull_request", "https://github.com/o/r/pull/1"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._assert_past_ttl_stays_skipped(res)

    def test_unknown_owner_without_updated_at_stays_skipped_even_with_flag(self):
        legacy_path = Path(self.tmp) / "legacy-repo" / "go-legacy.yaml"
        legacy_path.parent.mkdir(parents=True)
        legacy_path.write_text(_legacy_record_text(), encoding="utf-8")

        rc, out = _sweep_orphans(self.tmp, unknown_owner_ttl_seconds=1)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_unknown_owner"], [str(legacy_path)])
        self.assertIsNone(_load(legacy_path).get("final_status"))

    def test_unknown_owner_past_ttl_without_flag_stays_skipped(self):
        res = self._unbound_past_ttl()

        rc, out = _sweep_orphans(self.tmp)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_unknown_owner"], [res["path"]])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_unknown_owner_dry_run_lists_closed_without_writing(self):
        res = self._unbound_past_ttl()

        rc, out = _sweep_orphans(self.tmp, unknown_owner_ttl_seconds=3600, dry_run=True)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [res["path"]])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_dry_run_reports_without_writing(self):
        res = _start(self.tmp, request="orphaned dispatch")
        main(["bind-detached-owner", res["path"], "--name", "go-orphan"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._exit_stack.enter_context(_stub_detach_status("gone"))

        rc, out = _sweep_orphans(self.tmp, dry_run=True)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [res["path"]])
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])

    def test_explicit_note_used_as_merge_result(self):
        res = _start(self.tmp, request="orphaned dispatch")
        main(["bind-detached-owner", res["path"], "--name", "go-orphan"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._exit_stack.enter_context(_stub_detach_status("gone"))

        rc, _out = _sweep_orphans(
            self.tmp, note="auto-reconciled: backlog cleanup 2026-08-21"
        )

        self.assertEqual(rc, 0)
        rec = _load(Path(res["path"]))
        self.assertEqual(
            rec["merge_result"], "auto-reconciled: backlog cleanup 2026-08-21"
        )

    def test_repo_filter_only_sweeps_matching_repo_dir(self):
        mine = _start(self.tmp, repo="/tmp/repo-a", request="mine")
        other = _start(self.tmp, repo="/tmp/repo-b", request="other")
        for res in (mine, other):
            main(["bind-detached-owner", res["path"], "--name", "go-x"])
            self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._exit_stack.enter_context(_stub_detach_status("gone"))

        rc, out = _sweep_orphans(self.tmp, repo="/tmp/repo-a")

        self.assertEqual(rc, 0)
        self.assertEqual(len(out["repos"]), 1)
        self.assertEqual(out["repos"][0]["repo"], "repo-a")
        self.assertEqual(_load(Path(mine["path"]))["final_status"], "failed_terminal")
        self.assertIsNone(_load(Path(other["path"]))["final_status"])

    def test_malformed_record_is_skipped_and_never_closed(self):
        res = _start(self.tmp, request="orphaned dispatch")
        main(["bind-detached-owner", res["path"], "--name", "go-orphan"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        self._exit_stack.enter_context(_stub_detach_status("gone"))
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        rc, out = _sweep_orphans(self.tmp)

        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [res["path"]])
        self.assertNotIn(str(corrupted), repo["closed"])
        self.assertTrue(corrupted.exists())
        self.assertEqual(len(repo["warnings"]), 1)
        self.assertIn(str(corrupted), repo["warnings"][0])

    def test_missing_dir_returns_empty_repos_list(self):
        empty = tempfile.mkdtemp()
        rc, out = _sweep_orphans(str(Path(empty, "does-not-exist")))
        self.assertEqual(rc, 0)
        self.assertEqual(out, {"repos": []})

    def test_rejects_unknown_status(self):
        with self.assertRaises(SystemExit):
            main(["sweep-orphans", "--dir", self.tmp, "--status", "not_a_real_status"])

    def test_only_confirmation_line_reaches_stdout(self):
        """`cmd_finish`'s own per-record print must be captured, not leaked --
        otherwise a sweep closing more than one record would print multiple
        top-level JSON objects instead of one summary."""
        a = _start(self.tmp, request="orphan a")
        b = _start(self.tmp, request="orphan b")
        for res in (a, b):
            main(["bind-detached-owner", res["path"], "--name", "go-orphan"])
            self._backdate_updated_at(res["path"], seconds_ago=99999)

        argv = ["sweep-orphans", "--dir", self.tmp, "--status", "failed_terminal"]
        out = StringIO()
        with _stub_detach_status("gone"), patch("sys.stdout", out):
            rc = main(argv)

        self.assertEqual(rc, 0)
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertEqual(
            sorted(payload["repos"][0]["closed"]), sorted([a["path"], b["path"]])
        )


class TestAssertTerminal(unittest.TestCase):
    """Did this run actually reach `finish()`, or did a blocking adapter/
    headless spawn's child process just exit without ever writing a
    final_status? `child.wait()` proves the process exited, not that."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_non_terminal_run_exits_one(self):
        res = _start(self.tmp)
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["assert-terminal", res["path"]])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["terminal"])
        self.assertIsNone(payload["final_status"])

    def test_finished_run_exits_zero_with_final_status(self):
        res = _start(self.tmp)
        _complete_scope_review(res["path"])
        main(["finish", res["path"], "--status", "investigation_complete"])
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["assert-terminal", res["path"]])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["terminal"])
        self.assertEqual(payload["final_status"], "investigation_complete")


class TestLiveness(unittest.TestCase):
    """`updated_at` heartbeat + `dispatch_id` identity -- the Active-run-resume
    evidence test's missing signal, per docs/specs/research/
    concurrent-go-dispatch-brief-claim-race.md recommended fix #3."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _backdate_updated_at(self, path, seconds_ago):
        """Directly rewrite `updated_at` bypassing `_save()`'s own auto-stamp
        (every `main(["set", ...])` call would otherwise reset it to now)."""
        record = _load(Path(path))
        then = datetime.now(UTC) - timedelta(seconds=seconds_ago)
        record["updated_at"] = then.strftime("%Y-%m-%dT%H:%M:%S%z")
        Path(path).write_text(run_record._render(record), encoding="utf-8")

    def test_start_stamps_updated_at(self):
        res = _start(self.tmp)
        rec = _load(Path(res["path"]))
        self.assertIn("updated_at", rec)
        self.assertIsNotNone(rec["updated_at"])

    def test_set_refreshes_the_heartbeat(self):
        res = _start(self.tmp)
        path = res["path"]
        self._backdate_updated_at(path, seconds_ago=9999)
        main(["set", path, "status", "executing"])
        rec = _load(Path(path))
        result = _run_liveness(rec, ttl_seconds=1200)
        self.assertTrue(result["fresh"])

    def test_fresh_heartbeat_within_ttl(self):
        res = _start(self.tmp)
        path = res["path"]
        self._backdate_updated_at(path, seconds_ago=60)
        result = _run_liveness(_load(Path(path)), ttl_seconds=1200)
        self.assertTrue(result["fresh"])
        self.assertIsNone(result["reason"])

    def test_stale_heartbeat_beyond_ttl(self):
        res = _start(self.tmp)
        path = res["path"]
        self._backdate_updated_at(path, seconds_ago=99999)
        result = _run_liveness(_load(Path(path)), ttl_seconds=1200)
        self.assertFalse(result["fresh"])

    def test_terminal_record_is_never_fresh_regardless_of_heartbeat_age(self):
        res = _start(self.tmp)
        path = res["path"]
        _complete_scope_review(path)
        main(["finish", path, "--status", "completed_and_merged"])
        self._backdate_updated_at(path, seconds_ago=1)
        result = _run_liveness(_load(Path(path)), ttl_seconds=1200)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["reason"], "terminal")

    def test_no_heartbeat_ever_recorded_is_stale_not_a_crash(self):
        legacy_path = Path(self.tmp) / "go-legacy.yaml"
        legacy_path.write_text(_legacy_record_text(), encoding="utf-8")
        result = _run_liveness(_load(legacy_path), ttl_seconds=1200)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["reason"], "no_heartbeat")

    def test_same_dispatch_id_matches(self):
        res = _start(self.tmp, dispatch_id="go-abc123")
        result = _run_liveness(
            _load(Path(res["path"])), ttl_seconds=1200, caller_dispatch_id="go-abc123"
        )
        self.assertTrue(result["same_dispatch"])

    def test_different_dispatch_id_does_not_match(self):
        res = _start(self.tmp, dispatch_id="go-abc123")
        result = _run_liveness(
            _load(Path(res["path"])), ttl_seconds=1200, caller_dispatch_id="go-xyz789"
        )
        self.assertFalse(result["same_dispatch"])

    def test_no_dispatch_id_recorded_never_matches(self):
        res = _start(self.tmp)  # no --dispatch-id
        result = _run_liveness(
            _load(Path(res["path"])), ttl_seconds=1200, caller_dispatch_id="go-xyz789"
        )
        self.assertFalse(result["same_dispatch"])

    def test_cli_liveness_subcommand(self):
        res = _start(self.tmp, dispatch_id="go-abc123")
        path = res["path"]
        self._backdate_updated_at(path, seconds_ago=60)
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(["liveness", path, "--dispatch-id", "go-abc123"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["fresh"])
        self.assertTrue(payload["same_dispatch"])
        self.assertEqual(payload["run_id"], res["run_id"])


class TestDetachedOwnerReconciliation(unittest.TestCase):
    """design.md D1-D3: bind the detached launch handle, read owner state
    through the detach status contract, classify, and let only
    `confirmed_orphan` reach `cmd_finish`."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _backdate_updated_at(self, path, seconds_ago):
        record = _load(Path(path))
        then = datetime.now(UTC) - timedelta(seconds=seconds_ago)
        record["updated_at"] = then.strftime("%Y-%m-%dT%H:%M:%S%z")
        Path(path).write_text(run_record._render(record), encoding="utf-8")

    def _bind(self, path, name="go-run-1", state_dir=None):
        argv = ["bind-detached-owner", path, "--name", name]
        if state_dir:
            argv += ["--state-dir", state_dir]
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(argv)
        return rc, json.loads(out.getvalue())

    def _liveness(self, path, **kw):
        return _run_liveness(_load(Path(path)), ttl_seconds=1200, **kw)

    # ── binding ─────────────────────────────────────────────────────────

    def test_bind_persists_name_and_optional_state_dir(self):
        res = _start(self.tmp)
        rc, payload = self._bind(res["path"], "go-run-1")
        self.assertEqual(rc, 0)
        self.assertEqual(payload["detached_owner_name"], "go-run-1")
        self.assertIsNone(payload["detached_owner_state_dir"])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["detached_owner_name"], "go-run-1")
        self.assertNotIn("detached_owner_state_dir", rec)

        rc, payload = self._bind(res["path"], "go-run-2", state_dir="/tmp/det")
        self.assertEqual(rc, 0)
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["detached_owner_name"], "go-run-2")
        self.assertEqual(rec["detached_owner_state_dir"], "/tmp/det")
        self.assertEqual(payload["detached_owner_state_dir"], "/tmp/det")
        # No pid is ever synthesized onto the record (D1).
        self.assertFalse(any("pid" in k for k in rec))

    def test_bind_rejects_malformed_name_without_writing(self):
        res = _start(self.tmp)
        before = Path(res["path"]).read_text()
        for bad in ("../escape", "has space", "", "-leading", "a/b"):
            with self.assertRaises(SystemExit):
                main(["bind-detached-owner", res["path"], "--name", bad])
        self.assertEqual(Path(res["path"]).read_text(), before)
        self.assertNotIn("detached_owner_name", _load(Path(res["path"])))

    def test_bind_refuses_terminal_record(self):
        res = _start(self.tmp)
        _complete_scope_review(res["path"])
        main(["finish", res["path"], "--status", "completed_and_merged"])
        with self.assertRaises(SystemExit):
            main(["bind-detached-owner", res["path"], "--name", "go-late"])
        self.assertNotIn("detached_owner_name", _load(Path(res["path"])))

    def test_liveness_probes_through_detach_status_with_stored_identity(self):
        res = _start(self.tmp)
        self._bind(res["path"], "go-run-1", state_dir="/tmp/custom-det")
        calls = []
        with _stub_detach_status("running", calls=calls):
            result = self._liveness(res["path"])
        self.assertEqual(calls, [("go-run-1", "/tmp/custom-det")])
        self.assertEqual(result["detached_owner"]["name"], "go-run-1")
        self.assertEqual(result["detached_owner"]["state_dir"], "/tmp/custom-det")
        self.assertEqual(result["detached_owner"]["pid"], 4242)

    def test_liveness_uses_default_state_dir_when_none_bound(self):
        res = _start(self.tmp)
        self._bind(res["path"], "go-run-1")
        calls = []
        with _stub_detach_status("running", calls=calls):
            self._liveness(res["path"])
        self.assertEqual(calls, [("go-run-1", str(run_record._detach.state_dir(None)))])

    # ── liveness decision table (D2) ────────────────────────────────────

    def test_unbound_record_is_unknown_owner_and_keeps_heartbeat_fields(self):
        res = _start(self.tmp)
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("running") as _:
            result = self._liveness(res["path"])
        self.assertFalse(result["fresh"])
        self.assertIsNone(result["detached_owner"])
        self.assertEqual(result["reconciliation"], "unknown_owner")
        for key in ("fresh", "age_seconds", "updated_at", "same_dispatch", "reason"):
            self.assertIn(key, result)

    def test_legacy_record_without_heartbeat_or_metadata_is_unknown_owner(self):
        legacy_path = Path(self.tmp) / "go-legacy.yaml"
        legacy_path.write_text(_legacy_record_text(), encoding="utf-8")
        result = _run_liveness(_load(legacy_path), ttl_seconds=1200)
        self.assertEqual(result["reason"], "no_heartbeat")
        self.assertIsNone(result["detached_owner"])
        self.assertEqual(result["reconciliation"], "unknown_owner")

    def test_stale_heartbeat_running_owner_is_active_process(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("running"):
            result = self._liveness(res["path"])
        self.assertFalse(result["fresh"])
        self.assertEqual(result["detached_owner"]["state"], "running")
        self.assertEqual(result["reconciliation"], "active_process")

    def test_stale_heartbeat_exited_owner_is_confirmed_orphan(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("exited", exit_code=1):
            result = self._liveness(res["path"])
        self.assertEqual(result["detached_owner"]["state"], "exited")
        self.assertEqual(result["detached_owner"]["exit_code"], 1)
        self.assertEqual(result["reconciliation"], "confirmed_orphan")

    def test_stale_heartbeat_gone_owner_is_confirmed_orphan(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("gone"):
            result = self._liveness(res["path"])
        self.assertEqual(result["reconciliation"], "confirmed_orphan")

    def test_stale_heartbeat_unknown_owner_state_is_unknown_owner(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("unknown", pid=None):
            result = self._liveness(res["path"])
        self.assertEqual(result["detached_owner"]["state"], "unknown")
        self.assertEqual(result["reconciliation"], "unknown_owner")

    def test_malformed_persisted_binding_is_unknown_owner_and_never_probed(self):
        res = _start(self.tmp)
        record = _load(Path(res["path"]))
        record["detached_owner_name"] = "../not a name"
        Path(res["path"]).write_text(run_record._render(record), encoding="utf-8")
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        calls = []
        with _stub_detach_status("exited", calls=calls):
            result = self._liveness(res["path"])
        self.assertEqual(calls, [])
        self.assertEqual(result["detached_owner"]["state"], "unknown")
        self.assertEqual(result["detached_owner"]["reason"], "malformed_owner_name")
        self.assertEqual(result["reconciliation"], "unknown_owner")

    def test_malformed_persisted_state_dir_is_unknown_owner_and_never_probed(self):
        """A non-string ``detached_owner_state_dir`` (e.g. a hand-edited list)
        must be retained as unknown-owner evidence, not raise TypeError out of
        liveness and abort a sweep."""
        res = _start(self.tmp)
        record = _load(Path(res["path"]))
        record["detached_owner_name"] = "go-test"
        record["detached_owner_state_dir"] = ["not", "a", "path"]
        Path(res["path"]).write_text(run_record._render(record), encoding="utf-8")
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        calls = []
        with _stub_detach_status("exited", calls=calls):
            result = self._liveness(res["path"])
        self.assertEqual(calls, [])
        self.assertEqual(result["detached_owner"]["state"], "unknown")
        self.assertEqual(
            result["detached_owner"]["reason"], "malformed_owner_state_dir"
        )
        self.assertEqual(result["reconciliation"], "unknown_owner")

    def test_fresh_heartbeat_after_owner_exit_is_not_orphan(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=30)
        with _stub_detach_status("exited", exit_code=0):
            result = self._liveness(res["path"])
        self.assertTrue(result["fresh"])
        self.assertEqual(result["reconciliation"], "recently_updated_after_owner_exit")

    def test_fresh_heartbeat_running_owner_is_active_process(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        with _stub_detach_status("running"):
            result = self._liveness(res["path"])
        self.assertTrue(result["fresh"])
        self.assertEqual(result["reconciliation"], "active_process")

    def test_terminal_record_is_terminal_class_and_never_probed(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        _complete_scope_review(res["path"])
        main(["finish", res["path"], "--status", "completed_and_merged"])
        calls = []
        with _stub_detach_status("running", calls=calls):
            result = self._liveness(res["path"])
        self.assertEqual(calls, [])
        self.assertFalse(result["fresh"])
        self.assertEqual(result["reason"], "terminal")
        self.assertEqual(result["reconciliation"], "terminal")
        self.assertIsNone(result["detached_owner"])

    def test_same_dispatch_does_not_override_owner_table(self):
        res = _start(self.tmp, dispatch_id="go-abc")
        self._bind(res["path"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("gone"):
            result = self._liveness(res["path"], caller_dispatch_id="go-abc")
        self.assertTrue(result["same_dispatch"])
        self.assertEqual(result["reconciliation"], "confirmed_orphan")

    def test_cli_liveness_reports_additive_fields(self):
        res = _start(self.tmp)
        self._bind(res["path"], "go-cli")
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        out = StringIO()
        with _stub_detach_status("exited", exit_code=3), patch("sys.stdout", out):
            rc = main(["liveness", res["path"]])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["fresh"])
        self.assertEqual(payload["reconciliation"], "confirmed_orphan")
        self.assertEqual(payload["detached_owner"]["name"], "go-cli")
        self.assertEqual(payload["detached_owner"]["exit_code"], 3)

    # ── sweep-orphans (D3) ──────────────────────────────────────────────

    def _sweep_state(self, state, *, seconds_ago, bind=True, dry_run=False, **stub):
        res = _start(self.tmp, request=f"sweep {state}")
        if bind:
            self._bind(res["path"], "go-sweep")
        self._backdate_updated_at(res["path"], seconds_ago=seconds_ago)
        with _stub_detach_status(state, **stub):
            rc, out = _sweep_orphans(self.tmp, dry_run=dry_run)
        self.assertEqual(rc, 0)
        return res, out["repos"][0]

    def _assert_only(self, repo, category, path):
        for key in (
            "closed",
            "skipped_live",
            "skipped_active_process",
            "skipped_unknown_owner",
        ):
            self.assertEqual(repo[key], [path] if key == category else [], key)

    def test_sweep_closes_confirmed_orphan_with_informative_note(self):
        res, repo = self._sweep_state("exited", seconds_ago=99999, exit_code=137)
        self._assert_only(repo, "closed", res["path"])
        rec = _load(Path(res["path"]))
        self.assertEqual(rec["final_status"], "failed_terminal")
        note = rec["merge_result"]
        self.assertIn("auto-reconciled", note)
        self.assertIn("reconciliation=confirmed_orphan", note)
        self.assertIn("detached_owner=go-sweep", note)
        self.assertIn("state=exited", note)
        self.assertIn("exit_code=137", note)

    def test_sweep_closes_gone_owner(self):
        res, repo = self._sweep_state("gone", seconds_ago=99999)
        self._assert_only(repo, "closed", res["path"])
        self.assertEqual(_load(Path(res["path"]))["final_status"], "failed_terminal")

    def test_sweep_dry_run_lists_confirmed_orphan_without_writing(self):
        res, repo = self._sweep_state("gone", seconds_ago=99999, dry_run=True)
        self._assert_only(repo, "closed", res["path"])
        rec = _load(Path(res["path"]))
        self.assertIsNone(rec["final_status"])
        self.assertIsNone(rec["merge_result"])

    def test_sweep_retains_running_owner_even_with_stale_heartbeat(self):
        res, repo = self._sweep_state("running", seconds_ago=99999)
        self._assert_only(repo, "skipped_active_process", res["path"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_sweep_retains_fresh_record_after_owner_exit_as_live(self):
        res, repo = self._sweep_state("exited", seconds_ago=30, exit_code=0)
        self._assert_only(repo, "skipped_live", res["path"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_sweep_retains_fresh_unbound_record_as_live(self):
        res, repo = self._sweep_state("running", seconds_ago=30, bind=False)
        self._assert_only(repo, "skipped_live", res["path"])

    def test_sweep_retains_stale_unknown_owner_state(self):
        res, repo = self._sweep_state("unknown", seconds_ago=99999, pid=None)
        self._assert_only(repo, "skipped_unknown_owner", res["path"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_sweep_retains_stale_unbound_record_as_unknown_owner(self):
        res, repo = self._sweep_state("gone", seconds_ago=99999, bind=False)
        self._assert_only(repo, "skipped_unknown_owner", res["path"])
        self.assertIsNone(_load(Path(res["path"]))["final_status"])

    def test_sweep_never_writes_active_or_unknown_records(self):
        active = _start(self.tmp, request="active")
        self._bind(active["path"], "go-active")
        unknown = _start(self.tmp, request="unknown")
        for res in (active, unknown):
            self._backdate_updated_at(res["path"], seconds_ago=99999)
        before = {r["path"]: Path(r["path"]).read_text() for r in (active, unknown)}
        with _stub_detach_status("running"):
            rc, out = _sweep_orphans(self.tmp)
        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        self.assertEqual(repo["closed"], [])
        self.assertEqual(repo["skipped_active_process"], [active["path"]])
        self.assertEqual(repo["skipped_unknown_owner"], [unknown["path"]])
        for path, text in before.items():
            self.assertEqual(Path(path).read_text(), text)

    def test_sweep_ignores_terminal_records(self):
        res = _start(self.tmp)
        self._bind(res["path"])
        _complete_scope_review(res["path"])
        main(["finish", res["path"], "--status", "completed_and_merged"])
        self._backdate_updated_at(res["path"], seconds_ago=99999)
        with _stub_detach_status("gone"):
            rc, out = _sweep_orphans(self.tmp)
        self.assertEqual(rc, 0)
        repo = out["repos"][0]
        for key in (
            "closed",
            "skipped_live",
            "skipped_active_process",
            "skipped_unknown_owner",
        ):
            self.assertEqual(repo[key], [])
        self.assertEqual(
            _load(Path(res["path"]))["final_status"], "completed_and_merged"
        )


def _find_by_worktree(tmp, **over):
    argv = [
        "find-by-worktree",
        "--dir",
        tmp,
        "--repo",
        over.get("repo", "/tmp/fake-repo"),
        "--worktree",
        over["worktree"],
    ]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    assert rc == 0
    return json.loads(out.getvalue())


def _set_started_at(path, when):
    """Directly rewrite `started_at` bypassing `_save()`'s own `updated_at`
    auto-stamp, so a test can control tie-break ordering without disturbing
    liveness-relevant fields."""
    record = _load(Path(path))
    record["started_at"] = when.strftime("%Y-%m-%dT%H:%M:%S%z")
    Path(path).write_text(run_record._render(record), encoding="utf-8")


class TestFindByWorktree(unittest.TestCase):
    """`find-by-worktree` resolves a worktree path to its owning non-terminal
    run record -- the lookup the deletion liveness guard feeds into
    `liveness` (#worktree-deletion-liveness-guard)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_exact_match_returns_the_owning_run(self):
        res = _start(self.tmp, request="worktree-scoped run")
        wt = "/home/user/worktrees/foo-1.1"
        main(["set", res["path"], "worktree", wt])

        result = _find_by_worktree(self.tmp, worktree=wt)

        self.assertEqual(
            result, {"found": True, "path": res["path"], "run_id": res["run_id"]}
        )

    def test_no_match_returns_found_false(self):
        res = _start(self.tmp, request="unrelated worktree")
        main(["set", res["path"], "worktree", "/home/user/worktrees/other"])

        result = _find_by_worktree(
            self.tmp, worktree="/home/user/worktrees/not-tracked"
        )

        self.assertEqual(result, {"found": False, "path": None, "run_id": None})

    def test_terminal_record_never_matches(self):
        res = _start(self.tmp, request="finished run")
        wt = "/home/user/worktrees/finished"
        main(["set", res["path"], "worktree", wt])
        _complete_scope_review(res["path"])
        out = StringIO()
        with patch("sys.stdout", out):
            main(["finish", res["path"], "--status", "completed_and_merged"])

        result = _find_by_worktree(self.tmp, worktree=wt)

        self.assertEqual(result, {"found": False, "path": None, "run_id": None})

    def test_malformed_sibling_record_is_skipped_not_fatal(self):
        """A malformed record among the scanned files (hand-edited, or written
        by a generic YAML tool) must be skipped with a warning, matching
        `active-conflicts`' own tolerance policy -- never abort the scan."""
        wt = "/home/user/worktrees/mixed"
        res = _start(self.tmp, request="valid run")
        main(["set", res["path"], "worktree", wt])
        corrupted = Path(self.tmp) / "fake-repo" / "go-corrupted.yaml"
        corrupted.write_text(
            "run_id: go-corrupted\n"
            "request_summary: fix the thing across a line that\n"
            "  wraps unexpectedly without quoting\n"
        )

        out = StringIO()
        err = StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            rc = main(
                [
                    "find-by-worktree",
                    "--dir",
                    self.tmp,
                    "--repo",
                    "/tmp/fake-repo",
                    "--worktree",
                    wt,
                ]
            )

        self.assertEqual(rc, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(
            result, {"found": True, "path": res["path"], "run_id": res["run_id"]}
        )
        self.assertIn(str(corrupted), err.getvalue())

    def test_multiple_non_terminal_candidates_resolve_to_most_recently_started(self):
        wt = "/home/user/worktrees/contested"
        older = _start(self.tmp, request="older run")
        main(["set", older["path"], "worktree", wt])
        _set_started_at(older["path"], datetime.now(UTC) - timedelta(hours=2))
        newer = _start(self.tmp, request="newer run")
        main(["set", newer["path"], "worktree", wt])
        _set_started_at(newer["path"], datetime.now(UTC) - timedelta(minutes=1))

        result = _find_by_worktree(self.tmp, worktree=wt)

        self.assertEqual(
            result, {"found": True, "path": newer["path"], "run_id": newer["run_id"]}
        )


def _worktree_conflict(tmp, **over):
    argv = [
        "worktree-conflict",
        "--dir",
        tmp,
        "--repo",
        over.get("repo", "/tmp/fake-repo"),
        "--worktree",
        over["worktree"],
    ]
    if over.get("dispatch_id") is not None:
        argv += ["--dispatch-id", over["dispatch_id"]]
    if over.get("ttl_seconds") is not None:
        argv += ["--ttl-seconds", str(over["ttl_seconds"])]
    out = StringIO()
    with patch("sys.stdout", out):
        rc = main(argv)
    assert rc == 0
    return json.loads(out.getvalue())


class TestWorktreeConflict(unittest.TestCase):
    """`worktree-conflict`: the single-call find-by-worktree + liveness
    combination a real-time enforcement point (e.g. a PreToolUse hook) calls
    before mutating a worktree a concurrent dispatch may also be
    committing/pushing to -- the near-miss this exists to catch
    (worktrail PR #86: an orchestrator dispatch committed+pushed to a
    worktree while an interactive session was mid-edit in the same one)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _backdate_updated_at(self, path, seconds_ago):
        record = _load(Path(path))
        then = datetime.now(UTC) - timedelta(seconds=seconds_ago)
        record["updated_at"] = then.strftime("%Y-%m-%dT%H:%M:%S%z")
        Path(path).write_text(run_record._render(record), encoding="utf-8")

    def test_untracked_worktree_is_never_a_conflict(self):
        result = _worktree_conflict(
            self.tmp, worktree="/home/user/worktrees/nobody-home"
        )
        self.assertEqual(
            result,
            {
                "conflict": False,
                "found": False,
                "run_id": None,
                "path": None,
                "fresh": None,
                "same_dispatch": None,
                "age_seconds": None,
                "reason": "not_tracked",
            },
        )

    def test_fresh_other_dispatch_is_a_conflict(self):
        wt = "/home/user/worktrees/contested"
        owner = _start(self.tmp, dispatch_id="go-owner111")
        main(["set", owner["path"], "worktree", wt])
        self._backdate_updated_at(owner["path"], seconds_ago=60)

        result = _worktree_conflict(self.tmp, worktree=wt, dispatch_id="go-caller222")

        self.assertTrue(result["conflict"])
        self.assertTrue(result["found"])
        self.assertEqual(result["run_id"], owner["run_id"])
        self.assertTrue(result["fresh"])
        self.assertFalse(result["same_dispatch"])
        self.assertIsNone(result["reason"])

    def test_own_dispatch_is_never_a_conflict_even_if_fresh(self):
        wt = "/home/user/worktrees/mine"
        owner = _start(self.tmp, dispatch_id="go-same999")
        main(["set", owner["path"], "worktree", wt])
        self._backdate_updated_at(owner["path"], seconds_ago=60)

        result = _worktree_conflict(self.tmp, worktree=wt, dispatch_id="go-same999")

        self.assertFalse(result["conflict"])
        self.assertTrue(result["found"])
        self.assertTrue(result["same_dispatch"])
        self.assertEqual(result["reason"], "same_dispatch")

    def test_stale_owner_is_not_a_conflict(self):
        wt = "/home/user/worktrees/abandoned"
        owner = _start(self.tmp, dispatch_id="go-crashed333")
        main(["set", owner["path"], "worktree", wt])
        self._backdate_updated_at(owner["path"], seconds_ago=99999)

        result = _worktree_conflict(self.tmp, worktree=wt, dispatch_id="go-caller444")

        self.assertFalse(result["conflict"])
        self.assertTrue(result["found"])
        self.assertFalse(result["fresh"])
        self.assertEqual(result["reason"], "stale")

    def test_no_dispatch_id_supplied_still_reports_a_fresh_conflict(self):
        wt = "/home/user/worktrees/no-caller-identity"
        owner = _start(self.tmp, dispatch_id="go-owner555")
        main(["set", owner["path"], "worktree", wt])
        self._backdate_updated_at(owner["path"], seconds_ago=60)

        result = _worktree_conflict(self.tmp, worktree=wt)

        self.assertTrue(result["conflict"])
        self.assertFalse(result["same_dispatch"])


class TestPendingDecisionEvents(unittest.TestCase):
    """`decision` subcommand / `record_decision_event`: the run-record side of
    the versioned pending-decision envelope contract (workqueue/decisions.py).
    Every lifecycle hop a run participates in stamps one idempotent entry into
    the record's `pending_decisions` list."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        res = _start(self.tmp)
        self.path = res["path"]
        self.run_id = res["run_id"]

    def _record(self, event, decision_id, note=None):
        return record_decision_event(self.path, event, decision_id, note)

    def test_start_seeds_empty_pending_decisions_list(self):
        rec = _load(Path(self.path))
        self.assertEqual(rec["pending_decisions"], [])

    def test_event_vocabulary_is_the_five_lifecycle_hops(self):
        self.assertEqual(
            DECISION_EVENTS,
            ("asked", "presented", "answered", "consumed", "superseded"),
        )

    def test_recorded_entry_carries_timestamp_event_and_id(self):
        result = self._record("asked", "dec-spec-collision-ab12cd34ef56")
        self.assertEqual(result["status"], "recorded")
        entry = result["entry"]
        self.assertIn("[asked] dec-spec-collision-ab12cd34ef56", entry)
        rec = _load(Path(self.path))
        self.assertEqual(len(rec["pending_decisions"]), 1)
        self.assertEqual(rec["pending_decisions"][0], entry)
        # every _save() refreshes the heartbeat too -- the entry doubles as
        # liveness evidence for the dispatch that recorded it
        self.assertTrue(_run_liveness(rec, ttl_seconds=1200)["fresh"])

    def test_note_is_appended_to_the_entry(self):
        result = self._record("superseded", "dec-old", note="replaced by dec-new")
        self.assertIn("[superseded] dec-old", result["entry"])
        self.assertIn("replaced by dec-new", result["entry"])

    def test_re_recording_same_event_and_id_is_already_recorded(self):
        first = self._record("consumed", "dec-x")
        second = self._record("consumed", "dec-x")
        self.assertEqual(second["status"], "already-recorded")
        self.assertEqual(second["entry"], first["entry"])
        rec = _load(Path(self.path))
        self.assertEqual(len(rec["pending_decisions"]), 1)
        # a retry with a DIFFERENT note still converges on the original entry
        third = self._record("consumed", "dec-x", note="retry")
        self.assertEqual(third["status"], "already-recorded")

    def test_same_id_different_events_are_distinct_entries(self):
        self._record("asked", "dec-x")
        presented = self._record("presented", "dec-x")
        answered = self._record("answered", "dec-x")
        consumed = self._record("consumed", "dec-x")
        self.assertEqual(presented["status"], "recorded")
        self.assertEqual(answered["status"], "recorded")
        self.assertEqual(consumed["status"], "recorded")
        rec = _load(Path(self.path))
        self.assertEqual(len(rec["pending_decisions"]), 4)

    def test_similar_ids_are_never_confused_by_prefix_match(self):
        self._record("asked", "dec-x")
        other = self._record("asked", "dec-x-extra")
        self.assertEqual(other["status"], "recorded")
        rec = _load(Path(self.path))
        self.assertEqual(len(rec["pending_decisions"]), 2)

    def test_unknown_event_and_blank_decision_id_are_rejected(self):
        with pytest.raises(SystemExit, match="not an allowed decision event"):
            self._record("filed", "dec-x")
        with pytest.raises(SystemExit, match="--decision-id is required"):
            self._record("asked", "   ")
        rec = _load(Path(self.path))
        self.assertEqual(rec["pending_decisions"], [])

    def test_missing_pending_decisions_field_is_bootstrapped_for_legacy_records(self):
        legacy = Path(self.tmp) / "go-legacy.yaml"
        legacy.write_text(_legacy_record_text(), encoding="utf-8")
        result = record_decision_event(str(legacy), "asked", "dec-legacy")
        self.assertEqual(result["status"], "recorded")
        rec = _load(legacy)
        self.assertEqual(len(rec["pending_decisions"]), 1)

    def test_cli_decision_subcommand_roundtrip(self):
        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "decision",
                    self.path,
                    "--event",
                    "presented",
                    "--decision-id",
                    "dec-cli-1",
                    "--note",
                    "shown at attended host",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "recorded")
        self.assertEqual(payload["decision_id"], "dec-cli-1")

        out = StringIO()
        with patch("sys.stdout", out):
            rc = main(
                [
                    "decision",
                    self.path,
                    "--event",
                    "presented",
                    "--decision-id",
                    "dec-cli-1",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "already-recorded")
        rec = _load(Path(self.path))
        self.assertEqual(len(rec["pending_decisions"]), 1)


def _attestation_entry(**over):
    entry = {
        "schema_version": run_record.MANAGED_CODEX_ATTESTATION_SCHEMA_VERSION,
        "recorded_at": "2026-09-10T12:00:00+0000",
        "worktrail_version": "1.1.41",
        "worktrail_commit": "13a5713764c8ae0216f6d589835ba330e87a0430",
        "nonce": "fresh-session-1",
        "selected_provider": "codex",
        "selected_model": None,
        "effective_provider": "codex",
        "effective_model": None,
        "child_home_isolated_writable": True,
        "runtime_ready": True,
        "auth_usable": True,
        "report_back_success": True,
        "stage": "report_back",
        "success": True,
        "diagnostic": "codex probe replied with the expected sentinel",
    }
    entry.update(over)
    return entry


class TestManagedCodexAttestation(unittest.TestCase):
    """The narrow, versioned managed-attestation entry API."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = Path(_start(self.tmp)["path"])

    def _record(self, **over):
        return run_record.record_managed_codex_attestation(
            self.path, _attestation_entry(**over)
        )

    def _rejects(self, **over):
        with self.assertRaises(run_record.ManagedCodexAttestationError):
            self._record(**over)
        self.assertEqual(run_record.load_managed_codex_attestations(self.path), [])

    def test_stage_vocabulary_matches_the_probe(self):
        from worktrail.orchestrator.codex_probe import StageOutcome

        self.assertEqual(
            run_record.MANAGED_CODEX_ATTESTATION_STAGES,
            tuple(stage.value for stage in StageOutcome),
        )

    def test_success_entry_round_trips_through_the_writer(self):
        stored = self._record()
        self.assertEqual(stored, _attestation_entry())
        self.assertEqual(
            run_record.load_managed_codex_attestations(self.path), [stored]
        )
        record = _load(self.path)
        self.assertEqual(len(record["managed_codex_attestations"]), 1)
        self.assertEqual(record["selected_route"], "F")  # rest untouched
        # Written by the line renderer: re-parse is clean, no hand-edit garbage.
        self.assertIsInstance(_load(self.path), dict)

    def test_failure_entry_serializes_with_one_classified_stage(self):
        stored = self._record(
            stage="authentication",
            success=False,
            auth_usable=False,
            runtime_ready=False,
            report_back_success=False,
            effective_provider=None,
            diagnostic="parent Codex is not authenticated with ChatGPT",
        )
        self.assertEqual(stored["stage"], "authentication")
        self.assertFalse(stored["success"])
        self.assertIsNone(stored["effective_provider"])
        self.assertEqual(
            run_record.load_managed_codex_attestations(self.path)[0], stored
        )

    def test_two_invocations_append_two_entries(self):
        self._record(nonce="n-one")
        self._record(nonce="n-two")
        self.assertEqual(
            [e["nonce"] for e in run_record.load_managed_codex_attestations(self.path)],
            ["n-one", "n-two"],
        )

    def test_rejects_invalid_stage_and_schema(self):
        self._rejects(stage="spawn")
        self._rejects(stage=None)
        self._rejects(schema_version=2)
        self._rejects(success=True, stage="timeout")

    def test_rejects_non_boolean_signals(self):
        for field in (
            "child_home_isolated_writable",
            "runtime_ready",
            "auth_usable",
            "report_back_success",
            "success",
        ):
            self._rejects(**{field: "true"})
            self._rejects(**{field: 1})

    def test_rejects_malformed_identity_version_nonce_timestamp(self):
        self._rejects(worktrail_version="1.0; rm -rf")
        self._rejects(worktrail_commit="")
        self._rejects(nonce="abc")
        self._rejects(nonce="has space")
        self._rejects(recorded_at="yesterday")
        self._rejects(selected_provider=None)
        self._rejects(selected_provider="code x")
        self._rejects(effective_model=42)

    def test_rejects_unknown_fields_including_raw_output_and_env(self):
        with self.assertRaises(run_record.ManagedCodexAttestationError):
            run_record.record_managed_codex_attestation(
                self.path, {**_attestation_entry(), "stdout": "x"}
            )
        with self.assertRaises(run_record.ManagedCodexAttestationError):
            run_record.record_managed_codex_attestation(
                self.path, {**_attestation_entry(), "env": {"CODEX_HOME": "/x"}}
            )
        entry = _attestation_entry()
        del entry["nonce"]
        with self.assertRaises(run_record.ManagedCodexAttestationError):
            run_record.record_managed_codex_attestation(self.path, entry)
        with self.assertRaises(run_record.ManagedCodexAttestationError):
            run_record.record_managed_codex_attestation(self.path, ["not", "a", "map"])
        self.assertEqual(run_record.load_managed_codex_attestations(self.path), [])

    def test_rejects_raw_output_shaped_diagnostic(self):
        self._rejects(diagnostic='{"type": "error", "message": "boom"}')
        self._rejects(diagnostic="line one\nline two")
        self._rejects(diagnostic="")
        self._rejects(diagnostic="x" * 301)

    def test_rejects_credential_shaped_values(self):
        self._rejects(diagnostic="token=abc123def")
        self._rejects(diagnostic="api_key: sk-live-abcdefgh")
        self._rejects(diagnostic="refused sk-abcdefghijklmnop")
        self._rejects(diagnostic="session eyJhbGciOiJIUzI1NiJ9.payload")
        self._rejects(diagnostic="Authorization: Bearer xyz")
        self._rejects(diagnostic="set cookie for account")
        self._rejects(nonce="sk-abcdefghijkl")

    def test_rejects_credential_file_locations(self):
        self._rejects(diagnostic="could not read auth.json")
        self._rejects(diagnostic="linked /home/u/.codex/auth.json.save")
        self._rejects(diagnostic="CODEX_HOME=/tmp/x is read-only")
        self._rejects(diagnostic="parent home /srv/codex-home/ denied")
        self._rejects(diagnostic="found ~/.netrc")
        self._rejects(diagnostic="credentials.json missing")

    def test_writer_refuses_a_hand_edited_record(self):
        self.path.write_text(
            self.path.read_text() + "- category: garbage\n", encoding="utf-8"
        )
        with self.assertRaises(run_record.RunRecordFormatError):
            self._record()


if __name__ == "__main__":
    unittest.main(verbosity=2)


def test_finish_reconciles_consumed_briefs(tmp_path, monkeypatch, capsys):
    from worktrail.workqueue import work_queue

    monkeypatch.setenv("WORK_QUEUE_DIR", str(tmp_path / "queue-root"))
    queue = work_queue.queue_dir()
    queue.mkdir(parents=True)

    def claim(ident, owner="dispatch"):
        (queue / f"{ident}.md").write_text(
            f"---\nid: {ident}\nstatus: queued\nfocus: test\n---\n\nTest\n"
        )
        assert work_queue.claim(ident, by=owner)["status"] == "claimed"
        return work_queue.picked_dir() / f"{ident}.md"

    def finish(ident, status, *, owner="dispatch", scalar=None, pr=False):
        path = claim(ident, owner)
        run = _start(str(tmp_path / ident), dispatch_id="dispatch")
        if scalar is None:
            main(["set-list", run["path"], "handoffs_consumed", ident])
        else:
            main(["set", run["path"], "handoffs_consumed", scalar])
        args = ["finish", run["path"], "--status", status]
        if pr:
            _complete_scope_review(run["path"])
            args += ["--pr", "https://github.com/x/y/pull/1"]
        capsys.readouterr()
        assert main(args) == 0
        return path, run, capsys.readouterr()

    path, run, output = finish("failed", "failed_recoverable")
    assert not path.exists()
    assert "released-at" in work_queue._read_frontmatter(queue / "failed.md")
    assert "brief released: failed" in output.err
    assert json.loads(output.out) == {
        "final_status": "failed_recoverable",
        "path": run["path"],
    }

    with (
        patch("worktrail.router.run_record._enforce_merge_state_gate"),
        patch("worktrail.router.run_record._enforce_review_thread_gate"),
        patch("worktrail.router.pr_labels.ensure_pr_risk_label"),
    ):
        path, _, output = finish("merged", "completed_and_merged", pr=True)
    assert work_queue._read_frontmatter(path)["status"] == "done"
    assert "brief closed: merged" in output.err

    path, _, output = finish("foreign", "failed_recoverable", owner="foreign")
    assert path.exists()
    assert "brief skipped: foreign: claim is live" in output.err

    path, _, output = finish("malformed", "failed_recoverable", scalar='["malformed"]')
    assert path.exists()
    assert "malformed handoffs_consumed" in output.err

    path = claim("done")
    work_queue._set_fm_fields(path, {"status": "done"})
    before = path.read_bytes()
    run = _start(str(tmp_path / "done"), dispatch_id="dispatch")
    main(["set-list", run["path"], "handoffs_consumed", "done"])
    capsys.readouterr()
    assert main(["finish", run["path"], "--status", "failed_recoverable"]) == 0
    assert path.read_bytes() == before
    assert "brief skipped: done: not picked" in capsys.readouterr().err


def test_finish_queue_failure_and_empty_stdout(tmp_path, monkeypatch, capsys):
    from worktrail.workqueue import work_queue

    monkeypatch.setenv("WORK_QUEUE_DIR", str(tmp_path / "queue-root"))
    run = _start(str(tmp_path / "failure"), dispatch_id="dispatch")
    main(["set-list", run["path"], "handoffs_consumed", "brief"])
    monkeypatch.setattr(
        work_queue,
        "picked_dir",
        lambda: (_ for _ in ()).throw(OSError("queue unavailable")),
    )
    capsys.readouterr()
    assert main(["finish", run["path"], "--status", "failed_recoverable"]) == 0
    output = capsys.readouterr()
    assert "queue unavailable" in output.err
    assert _load(Path(run["path"]))["status"] == "done"
    assert json.loads(output.out)["final_status"] == "failed_recoverable"

    empty = _start(str(tmp_path / "empty"))
    capsys.readouterr()
    assert main(["finish", empty["path"], "--status", "investigation_complete"]) == 0
    output = capsys.readouterr()
    assert (
        output.out
        == json.dumps({"final_status": "investigation_complete", "path": empty["path"]})
        + "\n"
    )
    assert output.err == ""
