from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from worktrail.router import reconcile_stack


class StackFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bare = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.bare.mkdir()
        self.repo.mkdir()
        self._git(self.bare, "init", "--bare", "-q")
        self._git(self.repo, "init", "-q", "-b", "main")
        self._git(self.repo, "config", "user.email", "test@example.com")
        self._git(self.repo, "config", "user.name", "Test")
        (self.repo / "inside.txt").write_text("base\n", encoding="utf-8")
        self._commit(self.repo, "base")
        self._git(self.repo, "remote", "add", "origin", str(self.bare))
        self._git(self.repo, "push", "-q", "-u", "origin", "main")
        self.base_oid = self._git(self.repo, "rev-parse", "HEAD")
        self.prs: dict[int, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.gate_exit = 0
        self.pr_views: dict[int, int] = {}
        self.drift_before_publish: int | None = None

    @staticmethod
    def _git(repo: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            text=True,
            capture_output=True,
        )
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def _commit(self, repo: Path, message: str) -> str:
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def add_pr(
        self,
        number: int,
        branch: str,
        *,
        base: str = "main",
        file: str = "inside.txt",
        content: str = "feature\n",
        parent: int | None = None,
        start: str = "main",
    ) -> None:
        self._git(self.repo, "checkout", "-q", "-b", branch, start)
        (self.repo / file).write_text(content, encoding="utf-8")
        head_oid = self._commit(self.repo, f"PR {number}")
        self._git(self.repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        self._git(self.bare, "update-ref", f"refs/pull/{number}/head", head_oid)
        self._git(self.repo, "checkout", "-q", "main")
        base_oid = (
            self._git(self.repo, "rev-parse", f"origin/{base}")
            if base != "main"
            else self.base_oid
        )
        self.prs[number] = {
            "number": number,
            "state": "OPEN",
            "url": f"https://github.com/acme/widgets/pull/{number}",
            "headRefName": branch,
            "headRefOid": head_oid,
            "baseRefName": base,
            "baseRefOid": base_oid,
            "mergeable": "UNKNOWN",
            "mergeStateStatus": "UNKNOWN",
            "statusCheckRollup": [{"name": "CI", "status": "IN_PROGRESS"}],
            "_parent": parent,
        }

    def manifest(self, entries: list[dict[str, Any]]) -> Path:
        path = self.root / "stack.json"
        path.write_text(json.dumps({"pull_requests": entries}), encoding="utf-8")
        return path

    def runner(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(command)
        if command[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="acme/widgets", stderr=""
            )
        if command[:3] == ["gh", "pr", "view"]:
            number = int(command[3])
            self.pr_views[number] = self.pr_views.get(number, 0) + 1
            if number == self.drift_before_publish and self.pr_views[number] == 3:
                self.prs[number]["headRefOid"] = "changed-concurrently"
            payload = {
                key: val
                for key, val in self.prs[number].items()
                if not key.startswith("_")
            }
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(payload), stderr=""
            )
        if command[0] == "worktrail-pre-pr-gate":
            return subprocess.CompletedProcess(
                command,
                self.gate_exit,
                stdout="gate",
                stderr="failed" if self.gate_exit else "",
            )
        check = kwargs.pop("check", False)
        result = subprocess.run(command, check=check, **kwargs)
        if command[0] == "git" and "push" in command and result.returncode == 0:
            branch = command[-1].split("refs/heads/", 1)[-1]
            for data in self.prs.values():
                if data["headRefName"] == branch:
                    data["headRefOid"] = self._git(
                        self.bare, "rev-parse", f"refs/heads/{branch}"
                    )
                    self._git(
                        self.bare,
                        "update-ref",
                        f"refs/pull/{data['number']}/head",
                        data["headRefOid"],
                    )
                    for child in self.prs.values():
                        if child["baseRefName"] == branch:
                            child["baseRefOid"] = data["headRefOid"]
        return result

    def run_reconcile(
        self, trigger: int, entries: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return reconcile_stack.reconcile(
            self.repo, trigger, self.manifest(entries), runner=self.runner
        )


class ManifestTests(unittest.TestCase):
    def test_unknown_checks_and_mergeability_remain_pending_and_unknown(self) -> None:
        self.assertEqual(
            reconcile_stack._status_checks(
                {"statusCheckRollup": [{"status": "EXPECTED"}]}
            ),
            "pending",
        )
        self.assertEqual(reconcile_stack._mergeability({"mergeable": None}), "UNKNOWN")

    def test_rejects_missing_parent_and_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stack.json"
            path.write_text(
                json.dumps(
                    {
                        "pull_requests": [
                            {"number": 1, "parent_pr": 9, "task_paths": ["a"]}
                        ]
                    }
                )
            )
            with self.assertRaisesRegex(
                reconcile_stack.ReconcileError, "missing parent"
            ):
                reconcile_stack.load_manifest(path)
            path.write_text(
                json.dumps(
                    {
                        "pull_requests": [
                            {"number": 1, "parent_pr": 2, "task_paths": ["a"]},
                            {"number": 2, "parent_pr": 1, "task_paths": ["b"]},
                        ]
                    }
                )
            )
            with self.assertRaisesRegex(reconcile_stack.ReconcileError, "cycle"):
                reconcile_stack.load_manifest(path)

    def test_rejects_duplicate_numbers_and_unsafe_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "stack.json"
            for entries, expected in (
                (
                    [
                        {"number": 1, "task_paths": ["a"]},
                        {"number": 1, "task_paths": ["b"]},
                    ],
                    "duplicate",
                ),
                ([{"number": 1, "task_paths": ["../secret"]}], "safe"),
            ):
                path.write_text(json.dumps({"pull_requests": entries}))
                with self.assertRaisesRegex(reconcile_stack.ReconcileError, expected):
                    reconcile_stack.load_manifest(path)

    def test_rejects_manifest_nodes_disconnected_from_trigger(self) -> None:
        nodes = {
            1: reconcile_stack.StackPR(1, None, ("a",)),
            2: reconcile_stack.StackPR(2, 1, ("b",)),
            3: reconcile_stack.StackPR(3, None, ("c",)),
        }
        with self.assertRaisesRegex(reconcile_stack.ReconcileError, "disconnected"):
            reconcile_stack._stack_order(nodes, [1, 2, 3], 1)


class ReconcileTests(StackFixture):
    def test_refreshes_retargeted_multilevel_stack_in_parent_order(self) -> None:
        self.add_pr(10, "parent", file="inside.txt", content="parent\n")
        parent_oid = self.prs[10]["headRefOid"]
        self._git(self.repo, "fetch", "origin", "parent")
        self.add_pr(
            11,
            "child",
            base="parent",
            file="child.txt",
            content="child\n",
            parent=10,
            start="origin/parent",
        )
        self._git(self.repo, "fetch", "origin", "child")
        self.add_pr(
            12,
            "grandchild",
            base="child",
            file="grandchild.txt",
            content="grandchild\n",
            parent=11,
            start="origin/child",
        )
        self._git(self.repo, "checkout", "-q", "parent")
        (self.repo / "parent-later.txt").write_text(
            "later parent commit\n", encoding="utf-8"
        )
        parent_oid = self._commit(self.repo, "later parent update")
        self._git(self.repo, "push", "-q", "origin", "parent")
        self.prs[10]["headRefOid"] = parent_oid
        self.prs[11]["baseRefOid"] = parent_oid
        self._git(self.repo, "checkout", "-q", "main")
        result = self.run_reconcile(
            10,
            [
                {"number": 10, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 11, "parent_pr": 10, "task_paths": ["child.txt"]},
                {"number": 12, "parent_pr": 11, "task_paths": ["grandchild.txt"]},
            ],
        )
        self.assertEqual([item["number"] for item in result["pull_requests"]], [11, 12])
        self.assertEqual(
            [item["outcome"] for item in result["pull_requests"]],
            ["refreshed", "refreshed"],
        )
        self.assertTrue(
            all(item["checks"] == "pending" for item in result["pull_requests"])
        )
        self.assertTrue(
            all(item["mergeability"] == "UNKNOWN" for item in result["pull_requests"])
        )
        child_head = self.prs[11]["headRefOid"]
        self.assertEqual(
            self._git(self.repo, "show", "-s", "--format=%P", child_head).split()[1],
            parent_oid,
        )

    def test_closed_intermediate_is_skipped_but_child_is_inspected(self) -> None:
        self.add_pr(19, "root")
        self.add_pr(20, "closed-parent", parent=19)
        self.add_pr(22, "merged-parent", base="main", parent=20)
        self.add_pr(21, "child", base="main", parent=22)
        self.prs[20]["state"] = "CLOSED"
        self.prs[22]["state"] = "MERGED"
        result = self.run_reconcile(
            19,
            [
                {"number": 19, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 20, "parent_pr": 19, "task_paths": ["inside.txt"]},
                {"number": 22, "parent_pr": 20, "task_paths": ["inside.txt"]},
                {"number": 21, "parent_pr": 22, "task_paths": ["inside.txt"]},
            ],
        )
        self.assertEqual(result["pull_requests"][0]["outcome"], "skipped")
        self.assertEqual(result["pull_requests"][1]["outcome"], "skipped")
        self.assertEqual(result["pull_requests"][2]["outcome"], "already_current")
        self.assertTrue(
            any(
                call[:3] == ["gh", "pr", "view"] and call[3] == "21"
                for call in self.calls
            )
        )

    def test_scope_violation_and_conflict_do_not_push(self) -> None:
        self.add_pr(29, "parent")
        self.add_pr(30, "out-of-scope", file="outside.txt", content="bad\n", parent=29)
        self.add_pr(31, "blocked-child", parent=30)
        self.add_pr(
            32, "independent", file="independent.txt", content="ok\n", parent=29
        )
        result = self.run_reconcile(
            29,
            [
                {"number": 29, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 30, "parent_pr": 29, "task_paths": ["inside.txt"]},
                {"number": 31, "parent_pr": 30, "task_paths": ["inside.txt"]},
                {"number": 32, "parent_pr": 29, "task_paths": ["independent.txt"]},
            ],
        )
        outcomes = {item["number"]: item for item in result["pull_requests"]}
        self.assertEqual(outcomes[30]["outcome"], "failed")
        self.assertIn("outside task_paths", outcomes[30]["reason"])
        self.assertEqual(outcomes[31]["outcome"], "blocked")
        self.assertEqual(outcomes[32]["outcome"], "already_current")

    def test_conflicting_base_merge_is_not_published(self) -> None:
        self.add_pr(58, "parent", content="parent version\n")
        self.add_pr(59, "child", base="parent", parent=58, start="origin/parent")
        self._git(self.repo, "checkout", "-q", "parent")
        (self.repo / "inside.txt").write_text("new parent content\n", encoding="utf-8")
        new_base = self._commit(self.repo, "parent conflict")
        self._git(self.repo, "push", "-q", "origin", "parent")
        self.prs[58]["headRefOid"] = new_base
        self.prs[59]["baseRefOid"] = new_base
        self._git(self.repo, "checkout", "-q", "main")
        result = self.run_reconcile(
            58,
            [
                {"number": 58, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 59, "parent_pr": 58, "task_paths": ["inside.txt"]},
            ],
        )
        outcome = result["pull_requests"][0]
        self.assertEqual(outcome["outcome"], "failed")
        self.assertIn("conflicted", outcome["reason"])
        self.assertFalse(any("push" in call for call in self.calls))

    def test_preflight_failure_and_concurrent_head_drift_do_not_publish(self) -> None:
        self.add_pr(60, "parent")
        self.add_pr(
            61,
            "child",
            base="parent",
            parent=60,
            start="origin/parent",
            file="child.txt",
        )
        self.gate_exit = 1
        result = self.run_reconcile(
            60,
            [
                {"number": 60, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 61, "parent_pr": 60, "task_paths": ["child.txt"]},
            ],
        )
        self.assertIn("pre-PR gate failed", result["pull_requests"][0]["reason"])
        self.assertFalse(any("push" in call for call in self.calls))
        self.gate_exit = 0
        self.calls.clear()
        self.pr_views.clear()
        self.drift_before_publish = 61
        result = self.run_reconcile(
            60,
            [
                {"number": 60, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 61, "parent_pr": 60, "task_paths": ["child.txt"]},
            ],
        )
        self.assertIn("drifted before publish", result["pull_requests"][0]["reason"])
        self.assertFalse(any("push" in call for call in self.calls))

    def test_repeat_run_is_idempotent_and_still_gated(self) -> None:
        self.add_pr(70, "parent")
        self.add_pr(
            71,
            "child",
            base="parent",
            parent=70,
            start="origin/parent",
            file="child.txt",
        )
        self._git(self.repo, "checkout", "-q", "parent")
        (self.repo / "parent-later.txt").write_text("new base\n", encoding="utf-8")
        base_oid = self._commit(self.repo, "advance parent")
        self._git(self.repo, "push", "-q", "origin", "parent")
        self.prs[70]["headRefOid"] = base_oid
        self.prs[71]["baseRefOid"] = base_oid
        self._git(self.repo, "checkout", "-q", "main")
        entries = [
            {"number": 70, "parent_pr": None, "task_paths": ["inside.txt"]},
            {"number": 71, "parent_pr": 70, "task_paths": ["child.txt"]},
        ]
        first = self.run_reconcile(70, entries)
        self.assertEqual(first["pull_requests"][0]["outcome"], "refreshed")
        self.calls.clear()
        second = self.run_reconcile(70, entries)
        self.assertEqual(second["pull_requests"][0]["outcome"], "already_current")
        self.assertTrue(any(call[0] == "worktrail-pre-pr-gate" for call in self.calls))

    def test_dirty_existing_worktree_blocks_without_touching_it(self) -> None:
        self.add_pr(40, "parent")
        self.add_pr(41, "feature", parent=40)
        dirty = self.root / "dirty"
        self._git(self.repo, "worktree", "add", "-q", str(dirty), "feature")
        (dirty / "inside.txt").write_text("uncommitted\n", encoding="utf-8")
        result = self.run_reconcile(
            40,
            [
                {"number": 40, "parent_pr": None, "task_paths": ["inside.txt"]},
                {"number": 41, "parent_pr": 40, "task_paths": ["inside.txt"]},
            ],
        )
        self.assertEqual(result["pull_requests"][0]["outcome"], "failed")
        self.assertIn("dirty local worktree", result["pull_requests"][0]["reason"])
        self.assertEqual((dirty / "inside.txt").read_text(), "uncommitted\n")

    def test_trigger_and_manifest_repository_identity_are_checked(self) -> None:
        self.add_pr(50, "feature")
        self.prs[50]["url"] = "https://github.com/elsewhere/repo/pull/50"
        with self.assertRaisesRegex(reconcile_stack.ReconcileError, "does not belong"):
            self.run_reconcile(
                50, [{"number": 50, "parent_pr": None, "task_paths": ["inside.txt"]}]
            )


if __name__ == "__main__":
    unittest.main()
