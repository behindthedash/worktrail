"""Tests for onboarding/repo_init.py -- the worktrail-repo-init CLI."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from worktrail.onboarding import gitleaks_template, repo_init


def _tmp_repo() -> Path:
    return Path(tempfile.mkdtemp())


class SplitClaudeMdTests(unittest.TestCase):
    def test_moves_content_and_stamps_import_line(self):
        repo = _tmp_repo()
        (repo / "CLAUDE.md").write_text("# my repo\nsome real content\n")
        changed, warning = repo_init.split_claude_md(repo)
        self.assertTrue(changed)
        self.assertIsNone(warning)
        self.assertEqual((repo / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual(
            (repo / "AGENTS.md").read_text(), "# my repo\nsome real content\n"
        )

    def test_no_claude_md_creates_stub_agents_md(self):
        repo = _tmp_repo()
        changed, warning = repo_init.split_claude_md(repo)
        self.assertTrue(changed)
        self.assertIsNone(warning)
        self.assertIn(repo.name, (repo / "AGENTS.md").read_text())
        self.assertEqual((repo / "CLAUDE.md").read_text(), "@AGENTS.md\n")

    def test_already_split_is_a_noop(self):
        repo = _tmp_repo()
        (repo / "CLAUDE.md").write_text("@AGENTS.md\n")
        (repo / "AGENTS.md").write_text("# my repo\n")
        changed, warning = repo_init.split_claude_md(repo)
        self.assertFalse(changed)
        self.assertIsNone(warning)

    def test_existing_agents_md_with_unsplit_claude_md_warns_and_skips(self):
        repo = _tmp_repo()
        (repo / "CLAUDE.md").write_text("hand-authored content\n")
        (repo / "AGENTS.md").write_text("separate pre-existing content\n")
        changed, warning = repo_init.split_claude_md(repo)
        self.assertFalse(changed)
        self.assertIsNotNone(warning)
        # Neither file touched.
        self.assertEqual((repo / "CLAUDE.md").read_text(), "hand-authored content\n")
        self.assertEqual(
            (repo / "AGENTS.md").read_text(), "separate pre-existing content\n"
        )


class DiscoverCiChecksTests(unittest.TestCase):
    def test_no_workflows_dir_returns_empty(self):
        self.assertEqual(repo_init.discover_ci_checks(_tmp_repo()), [])

    def test_uses_job_name_falling_back_to_job_id(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  lint_test_build:\n"
            "    name: Lint, Test & Build\n"
            "    runs-on: ubuntu-latest\n"
            "  no_display_name:\n"
            "    runs-on: ubuntu-latest\n"
        )
        checks = repo_init.discover_ci_checks(repo)
        self.assertIn("Lint, Test & Build", checks)
        self.assertIn("no_display_name", checks)

    def test_malformed_yaml_is_skipped_not_raised(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "broken.yml").write_text("jobs: [this is not: valid: yaml\n")
        self.assertEqual(repo_init.discover_ci_checks(repo), [])


class DetectPreCommitCmdTests(unittest.TestCase):
    def test_no_workflows_dir_returns_none(self):
        self.assertIsNone(repo_init.detect_pre_commit_cmd(_tmp_repo()))

    def test_ruff_only_workflow_seeds_ruff_command(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  lint:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: ruff check .\n"
        )
        self.assertEqual(
            repo_init.detect_pre_commit_cmd(repo), "ruff check . --fix && ruff format ."
        )

    def test_ruff_plus_prettier_joins_with_and(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  lint:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: ruff check .\n"
            "      - run: npx prettier --check .\n"
        )
        self.assertEqual(
            repo_init.detect_pre_commit_cmd(repo),
            "ruff check . --fix && ruff format . && npx prettier --write .",
        )

    def test_no_lint_step_returns_none(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: pytest\n"
        )
        self.assertIsNone(repo_init.detect_pre_commit_cmd(repo))


class BuildRulesetTests(unittest.TestCase):
    def test_two_branch_dev_has_no_linear_history_and_squash(self):
        rs = repo_init.build_ruleset_for_branch("dev", "2")
        self.assertEqual(rs["name"], "protect-dev")
        self.assertEqual(rs["conditions"]["ref_name"]["include"], ["refs/heads/dev"])
        types = [r["type"] for r in rs["rules"]]
        self.assertNotIn("required_linear_history", types)
        pr_rule = next(r for r in rs["rules"] if r["type"] == "pull_request")
        self.assertEqual(pr_rule["parameters"]["allowed_merge_methods"], ["squash"])
        self.assertTrue(pr_rule["parameters"]["required_review_thread_resolution"])

    def test_three_branch_dev_has_linear_history(self):
        rs = repo_init.build_ruleset_for_branch("dev", "3")
        types = [r["type"] for r in rs["rules"]]
        self.assertIn("required_linear_history", types)

    def test_stg_and_prd_use_merge_and_no_linear_history(self):
        for branch in ("stg", "prd"):
            rs = repo_init.build_ruleset_for_branch(branch, "3")
            pr_rule = next(r for r in rs["rules"] if r["type"] == "pull_request")
            self.assertEqual(pr_rule["parameters"]["allowed_merge_methods"], ["merge"])
            types = [r["type"] for r in rs["rules"]]
            self.assertNotIn("required_linear_history", types)

    def test_no_required_status_checks_rule_when_checks_empty(self):
        rs = repo_init.build_ruleset("protect-dev", "dev", ["squash"], [])
        types = [r["type"] for r in rs["rules"]]
        self.assertNotIn("required_status_checks", types)

    def test_required_status_checks_rule_present_when_checks_given(self):
        rs = repo_init.build_ruleset(
            "protect-dev", "dev", ["squash"], ["Lint, Test & Build"]
        )
        check_rule = next(
            r for r in rs["rules"] if r["type"] == "required_status_checks"
        )
        self.assertEqual(
            check_rule["parameters"]["required_status_checks"],
            [{"context": "Lint, Test & Build"}],
        )

    def test_unknown_branch_raises(self):
        with self.assertRaises(ValueError):
            repo_init.build_ruleset_for_branch("staging", "2")

    def test_main_model_protects_main_with_squash_and_linear_history(self):
        rs = repo_init.build_ruleset_for_branch("main", "main")
        self.assertEqual(rs["name"], "protect-main")
        self.assertEqual(rs["conditions"]["ref_name"]["include"], ["refs/heads/main"])
        pr_rule = next(r for r in rs["rules"] if r["type"] == "pull_request")
        self.assertEqual(pr_rule["parameters"]["allowed_merge_methods"], ["squash"])
        types = [r["type"] for r in rs["rules"]]
        self.assertIn("required_linear_history", types)


class BuildGitleaksWorkflowTests(unittest.TestCase):
    """A leaked secret must block merge, so `gitleaks-pr-diff` is a REQUIRED
    check -- which constrains its shape: a required check that a docs-only
    diff skips never reports a status and deadlocks the merge."""

    def setUp(self):
        self.text = repo_init.build_gitleaks_workflow(["dev", "prd"])
        self.doc = yaml.safe_load(self.text)

    def test_is_valid_yaml_with_both_jobs(self):
        self.assertEqual(self.doc["name"], "CI: Secrets Scanning (gitleaks)")
        self.assertEqual(
            sorted(self.doc["jobs"]), ["gitleaks-full-history", "gitleaks-pr-diff"]
        )

    def test_the_job_name_is_the_required_check_context(self):
        self.assertIn(repo_init.GITLEAKS_PR_DIFF_JOB_NAME, self.doc["jobs"])
        self.assertIn(
            repo_init.GITLEAKS_PR_DIFF_JOB_NAME, repo_init.REQUIRED_CHECK_JOB_NAMES
        )

    def test_pr_job_has_no_paths_filter_and_no_change_gate(self):
        # PyYAML's SafeLoader resolves the bare `on:` GHA trigger key to True.
        pull_request = self.doc[True]["pull_request"]
        self.assertNotIn("paths", pull_request)
        self.assertNotIn("paths-ignore", pull_request)
        self.assertNotIn("needs", self.doc["jobs"]["gitleaks-pr-diff"])

    def test_pr_job_targets_the_repos_own_branch_model(self):
        self.assertEqual(self.doc[True]["pull_request"]["branches"], ["dev", "prd"])
        main_only = yaml.safe_load(repo_init.build_gitleaks_workflow(["main"]))
        self.assertEqual(main_only[True]["pull_request"]["branches"], ["main"])

    def test_full_history_job_is_workflow_dispatch_only(self):
        self.assertIn("workflow_dispatch", self.doc[True])
        self.assertEqual(
            self.doc["jobs"]["gitleaks-full-history"]["if"],
            "github.event_name == 'workflow_dispatch'",
        )
        self.assertEqual(
            self.doc["jobs"]["gitleaks-pr-diff"]["if"],
            "github.event_name == 'pull_request'",
        )

    def test_pr_job_scans_only_the_prs_own_commits_with_full_depth(self):
        steps = self.doc["jobs"]["gitleaks-pr-diff"]["steps"]
        checkout = next(
            s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")
        )
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        scan = next(s for s in steps if s.get("name") == "Scan PR diff")
        self.assertIn("--log-opts=", scan["run"])
        self.assertIn("pull_request.base.sha", scan["run"])
        self.assertIn("pull_request.head.sha", scan["run"])

    def test_signal_integrity_step_is_not_continue_on_error(self):
        """gitleaks reports "no leaks found" identically for a clean scan and
        for a scan that covered zero commits."""
        for job in ("gitleaks-pr-diff", "gitleaks-full-history"):
            step = next(
                s
                for s in self.doc["jobs"][job]["steps"]
                if str(s.get("name", "")).startswith("Assert gitleaks signal integrity")
            )
            self.assertNotIn("continue-on-error", step)
            self.assertIn(repo_init.GITLEAKS_SCRIPT_RELPATH, step["run"])
            self.assertIn("--min-commits 1", step["run"])

    def test_vendored_script_matches_the_source_of_truth(self):
        """There is no automated sync from this repo's own copy, so the only
        thing keeping the two from drifting is this assertion."""
        source = (
            Path(repo_init.__file__).resolve().parents[3]
            / repo_init.GITLEAKS_SCRIPT_RELPATH
        )
        self.assertTrue(source.is_file(), f"source of truth missing at {source}")
        self.assertEqual(
            gitleaks_template.CHECK_GITLEAKS_SIGNAL_INTEGRITY_PY, source.read_text()
        )


class DefaultPolicySeedTests(unittest.TestCase):
    """A commented-out default leaves the auto-merge workflow this same run
    scaffolds inert (~/rules/CLAUDE.repo.md section 3)."""

    def test_seeds_the_fleet_automerge_default(self):
        policy = yaml.safe_load(repo_init.default_policy_yaml("some-repo"))
        self.assertEqual(policy["automerge"], {"enabled": True, "max_risk": "medium"})

    def test_seed_composes_with_the_other_optional_keys(self):
        policy = yaml.safe_load(
            repo_init.default_policy_yaml(
                "some-repo", enable_aspens=True, pre_commit_cmd="ruff format ."
            )
        )
        self.assertEqual(policy["automerge"], {"enabled": True, "max_risk": "medium"})
        self.assertEqual(policy["add_ons"], {"aspens": {}})
        self.assertEqual(policy["pre_commit_cmd"], "ruff format .")

    def test_the_seeded_value_is_what_policy_resolves(self):
        """Seeding a value policy.py would reject or clamp would be worse than
        seeding nothing: run it through the real loader and gate."""
        from worktrail.router import policy as policy_mod

        repo = Path(tempfile.mkdtemp(prefix="policy-seed-"))
        (repo / ".worktrail").mkdir()
        (repo / ".worktrail" / "policy.yaml").write_text(
            repo_init.default_policy_yaml("some-repo"), encoding="utf-8"
        )
        loaded = policy_mod.load_policy(repo)
        self.assertEqual(loaded["automerge"]["max_risk"], "medium")
        ok, _reason = policy_mod.automerge_eligible(loaded, "medium", [], "dev")
        self.assertTrue(ok)
        blocked, _reason = policy_mod.automerge_eligible(loaded, "high", [], "dev")
        self.assertFalse(blocked)


class BuildAutomergeWorkflowTests(unittest.TestCase):
    def test_is_valid_yaml_with_expected_shape(self):
        doc = yaml.safe_load(repo_init.build_automerge_workflow())
        self.assertEqual(doc["name"], "CI: Auto-merge on open")
        self.assertIn("auto-merge", doc["jobs"])
        # PyYAML's SafeLoader resolves the bare `on:` GHA trigger key to the
        # boolean True (YAML 1.1), not the string "on" -- a well-known gotcha.
        self.assertIn("pull_request", doc[True])

    def test_gates_on_risk_labels_not_bare_arm(self):
        text = repo_init.build_automerge_workflow()
        self.assertIn("go:risk-(low|medium)", text)
        self.assertIn("go:no-automerge", text)

    def test_picks_squash_for_dev_merge_otherwise(self):
        text = repo_init.build_automerge_workflow()
        self.assertIn("dev) gh pr merge --auto --squash", text)
        self.assertIn("prd) gh pr merge --auto --merge", text)

    def test_arm_step_merge_method_matches_the_rulesets(self):
        """The generated workflow must never arm a merge method the branch's
        own ruleset forbids -- arming one simply never arms at all.

        Regression for brief 20260918-213220 member 1: `--branch-model main`
        wrote a squash-only protect-main.json but rendered an arm step that
        ran `gh pr merge --auto --merge` for every base except `dev`, so
        auto-merge could never arm on a trunk repo (worked around by hand in
        aspens PR #18).
        """
        text = repo_init.build_automerge_workflow()
        for model in ("2", "3", "main"):
            for branch in repo_init.branches_for_model(model):
                rs = repo_init.build_ruleset_for_branch(branch, model)
                pr_rule = next(r for r in rs["rules"] if r["type"] == "pull_request")
                allowed = pr_rule["parameters"]["allowed_merge_methods"]
                armed = repo_init.merge_method_for_branch(branch)
                self.assertIn(
                    armed,
                    allowed,
                    f"{model}/{branch}: workflow arms --{armed} but the ruleset "
                    f"allows only {allowed}",
                )
                self.assertIn(
                    f"{branch}) gh pr merge --auto --{armed}",
                    text,
                    f"{model}/{branch}: no arm case rendered for this base",
                )

    def test_main_model_arms_squash_not_merge(self):
        text = repo_init.build_automerge_workflow()
        self.assertIn("main) gh pr merge --auto --squash", text)
        self.assertNotIn("main) gh pr merge --auto --merge", text)
        self.assertIn("--auto --merge", text)


class BuildRulesetsDriftGuardWorkflowTests(unittest.TestCase):
    def test_two_branch_model_produces_expected_branches_list(self):
        text = repo_init.build_rulesets_drift_guard_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        self.assertEqual(doc[True]["pull_request"]["branches"], ["dev", "prd"])
        self.assertEqual(doc[True]["push"]["branches"], ["dev", "prd"])

    def test_three_branch_model_produces_expected_branches_list(self):
        text = repo_init.build_rulesets_drift_guard_workflow(["dev", "stg", "prd"])
        doc = yaml.safe_load(text)
        self.assertEqual(doc[True]["pull_request"]["branches"], ["dev", "stg", "prd"])
        self.assertEqual(doc[True]["push"]["branches"], ["dev", "stg", "prd"])

    def test_job_display_name_matches_workflow_title_and_doctrine(self):
        text = repo_init.build_rulesets_drift_guard_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        self.assertEqual(doc["name"], "CI: Rulesets Drift Guard")
        self.assertEqual(doc["jobs"]["rulesets-check"]["name"], "Rulesets drift guard")

    def test_has_app_token_step_and_no_secrets_github_token_for_rulesets_api(self):
        text = repo_init.build_rulesets_drift_guard_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        steps = doc["jobs"]["rulesets-check"]["steps"]
        app_token_step = next(s for s in steps if s.get("id") == "app-token")
        self.assertEqual(app_token_step["uses"], "actions/create-github-app-token@v3")
        rulesets_steps = [
            s for s in steps if "run" in s and "rulesets_sync.py" in s["run"]
        ]
        self.assertTrue(rulesets_steps)
        for step in rulesets_steps:
            self.assertNotIn("secrets.GITHUB_TOKEN", str(step))

    def test_credential_guard_if_conditions_present(self):
        text = repo_init.build_rulesets_drift_guard_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        steps = doc["jobs"]["rulesets-check"]["steps"]

        app_token_step = next(s for s in steps if s.get("id") == "app-token")
        self.assertEqual(
            app_token_step["if"],
            "${{ env.RULESETS_APP_ID != '' && env.RULESETS_APP_PRIVATE_KEY != '' }}",
        )

        check_step = next(
            s
            for s in steps
            if s.get("name") == "Check committed rulesets against live GitHub rulesets"
        )
        self.assertEqual(
            check_step["if"],
            "${{ github.event_name != 'push' && steps.app-token.outputs.token != '' }}",
        )

        apply_step = next(
            s
            for s in steps
            if s.get("name") == "Apply committed rulesets to live GitHub rulesets"
        )
        self.assertEqual(
            apply_step["if"],
            "${{ github.event_name == 'push' && steps.app-token.outputs.token != '' }}",
        )


class BuildDependabotManifestCheckWorkflowTests(unittest.TestCase):
    def test_two_branch_model_produces_expected_branches_list(self):
        text = repo_init.build_dependabot_manifest_check_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        self.assertEqual(doc[True]["pull_request"]["branches"], ["dev", "prd"])

    def test_three_branch_model_produces_expected_branches_list(self):
        text = repo_init.build_dependabot_manifest_check_workflow(["dev", "stg", "prd"])
        doc = yaml.safe_load(text)
        self.assertEqual(doc[True]["pull_request"]["branches"], ["dev", "stg", "prd"])

    def test_pull_request_trigger_has_no_paths_filter(self):
        text = repo_init.build_dependabot_manifest_check_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        pull_request = doc[True]["pull_request"]
        self.assertNotIn("paths", pull_request)
        self.assertNotIn("paths-ignore", pull_request)

    def test_no_step_references_secrets_or_vars(self):
        text = repo_init.build_dependabot_manifest_check_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        for job in doc["jobs"].values():
            for step in job["steps"]:
                self.assertNotIn("secrets.", str(step))
                self.assertNotIn("vars.", str(step))

    def test_a_step_runs_the_vendored_script_path(self):
        text = repo_init.build_dependabot_manifest_check_workflow(["dev", "prd"])
        doc = yaml.safe_load(text)
        steps = doc["jobs"]["dependabot-manifest-check"]["steps"]
        script_steps = [
            s
            for s in steps
            if "run" in s and repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH in s["run"]
        ]
        self.assertTrue(script_steps)


class RulesetStructuralViewTests(unittest.TestCase):
    def test_strips_required_status_checks_rule_entirely(self):
        with_checks = repo_init.build_ruleset_for_branch("dev", "2", "some-check")
        without_checks = repo_init.build_ruleset_for_branch("dev", "2")
        self.assertEqual(
            repo_init._ruleset_structural_view(with_checks),
            repo_init._ruleset_structural_view(without_checks),
        )

    def test_structural_change_still_detected(self):
        two_branch = repo_init.build_ruleset_for_branch("dev", "2")
        three_branch = repo_init.build_ruleset_for_branch("dev", "3")
        self.assertNotEqual(
            repo_init._ruleset_structural_view(two_branch),
            repo_init._ruleset_structural_view(three_branch),
        )


class ComputeDriftTests(unittest.TestCase):
    def _state(self, repo: Path, **overrides):
        state = repo_init.detect_state(repo)
        state.update(overrides)
        return state

    def test_no_drift_when_files_match_current_templates(self):
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        for branch in ("dev", "prd"):
            ruleset = repo_init.build_ruleset_for_branch(branch, "2")
            (rulesets_dir / f"protect-{branch}.json").write_text(
                json.dumps(ruleset) + "\n"
            )
        automerge_path = repo / repo_init.AUTOMERGE_WORKFLOW_RELPATH
        automerge_path.parent.mkdir(parents=True, exist_ok=True)
        automerge_path.write_text(repo_init.build_automerge_workflow())
        state = self._state(repo)
        drift = repo_init.compute_drift(repo, state, ["dev", "prd"], "2")
        self.assertEqual(drift, [])

    def test_ruleset_structural_drift_detected_but_extra_required_check_is_not(self):
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        # Operator-grown required_status_checks: not drift on its own.
        ruleset = repo_init.build_ruleset_for_branch("dev", "2", "some-other-check")
        (rulesets_dir / "protect-dev.json").write_text(json.dumps(ruleset) + "\n")
        state = self._state(repo)
        self.assertEqual(repo_init.compute_drift(repo, state, ["dev"], "2"), [])

        # Now introduce a genuine structural change (branch_model "3" adds
        # required_linear_history to dev) and confirm it IS flagged.
        ruleset3 = repo_init.build_ruleset_for_branch("dev", "3", "some-other-check")
        (rulesets_dir / "protect-dev.json").write_text(json.dumps(ruleset3) + "\n")
        drift = repo_init.compute_drift(repo, state, ["dev"], "2")
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0]["path"], ".github/rulesets/protect-dev.json")
        self.assertIn(
            "required_status_checks is intentionally excluded", drift[0]["detail"]
        )

    def test_automerge_workflow_content_drift_detected(self):
        repo = _tmp_repo()
        automerge_path = repo / repo_init.AUTOMERGE_WORKFLOW_RELPATH
        automerge_path.parent.mkdir(parents=True, exist_ok=True)
        automerge_path.write_text("name: stale hand-edited workflow\n")
        state = self._state(repo, automerge_workflow_exists=True)
        drift = repo_init.compute_drift(repo, state, ["dev", "prd"], "2")
        paths = [d["path"] for d in drift]
        self.assertIn(repo_init.AUTOMERGE_WORKFLOW_RELPATH, paths)

    def test_openspec_validate_workflow_content_drift_detected(self):
        repo = _tmp_repo()
        wf_path = repo / repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text("name: stale\n")
        state = self._state(repo, openspec_validate_workflow_exists=True)
        drift = repo_init.compute_drift(repo, state, ["dev", "prd"], "2")
        paths = [d["path"] for d in drift]
        self.assertIn(repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, paths)

    def test_policy_yaml_and_agents_md_never_flagged_as_drift(self):
        repo = _tmp_repo()
        (repo / ".worktrail").mkdir(parents=True)
        (repo / ".worktrail" / "policy.yaml").write_text("pre_pr_cmd: pytest -q\n")
        (repo / "AGENTS.md").write_text("# hand-authored content\n")
        state = self._state(repo)
        drift = repo_init.compute_drift(repo, state, ["dev", "prd"], "2")
        paths = [d["path"] for d in drift]
        self.assertNotIn(".worktrail/policy.yaml", paths)
        self.assertNotIn("AGENTS.md", paths)


def _fake_init_openspec(repo: Path):
    """Mirrors repo_init.init_openspec's file-existence idempotency without
    actually shelling out to npx."""
    marker = repo / "openspec" / "config.yaml"
    if marker.is_file():
        return False, None
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("schema: spec-driven\n")
    return True, None


class ProposeTests(unittest.TestCase):
    def _run_propose(self, repo: Path, **overrides):
        args = mock.Mock(
            repo=str(repo),
            branch_model="2",
            check=False,
            with_aspens=False,
            with_gitnexus=False,
            as_json=True,
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        with (
            mock.patch.object(
                repo_init, "init_openspec", side_effect=_fake_init_openspec
            ),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_propose(args)
        return rc, json.loads(printed.call_args[0][0])

    def test_fresh_repo_writes_everything(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertIn("AGENTS.md", result["written"])
        self.assertIn("CLAUDE.md", result["written"])
        self.assertIn(".github/rulesets/protect-dev.json", result["written"])
        self.assertIn(".github/rulesets/protect-prd.json", result["written"])
        self.assertIn(".worktrail/policy.yaml", result["written"])
        self.assertIn(".github/workflows/worktrail-auto-merge.yml", result["written"])
        self.assertTrue((repo / ".github" / "rulesets" / "protect-dev.json").is_file())
        self.assertTrue((repo / ".worktrail" / "policy.yaml").is_file())
        self.assertTrue(
            (repo / ".github" / "workflows" / "worktrail-auto-merge.yml").is_file()
        )
        # This run itself configured required_status_checks (openspec-validate), so the
        # ungated-automerge warning must not fire -- it would be false.
        self.assertFalse(any("nothing else to gate" in w for w in result["warnings"]))

    def test_propose_writes_routing_yaml_when_absent(self):
        from worktrail.router.routing_cli import STARTER_ROUTING_YAML

        repo = _tmp_repo()
        routing_path = Path(tempfile.mkdtemp()) / "routing.yaml"
        self.assertFalse(routing_path.exists())
        with mock.patch.dict(
            "os.environ", {"WORKTRAIL_ROUTING_FILE": str(routing_path)}
        ):
            rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        written_routing = next(
            w for w in result["written"] if w.startswith("routing.yaml")
        )
        self.assertIn("worktrail-routing --init", written_routing)
        self.assertIn("worktrail-routing --check", written_routing)
        self.assertTrue(routing_path.is_file())
        self.assertEqual(routing_path.read_text(), STARTER_ROUTING_YAML)

    def test_propose_leaves_existing_routing_yaml_alone(self):
        repo = _tmp_repo()
        routing_path = Path(tempfile.mkdtemp()) / "routing.yaml"
        routing_path.write_text("agents:\n  claude:\n    default_model: hand-edited\n")
        with mock.patch.dict(
            "os.environ", {"WORKTRAIL_ROUTING_FILE": str(routing_path)}
        ):
            rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertFalse(any(w.startswith("routing.yaml") for w in result["written"]))
        self.assertTrue(
            any(
                "routing.yaml" in s and "already exists" in s for s in result["skipped"]
            )
        )
        self.assertEqual(
            routing_path.read_text(),
            "agents:\n  claude:\n    default_model: hand-edited\n",
        )

    def test_fresh_repo_writes_openspec_validate_workflow_and_gates_rulesets(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertIn(repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, result["written"])
        workflow_path = repo / repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH
        self.assertTrue(workflow_path.is_file())
        self.assertEqual(
            workflow_path.read_text(), repo_init.build_openspec_validate_workflow()
        )
        for branch_file in ("protect-dev.json", "protect-prd.json"):
            ruleset = json.loads(
                (repo / ".github" / "rulesets" / branch_file).read_text()
            )
            rsc_rule = next(
                r for r in ruleset["rules"] if r["type"] == "required_status_checks"
            )
            self.assertEqual(
                rsc_rule["parameters"]["required_status_checks"],
                [
                    {"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME},
                    {"context": repo_init.GITLEAKS_PR_DIFF_JOB_NAME},
                ],
            )

    def test_rerun_after_workflow_written_is_noop_on_workflow_and_required_checks(self):
        # Task 5.3: once the openspec-validate workflow exists from a prior
        # propose run, a second propose run must not touch the workflow file
        # or required_status_checks -- gating is keyed on
        # OPENSPEC_VALIDATE_WORKFLOW_RELPATH's presence, not on
        # openspec_initialized or on any other state. The hand-authored
        # variant is covered by
        # test_hand_authored_workflow_and_ruleset_missing_check_is_full_noop
        # below.
        repo = _tmp_repo()
        self._run_propose(repo)
        workflow_path = repo / repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH
        dev_ruleset_path = repo / ".github" / "rulesets" / "protect-dev.json"
        prd_ruleset_path = repo / ".github" / "rulesets" / "protect-prd.json"
        workflow_before = workflow_path.read_text()
        dev_ruleset_before = dev_ruleset_path.read_text()
        prd_ruleset_before = prd_ruleset_path.read_text()

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertNotIn(
            repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, result["written"]
        )
        self.assertTrue(
            any(
                repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH in s
                for s in result["skipped"]
            )
        )
        self.assertFalse(any("patched" in s for s in result["written"]))
        self.assertEqual(workflow_path.read_text(), workflow_before)
        self.assertEqual(dev_ruleset_path.read_text(), dev_ruleset_before)
        self.assertEqual(prd_ruleset_path.read_text(), prd_ruleset_before)

    def test_hand_authored_workflow_and_ruleset_missing_check_is_full_noop(self):
        # Task 5.3, "workflow already present, not newly written": unlike the
        # rerun-after-propose case above, this ruleset does NOT already
        # contain the check, so this pins the newly-written-this-run gate
        # itself -- patch_ruleset_required_check's already-present
        # short-circuit (task 3.2) cannot account for a no-op here.
        repo = _tmp_repo()
        workflow_path = repo / repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH
        workflow_path.parent.mkdir(parents=True)
        hand_authored_workflow = "# hand-authored, not the generated workflow\n"
        workflow_path.write_text(hand_authored_workflow)
        # Every gate workflow has to be present for this to be a full no-op:
        # a gate this run DOES write legitimately earns its ruleset entry.
        (repo / repo_init.GITLEAKS_WORKFLOW_RELPATH).write_text(hand_authored_workflow)

        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        dev_ruleset = repo_init.build_ruleset_for_branch("dev", "2")
        prd_ruleset = repo_init.build_ruleset_for_branch("prd", "2")
        (rulesets_dir / "protect-dev.json").write_text(
            json.dumps(dev_ruleset, indent=2) + "\n"
        )
        (rulesets_dir / "protect-prd.json").write_text(
            json.dumps(prd_ruleset, indent=2) + "\n"
        )
        dev_ruleset_before = (rulesets_dir / "protect-dev.json").read_text()
        prd_ruleset_before = (rulesets_dir / "protect-prd.json").read_text()

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertNotIn(
            repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, result["written"]
        )
        self.assertFalse(any("patched" in s for s in result["written"]))
        self.assertEqual(workflow_path.read_text(), hand_authored_workflow)
        self.assertEqual(
            (rulesets_dir / "protect-dev.json").read_text(), dev_ruleset_before
        )
        self.assertEqual(
            (rulesets_dir / "protect-prd.json").read_text(), prd_ruleset_before
        )

    def test_only_the_newly_written_gate_workflow_is_required(self):
        """Spec scenario "Only one workflow is new": `gitleaks.yml` is already
        there, `worktrail-openspec-validate.yml` is written this run, so only
        the latter's job name is added."""
        repo = _tmp_repo()
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / repo_init.GITLEAKS_WORKFLOW_RELPATH).write_text("# hand-authored\n")

        rc, _result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        for branch_file in ("protect-dev.json", "protect-prd.json"):
            ruleset = json.loads(
                (repo / ".github" / "rulesets" / branch_file).read_text()
            )
            rsc_rule = next(
                r for r in ruleset["rules"] if r["type"] == "required_status_checks"
            )
            self.assertEqual(
                rsc_rule["parameters"]["required_status_checks"],
                [{"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME}],
            )

    def test_fresh_repo_writes_the_gitleaks_workflow_and_vendored_script(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertIn(repo_init.GITLEAKS_WORKFLOW_RELPATH, result["written"])
        self.assertIn(repo_init.GITLEAKS_SCRIPT_RELPATH, result["written"])
        self.assertEqual(
            (repo / repo_init.GITLEAKS_WORKFLOW_RELPATH).read_text(),
            repo_init.build_gitleaks_workflow(["dev", "prd"]),
        )
        self.assertEqual(
            (repo / repo_init.GITLEAKS_SCRIPT_RELPATH).read_text(),
            gitleaks_template.CHECK_GITLEAKS_SIGNAL_INTEGRITY_PY,
        )

    def test_existing_gitleaks_workflow_and_script_are_skipped(self):
        repo = _tmp_repo()
        (repo / ".github" / "workflows").mkdir(parents=True)
        (repo / repo_init.GITLEAKS_WORKFLOW_RELPATH).write_text("# mine\n")
        (repo / "scripts" / "ci").mkdir(parents=True)
        (repo / repo_init.GITLEAKS_SCRIPT_RELPATH).write_text("# mine\n")

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertNotIn(repo_init.GITLEAKS_WORKFLOW_RELPATH, result["written"])
        self.assertNotIn(repo_init.GITLEAKS_SCRIPT_RELPATH, result["written"])
        self.assertEqual(
            (repo / repo_init.GITLEAKS_WORKFLOW_RELPATH).read_text(), "# mine\n"
        )
        self.assertEqual(
            (repo / repo_init.GITLEAKS_SCRIPT_RELPATH).read_text(), "# mine\n"
        )

    def test_already_onboarded_repo_patches_existing_rulesets_without_altering_other_rules(
        self,
    ):
        repo = _tmp_repo()
        (repo / "openspec").mkdir()
        (repo / "openspec" / "config.yaml").write_text("schema: spec-driven\n")
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        original_rulesets = {}

        # protect-dev.json: hand-customized -- non-empty bypass_actors, a
        # non-default enforcement, and an extra rule type -- so that a
        # wholesale-regenerate implementation (which would discard all of
        # this and re-emit exactly what build_ruleset_for_branch produces)
        # is distinguishable from a genuine in-place patch. No existing
        # required_status_checks entries here, so this file also exercises
        # the create-the-rule branch of patch_ruleset_required_check.
        dev_ruleset = repo_init.build_ruleset_for_branch("dev", "2")
        dev_ruleset["bypass_actors"] = [
            {"actor_id": 1, "actor_type": "Team", "bypass_mode": "always"}
        ]
        dev_ruleset["enforcement"] = "evaluate"
        dev_ruleset["rules"].append({"type": "creation"})
        original_rulesets["protect-dev.json"] = dev_ruleset
        (rulesets_dir / "protect-dev.json").write_text(
            json.dumps(dev_ruleset, indent=2) + "\n"
        )

        # protect-prd.json: already has an unrelated required_status_checks
        # entry, so this file exercises the append-onto-an-existing-list
        # branch of patch_ruleset_required_check (task 5.4 covers the
        # already-contains-this-job-name no-op, not this append case).
        prd_ruleset = repo_init.build_ruleset(
            "protect-prd", "prd", ["merge"], ["Lint, Test & Build"]
        )
        original_rulesets["protect-prd.json"] = prd_ruleset
        (rulesets_dir / "protect-prd.json").write_text(
            json.dumps(prd_ruleset, indent=2) + "\n"
        )

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        # The workflow was absent, so this run writes it.
        self.assertIn(repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, result["written"])
        self.assertTrue((repo / repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH).is_file())

        for file_name, original in original_rulesets.items():
            path = rulesets_dir / file_name
            patched = json.loads(path.read_text())
            # Every rule other than required_status_checks is untouched.
            original_other_rules = [
                r for r in original["rules"] if r["type"] != "required_status_checks"
            ]
            patched_other_rules = [
                r for r in patched["rules"] if r["type"] != "required_status_checks"
            ]
            self.assertEqual(patched_other_rules, original_other_rules)
            self.assertEqual(patched["name"], original["name"])
            self.assertEqual(patched["conditions"], original["conditions"])
            self.assertEqual(patched["bypass_actors"], original["bypass_actors"])
            self.assertEqual(patched["enforcement"], original["enforcement"])
            self.assertTrue(
                any(f"{file_name} (patched" in w for w in result["written"])
            )

        # protect-dev.json had no pre-existing required_status_checks rule:
        # the new check is the sole entry.
        dev_rsc = next(
            r
            for r in json.loads((rulesets_dir / "protect-dev.json").read_text())[
                "rules"
            ]
            if r["type"] == "required_status_checks"
        )
        self.assertEqual(
            dev_rsc["parameters"]["required_status_checks"],
            [
                {"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME},
                {"context": repo_init.GITLEAKS_PR_DIFF_JOB_NAME},
            ],
        )

        # protect-prd.json had a pre-existing "Lint, Test & Build" check:
        # the new check is appended, not clobbering it.
        prd_rsc = next(
            r
            for r in json.loads((rulesets_dir / "protect-prd.json").read_text())[
                "rules"
            ]
            if r["type"] == "required_status_checks"
        )
        self.assertEqual(
            prd_rsc["parameters"]["required_status_checks"],
            [
                {"context": "Lint, Test & Build"},
                {"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME},
                {"context": repo_init.GITLEAKS_PR_DIFF_JOB_NAME},
            ],
        )

    def test_unrelated_discovered_ci_job_is_not_added_to_required_status_checks(self):
        # Task 5.5: discover_ci_checks() finding an unrelated CI job must
        # not leak it into required_status_checks -- only
        # OPENSPEC_VALIDATE_JOB_NAME is ever caller-supplied to
        # build_ruleset_for_branch (task 2.2). This exercises the
        # fresh-ruleset-generation path.
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  test:\n"
            "    name: Lint, Test & Build\n"
            "    runs-on: ubuntu-latest\n"
        )

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertIn("Lint, Test & Build", result["ci_jobs_discovered"])
        for branch_file in ("protect-dev.json", "protect-prd.json"):
            ruleset = json.loads(
                (repo / ".github" / "rulesets" / branch_file).read_text()
            )
            rsc_rule = next(
                r for r in ruleset["rules"] if r["type"] == "required_status_checks"
            )
            self.assertEqual(
                rsc_rule["parameters"]["required_status_checks"],
                [
                    {"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME},
                    {"context": repo_init.GITLEAKS_PR_DIFF_JOB_NAME},
                ],
            )

    def test_unrelated_discovered_ci_job_is_not_patched_into_existing_ruleset(self):
        # Same scenario as above, but exercising the patch-an-existing-file
        # path (task 3.1) rather than fresh generation.
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  test:\n"
            "    name: Lint, Test & Build\n"
            "    runs-on: ubuntu-latest\n"
        )

        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        dev_ruleset = repo_init.build_ruleset_for_branch("dev", "2")
        (rulesets_dir / "protect-dev.json").write_text(
            json.dumps(dev_ruleset, indent=2) + "\n"
        )

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertIn("Lint, Test & Build", result["ci_jobs_discovered"])
        patched = json.loads((rulesets_dir / "protect-dev.json").read_text())
        rsc_rule = next(
            r for r in patched["rules"] if r["type"] == "required_status_checks"
        )
        self.assertEqual(
            rsc_rule["parameters"]["required_status_checks"],
            [
                {"context": repo_init.OPENSPEC_VALIDATE_JOB_NAME},
                {"context": repo_init.GITLEAKS_PR_DIFF_JOB_NAME},
            ],
        )

    def test_preexisting_ruleset_already_containing_check_is_byte_for_byte_unchanged(
        self,
    ):
        # Task 5.4: the workflow is newly written this run, and one ruleset
        # file already exists AND already has the job's exact display name
        # in required_status_checks -- patch_ruleset_required_check's
        # already-present short-circuit (task 3.2) must leave the file
        # byte-for-byte untouched, not merely semantically equivalent.
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        dev_ruleset = repo_init.build_ruleset(
            "protect-dev",
            "dev",
            ["squash"],
            list(repo_init.REQUIRED_CHECK_JOB_NAMES),
        )
        dev_path = rulesets_dir / "protect-dev.json"
        dev_text_before = json.dumps(dev_ruleset, indent=2) + "\n"
        dev_path.write_text(dev_text_before)
        dev_mtime_before = dev_path.stat().st_mtime_ns

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        # The workflow was absent, so this run still writes it.
        self.assertIn(repo_init.OPENSPEC_VALIDATE_WORKFLOW_RELPATH, result["written"])
        # protect-dev.json is untouched: not reported as patched or written,
        # its bytes are identical, and it was never rewritten to disk.
        self.assertFalse(any("patched" in w for w in result["written"]))
        self.assertNotIn(str(dev_path.relative_to(repo)), result["written"])
        self.assertTrue(
            any(str(dev_path.relative_to(repo)) in s for s in result["skipped"])
        )
        self.assertEqual(dev_path.read_text(), dev_text_before)
        self.assertEqual(dev_path.stat().st_mtime_ns, dev_mtime_before)

    def test_three_branch_model_writes_stg_too(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo, branch_model="3")
        self.assertEqual(rc, 0)
        self.assertIn(".github/rulesets/protect-stg.json", result["written"])

    def test_main_model_writes_only_protect_main(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo, branch_model="main")
        self.assertEqual(rc, 0)
        rulesets_dir = repo / ".github" / "rulesets"
        self.assertEqual(
            sorted(f.name for f in rulesets_dir.glob("protect-*.json")),
            ["protect-main.json"],
        )
        self.assertIn(".github/rulesets/protect-main.json", result["written"])
        ruleset = json.loads((rulesets_dir / "protect-main.json").read_text())
        self.assertEqual(ruleset["name"], "protect-main")
        drift_guard = yaml.safe_load(
            (repo / repo_init.RULESETS_DRIFT_GUARD_WORKFLOW_RELPATH).read_text()
        )
        self.assertEqual(drift_guard[True]["pull_request"]["branches"], ["main"])

    def test_rerun_skips_already_written_files(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(result["written"], [])
        self.assertTrue(any("already split" in s for s in result["skipped"]))
        self.assertTrue(any("protect-dev.json" in s for s in result["skipped"]))

    def test_automerge_workflow_skipped_when_already_present(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "worktrail-auto-merge.yml").write_text("# hand-customized\n")
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(
            (wf_dir / "worktrail-auto-merge.yml").read_text(), "# hand-customized\n"
        )
        self.assertTrue(any("worktrail-auto-merge.yml" in s for s in result["skipped"]))

    def test_fresh_repo_writes_rulesets_drift_guard_workflow_and_script(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertIn(".github/workflows/rulesets_drift_guard.yml", result["written"])
        self.assertIn("scripts/ci/rulesets/rulesets_sync.py", result["written"])
        self.assertIn("scripts/ci/rulesets/requirements.txt", result["written"])
        self.assertTrue(
            (repo / ".github" / "workflows" / "rulesets_drift_guard.yml").is_file()
        )
        self.assertTrue(
            (repo / "scripts" / "ci" / "rulesets" / "rulesets_sync.py").is_file()
        )
        self.assertTrue(
            (repo / "scripts" / "ci" / "rulesets" / "requirements.txt").is_file()
        )

    def test_rerun_skips_already_present_drift_guard_workflow(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "rulesets_drift_guard.yml").write_text("# hand-customized\n")
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(
            (wf_dir / "rulesets_drift_guard.yml").read_text(), "# hand-customized\n"
        )
        self.assertTrue(any("rulesets_drift_guard.yml" in s for s in result["skipped"]))

    def test_fresh_repo_writes_dependabot_manifest_check_files(self):
        # Task 3.8: a fresh repo -- with no .github/dependabot.yml at all --
        # still gets the workflow, vendored script, and its requirements.txt
        # (the check itself is what decides what to do about an absent
        # config at run time, not `propose`).
        repo = _tmp_repo()
        self.assertFalse((repo / ".github" / "dependabot.yml").exists())

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertIn(repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH, result["written"])
        self.assertIn(repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH, result["written"])
        self.assertIn(
            repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH, result["written"]
        )

        workflow_path = repo / repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH
        script_path = repo / repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH
        requirements_path = repo / repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH
        self.assertTrue(workflow_path.is_file())
        self.assertTrue(script_path.is_file())
        self.assertTrue(requirements_path.is_file())
        self.assertEqual(
            workflow_path.read_text(),
            repo_init.build_dependabot_manifest_check_workflow(["dev", "prd"]),
        )
        self.assertEqual(
            script_path.read_text(), repo_init.DEPENDABOT_MANIFEST_CHECK_PY
        )
        self.assertEqual(
            requirements_path.read_text(),
            repo_init.DEPENDABOT_MANIFEST_CHECK_REQUIREMENTS_TXT,
        )

    def test_rerun_leaves_hand_customized_dependabot_workflow_untouched(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        workflow_path = wf_dir / "dependabot_manifest_check.yml"
        workflow_path.write_text("# hand-customized\n")

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertEqual(workflow_path.read_text(), "# hand-customized\n")
        self.assertTrue(
            any(
                repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH in s
                for s in result["skipped"]
            )
        )
        self.assertNotIn(repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH, result["written"])

    def test_existing_dependabot_script_with_missing_workflow_writes_only_workflow(
        self,
    ):
        repo = _tmp_repo()
        script_path = repo / repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH
        requirements_path = repo / repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH
        script_path.parent.mkdir(parents=True)
        script_path.write_text(repo_init.DEPENDABOT_MANIFEST_CHECK_PY)
        requirements_path.write_text(
            repo_init.DEPENDABOT_MANIFEST_CHECK_REQUIREMENTS_TXT
        )

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertIn(repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH, result["written"])
        self.assertTrue(
            any(
                repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH in s
                for s in result["skipped"]
            )
        )
        self.assertTrue(
            any(
                repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH in s
                for s in result["skipped"]
            )
        )
        self.assertNotIn(repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH, result["written"])
        self.assertNotIn(
            repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH, result["written"]
        )
        self.assertEqual(
            script_path.read_text(), repo_init.DEPENDABOT_MANIFEST_CHECK_PY
        )
        self.assertEqual(
            requirements_path.read_text(),
            repo_init.DEPENDABOT_MANIFEST_CHECK_REQUIREMENTS_TXT,
        )
        self.assertTrue((repo / repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH).is_file())

    def test_no_ungated_automerge_warning_when_ci_jobs_exist(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\njobs:\n  test:\n    name: Lint, Test & Build\n    runs-on: ubuntu-latest\n"
        )
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertFalse(any("nothing else to gate" in w for w in result["warnings"]))

    def test_check_mode_writes_nothing(self):
        repo = _tmp_repo()
        args = mock.Mock(repo=str(repo), branch_model="2", check=True, as_json=True)
        with mock.patch("builtins.print") as printed:
            rc = repo_init.cmd_propose(args)
        self.assertEqual(rc, 0)
        self.assertFalse((repo / "AGENTS.md").is_file())
        self.assertFalse((repo / ".github").exists())
        state = json.loads(printed.call_args[0][0])
        self.assertFalse(state["claude_md_already_split"])

    def test_check_mode_reports_dependabot_manifest_check_state_without_writing(self):
        repo = _tmp_repo()
        args = mock.Mock(repo=str(repo), branch_model="2", check=True, as_json=True)
        with mock.patch("builtins.print") as printed:
            rc = repo_init.cmd_propose(args)
        self.assertEqual(rc, 0)
        state = json.loads(printed.call_args[0][0])
        self.assertFalse(state["dependabot_manifest_check_workflow_exists"])
        self.assertFalse(state["dependabot_manifest_check_script_exists"])
        self.assertFalse(state["dependabot_manifest_check_requirements_exists"])
        self.assertFalse((repo / repo_init.DEPENDABOT_CHECK_WORKFLOW_RELPATH).exists())
        self.assertFalse((repo / repo_init.DEPENDABOT_CHECK_SCRIPT_RELPATH).exists())
        self.assertFalse(
            (repo / repo_init.DEPENDABOT_CHECK_REQUIREMENTS_RELPATH).exists()
        )

    def test_dependabot_check_job_name_never_added_to_required_status_checks(self):
        # Task 3.9: the manifest check is scaffolded (task 2.4) but
        # deliberately never wired into required_status_checks -- unlike
        # OPENSPEC_VALIDATE_JOB_NAME, DEPENDABOT_CHECK_JOB_NAME must not
        # appear in either a freshly generated protect-*.json (fresh
        # generation path) or one that already existed before this run
        # (patch path).
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        preexisting_dev_ruleset = repo_init.build_ruleset(
            "protect-dev", "dev", ["squash"], ["Lint, Test & Build"]
        )
        (rulesets_dir / "protect-dev.json").write_text(
            json.dumps(preexisting_dev_ruleset, indent=2) + "\n"
        )

        rc, result = self._run_propose(repo)

        self.assertEqual(rc, 0)
        self.assertNotIn(
            f"{repo_init.DEPENDABOT_CHECK_JOB_NAME} to required_status_checks",
            " ".join(result["written"]),
        )

        # protect-dev.json: pre-existing before this run (patch path).
        dev_rsc = next(
            r
            for r in json.loads((rulesets_dir / "protect-dev.json").read_text())[
                "rules"
            ]
            if r["type"] == "required_status_checks"
        )
        dev_contexts = [
            c["context"] for c in dev_rsc["parameters"]["required_status_checks"]
        ]
        self.assertNotIn(repo_init.DEPENDABOT_CHECK_JOB_NAME, dev_contexts)

        # protect-prd.json: freshly generated by this run.
        prd_rsc = next(
            r
            for r in json.loads((rulesets_dir / "protect-prd.json").read_text())[
                "rules"
            ]
            if r["type"] == "required_status_checks"
        )
        prd_contexts = [
            c["context"] for c in prd_rsc["parameters"]["required_status_checks"]
        ]
        self.assertNotIn(repo_init.DEPENDABOT_CHECK_JOB_NAME, prd_contexts)

    def test_nonexistent_repo_errors(self):
        args = mock.Mock(
            repo="/nonexistent/path/xyz", branch_model="2", check=False, as_json=True
        )
        rc = repo_init.cmd_propose(args)
        self.assertEqual(rc, 1)

    def test_with_aspens_writes_add_ons_block_and_runs_configure(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init, "enable_aspens", return_value=(True, None)
        ) as ea:
            rc, result = self._run_propose(repo, with_aspens=True)
        self.assertEqual(rc, 0)
        ea.assert_called_once()
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertIn("add_ons:", policy_text)
        self.assertIn("aspens:", policy_text)
        self.assertIn(".aspens.json (aspens doc init)", result["written"])

    def test_without_aspens_flag_leaves_policy_file_bare(self):
        repo = _tmp_repo()
        _rc, _result = self._run_propose(repo)
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("add_ons:", policy_text)

    def test_seeds_pre_commit_cmd_from_detected_lint_workflow(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  lint:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: ruff check .\n"
        )
        _rc, _result = self._run_propose(repo)
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertIn(
            'pre_commit_cmd: "ruff check . --fix && ruff format ."', policy_text
        )

    def test_no_lint_workflow_omits_pre_commit_cmd_key(self):
        repo = _tmp_repo()
        _rc, _result = self._run_propose(repo)
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("pre_commit_cmd", policy_text)

    def test_existing_policy_file_untouched_even_with_lint_workflow(self):
        repo = _tmp_repo()
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request\n"
            "jobs:\n"
            "  lint:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: ruff check .\n"
        )
        policy_dir = repo / ".worktrail"
        policy_dir.mkdir(parents=True)
        (policy_dir / "policy.yaml").write_text("pre_pr_cmd: pytest -q\n")
        _rc, result = self._run_propose(repo)
        self.assertNotIn(".worktrail/policy.yaml", result["written"])
        policy_text = (policy_dir / "policy.yaml").read_text()
        self.assertEqual(policy_text, "pre_pr_cmd: pytest -q\n")

    def test_aspens_warning_surfaces_without_failing_propose(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init,
            "enable_aspens",
            return_value=(False, "aspens doc init did not produce ..."),
        ):
            rc, result = self._run_propose(repo, with_aspens=True)
        self.assertEqual(rc, 0)
        self.assertTrue(any("aspens doc init" in w for w in result["warnings"]))

    def test_with_gitnexus_runs_indexing_and_leaves_policy_bare(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init, "enable_gitnexus", return_value=(True, None)
        ) as eg:
            rc, result = self._run_propose(repo, with_gitnexus=True)
        self.assertEqual(rc, 0)
        eg.assert_called_once()
        self.assertIn(".gitnexus/ (gitnexus analyze)", result["written"])
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("gitnexus", policy_text)

    def test_without_gitnexus_flag_invokes_no_gitnexus_behavior(self):
        repo = _tmp_repo()
        with mock.patch.object(repo_init, "enable_gitnexus") as eg:
            rc, _result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        eg.assert_not_called()
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("gitnexus", policy_text)

    def test_gitnexus_warning_surfaces_without_failing_propose(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init,
            "enable_gitnexus",
            return_value=(False, "gitnexus analyze did not produce ..."),
        ):
            rc, result = self._run_propose(repo, with_gitnexus=True)
        self.assertEqual(rc, 0)
        self.assertTrue(any("gitnexus analyze" in w for w in result["warnings"]))
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("gitnexus", policy_text)

    def test_with_gitnexus_already_indexed_wires_through_skipped(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init, "enable_gitnexus", return_value=(False, None)
        ) as eg:
            rc, result = self._run_propose(repo, with_gitnexus=True)
        self.assertEqual(rc, 0)
        eg.assert_called_once()
        self.assertIn(".gitnexus/ (already indexed)", result["skipped"])
        policy_text = (repo / ".worktrail" / "policy.yaml").read_text()
        self.assertNotIn("gitnexus", policy_text)

    def test_fresh_repo_reports_no_drift(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(result["drift"], [])

    def test_second_run_on_already_onboarded_repo_reports_no_drift(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(result["drift"], [])

    def test_stale_automerge_workflow_surfaces_in_drift_and_is_not_rewritten(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        automerge_path = repo / repo_init.AUTOMERGE_WORKFLOW_RELPATH
        automerge_path.write_text("name: hand-edited stale content\n")
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        drift_paths = [d["path"] for d in result["drift"]]
        self.assertIn(repo_init.AUTOMERGE_WORKFLOW_RELPATH, drift_paths)
        # Report-only: propose must never overwrite a drifted file on its own.
        self.assertEqual(
            automerge_path.read_text(), "name: hand-edited stale content\n"
        )
        self.assertIn(
            f"{repo_init.AUTOMERGE_WORKFLOW_RELPATH} (already exists)",
            result["skipped"],
        )

    def test_check_mode_includes_drift(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        automerge_path = repo / repo_init.AUTOMERGE_WORKFLOW_RELPATH
        automerge_path.write_text("name: hand-edited stale content\n")
        rc, result = self._run_propose(repo, check=True)
        self.assertEqual(rc, 0)
        drift_paths = [d["path"] for d in result["drift"]]
        self.assertIn(repo_init.AUTOMERGE_WORKFLOW_RELPATH, drift_paths)


class PullRequestsDocTests(unittest.TestCase):
    _run_propose = ProposeTests._run_propose

    def test_names_every_automerge_label(self):
        doc = repo_init.build_pull_requests_doc(["dev", "prd"])
        for label in repo_init.AUTOMERGE_LABELS:
            self.assertIn(f"`{label['name']}`", doc)

    def test_embeds_no_repository_slug(self):
        doc = repo_init.build_pull_requests_doc(["dev", "prd"])
        self.assertNotIn("behindthedash", doc)
        self.assertIn("repos/{owner}/{repo}/issues/<n>/labels", doc)
        self.assertNotIn("__", doc)

    def test_two_branch_model_lists_merge_methods_and_promotion_rule(self):
        doc = repo_init.build_pull_requests_doc(["dev", "prd"])
        self.assertIn("- `dev`: squash", doc)
        self.assertIn("- `prd`: merge", doc)
        self.assertIn("promotion PR into `prd`", doc)

    def test_three_branch_model_promotion_rule_names_stg_and_prd(self):
        doc = repo_init.build_pull_requests_doc(["dev", "stg", "prd"])
        self.assertIn("- `stg`: merge", doc)
        self.assertIn("promotion PR into `stg` and `prd`", doc)

    def test_main_only_model_has_no_promotion_rule(self):
        doc = repo_init.build_pull_requests_doc(["main"])
        self.assertIn("- `main`: squash", doc)
        self.assertNotIn("Promotion PRs", doc)

    def test_merge_methods_agree_with_the_rulesets(self):
        for model in ("2", "3", "main"):
            branches = repo_init.branches_for_model(model)
            doc = repo_init.build_pull_requests_doc(branches)
            for branch in branches:
                ruleset = repo_init.build_ruleset_for_branch(branch, model)
                (methods,) = [
                    r["parameters"]["allowed_merge_methods"]
                    for r in ruleset["rules"]
                    if r["type"] == "pull_request"
                ]
                self.assertEqual(methods, [repo_init.merge_method_for_branch(branch)])
                self.assertIn(f"- `{branch}`: {methods[0]}", doc)

    def test_pointer_goes_before_a_tool_managed_block(self):
        repo = _tmp_repo()
        block = "<!-- aspens:start -->\n## Skills\n- x\n<!-- aspens:end -->\n"
        (repo / "AGENTS.md").write_text("# repo\n\nhand-written\n\n" + block)
        changed, warning = repo_init.ensure_agents_md_pr_pointer(repo)
        self.assertTrue(changed)
        self.assertIsNone(warning)
        text = (repo / "AGENTS.md").read_text()
        self.assertTrue(text.endswith(block))
        self.assertLess(
            text.index("## Pull requests"), text.index("<!-- aspens:start -->")
        )
        self.assertLess(text.index("hand-written"), text.index("## Pull requests"))
        self.assertIn(repo_init.PULL_REQUESTS_DOC_RELPATH, text)

    def test_pointer_is_appended_when_there_is_no_tool_block(self):
        repo = _tmp_repo()
        (repo / "AGENTS.md").write_text("# repo\n\nhand-written\n")
        changed, _ = repo_init.ensure_agents_md_pr_pointer(repo)
        self.assertTrue(changed)
        text = (repo / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# repo\n\nhand-written\n\n## Pull requests"))
        self.assertTrue(text.endswith("\n"))

    def test_pointer_is_a_noop_when_the_doc_is_already_mentioned(self):
        repo = _tmp_repo()
        original = f"# repo\n\nSee `{repo_init.PULL_REQUESTS_DOC_RELPATH}`.\n"
        (repo / "AGENTS.md").write_text(original)
        changed, warning = repo_init.ensure_agents_md_pr_pointer(repo)
        self.assertFalse(changed)
        self.assertIsNone(warning)
        self.assertEqual((repo / "AGENTS.md").read_text(), original)

    def test_pointer_warns_when_agents_md_is_missing(self):
        repo = _tmp_repo()
        changed, warning = repo_init.ensure_agents_md_pr_pointer(repo)
        self.assertFalse(changed)
        self.assertIn("AGENTS.md not found", warning)
        self.assertFalse((repo / "AGENTS.md").exists())

    def test_fresh_propose_writes_doc_and_links_it(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertIn(repo_init.PULL_REQUESTS_DOC_RELPATH, result["written"])
        self.assertTrue(
            any(w.startswith("AGENTS.md (linked") for w in result["written"])
        )
        self.assertEqual(
            (repo / repo_init.PULL_REQUESTS_DOC_RELPATH).read_text(),
            repo_init.build_pull_requests_doc(["dev", "prd"]),
        )
        self.assertIn(
            repo_init.PULL_REQUESTS_DOC_RELPATH, (repo / "AGENTS.md").read_text()
        )

    def test_propose_renders_the_doc_for_the_chosen_branch_model(self):
        repo = _tmp_repo()
        self._run_propose(repo, branch_model="main")
        doc = (repo / repo_init.PULL_REQUESTS_DOC_RELPATH).read_text()
        self.assertEqual(doc, repo_init.build_pull_requests_doc(["main"]))

    def test_rerun_leaves_a_customized_doc_and_one_pointer(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        doc_path = repo / repo_init.PULL_REQUESTS_DOC_RELPATH
        doc_path.write_text("hand-tailored\n")
        agents_before = (repo / "AGENTS.md").read_text()
        rc, result = self._run_propose(repo)
        self.assertEqual(rc, 0)
        self.assertEqual(doc_path.read_text(), "hand-tailored\n")
        self.assertIn(
            f"{repo_init.PULL_REQUESTS_DOC_RELPATH} (already exists)",
            result["skipped"],
        )
        self.assertEqual((repo / "AGENTS.md").read_text(), agents_before)
        self.assertEqual(agents_before.count("## Pull requests"), 1)

    def test_pointer_is_added_even_when_the_doc_already_exists(self):
        repo = _tmp_repo()
        doc_path = repo / repo_init.PULL_REQUESTS_DOC_RELPATH
        doc_path.parent.mkdir(parents=True)
        doc_path.write_text("hand-written\n")
        self._run_propose(repo)
        self.assertEqual(doc_path.read_text(), "hand-written\n")
        self.assertIn(
            repo_init.PULL_REQUESTS_DOC_RELPATH, (repo / "AGENTS.md").read_text()
        )

    def test_check_reports_state_without_writing(self):
        repo = _tmp_repo()
        rc, result = self._run_propose(repo, check=True)
        self.assertEqual(rc, 0)
        self.assertFalse(result["pull_requests_doc_exists"])
        self.assertFalse(result["agents_md_links_pull_requests_doc"])
        self.assertFalse((repo / "docs").exists())
        self.assertFalse((repo / "AGENTS.md").exists())

    def test_customized_doc_is_not_reported_as_drift(self):
        repo = _tmp_repo()
        self._run_propose(repo)
        (repo / repo_init.PULL_REQUESTS_DOC_RELPATH).write_text("hand-tailored\n")
        _, result = self._run_propose(repo)
        self.assertNotIn(
            repo_init.PULL_REQUESTS_DOC_RELPATH, [d["path"] for d in result["drift"]]
        )


class EnableAspensTests(unittest.TestCase):
    def test_noop_when_already_configured(self):
        repo = _tmp_repo()
        (repo / ".aspens.json").write_text("{}\n")
        with mock.patch("worktrail.addons.aspens.AspensAddOn") as addon_cls:
            configured, warning = repo_init.enable_aspens(repo)
        self.assertFalse(configured)
        self.assertIsNone(warning)
        addon_cls.assert_not_called()

    def test_successful_configure_reports_configured(self):
        repo = _tmp_repo()

        def fake_configure(ctx):
            (Path(ctx.worktree) / ".aspens.json").write_text("{}\n")

        with mock.patch("worktrail.addons.aspens.AspensAddOn") as addon_cls:
            instance = addon_cls.return_value
            instance.configure.side_effect = fake_configure
            configured, warning = repo_init.enable_aspens(repo)
        self.assertTrue(configured)
        self.assertIsNone(warning)
        instance.install.assert_called_once()
        instance.configure.assert_called_once()

    def test_failed_configure_reports_warning_not_raised(self):
        repo = _tmp_repo()
        with mock.patch("worktrail.addons.aspens.AspensAddOn"):
            configured, warning = repo_init.enable_aspens(repo)
        self.assertFalse(configured)
        self.assertIn("aspens doc init did not produce", warning)


class EnableGitnexusTests(unittest.TestCase):
    def test_noop_when_already_indexed(self):
        repo = _tmp_repo()
        (repo / ".gitnexus").mkdir()
        with mock.patch("worktrail.onboarding.repo_init._run") as run:
            configured, warning = repo_init.enable_gitnexus(repo)
        self.assertFalse(configured)
        self.assertIsNone(warning)
        run.assert_not_called()

    def test_successful_indexing_reports_configured(self):
        repo = _tmp_repo()

        def fake_run(cmd, **kw):
            (repo / ".gitnexus").mkdir()
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch(
            "worktrail.onboarding.repo_init._run", side_effect=fake_run
        ) as run:
            configured, warning = repo_init.enable_gitnexus(repo)
        self.assertTrue(configured)
        self.assertIsNone(warning)
        run.assert_called_once()

    def test_failed_or_timeout_reports_warning_not_raised(self):
        repo = _tmp_repo()
        with mock.patch(
            "worktrail.onboarding.repo_init._run",
            side_effect=subprocess.TimeoutExpired(cmd="gitnexus", timeout=1),
        ):
            configured, warning = repo_init.enable_gitnexus(repo)
        self.assertFalse(configured)
        self.assertIn("gitnexus analyze did not produce", warning)


class ApplyTests(unittest.TestCase):
    def _repo_with_rulesets(self, branches=("dev", "prd")) -> Path:
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        for branch in branches:
            ruleset = repo_init.build_ruleset_for_branch(
                branch, "3" if "stg" in branches else "2"
            )
            (rulesets_dir / f"protect-{branch}.json").write_text(json.dumps(ruleset))
        return repo

    def test_missing_rulesets_errors_without_touching_github(self):
        repo = _tmp_repo()
        args = mock.Mock(repo=str(repo), as_json=True)
        rc = repo_init.cmd_apply(args)
        self.assertEqual(rc, 1)

    def test_full_two_branch_apply_sequence(self):
        """A stateful fake: created branches/rulesets actually change what
        subsequent 'live' lookups return, so verification is exercised for
        real rather than assumed."""
        repo = self._repo_with_rulesets(("dev", "prd"))
        args = mock.Mock(repo=str(repo), as_json=True)
        state = {
            "default_branch": "master",
            "branches": {"master"},
            "rulesets": [],
            "delete_branch_on_merge": False,
        }

        def fake_run(cmd, **kw):
            joined = " ".join(cmd)
            if cmd[:3] == ["git", "-C", str(repo)]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="git@github.com:acme/widget.git\n", stderr=""
                )
            if joined == "gh api repos/acme/widget -q .default_branch":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"{state['default_branch']}\n", stderr=""
                )
            if joined == "gh api repos/acme/widget -q .delete_branch_on_merge":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=f"{str(state['delete_branch_on_merge']).lower()}\n",
                    stderr="",
                )
            if joined == "gh api repos/acme/widget/branches/master -q .commit.sha":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="deadbeef\n", stderr=""
                )
            if joined == "gh api repos/acme/widget/branches/dev":
                rc = 0 if "dev" in state["branches"] else 1
                return subprocess.CompletedProcess(
                    cmd, rc, stdout="", stderr="" if rc == 0 else "404"
                )
            if joined.startswith("gh api --method POST repos/acme/widget/git/refs"):
                state["branches"].add("dev")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if (
                joined
                == "gh api --method POST repos/acme/widget/branches/master/rename -f new_name=prd"
            ):
                state["branches"].discard("master")
                state["branches"].add("prd")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if (
                joined
                == "gh api --method PATCH repos/acme/widget -f default_branch=dev"
            ):
                state["default_branch"] = "dev"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if (
                joined
                == "gh api --method PATCH repos/acme/widget -f delete_branch_on_merge=true"
            ):
                state["delete_branch_on_merge"] = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if joined == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(state["rulesets"]), stderr=""
                )
            if cmd[:4] == ["gh", "api", "--method", "POST"] and joined.endswith(
                "rulesets --input -"
            ):
                payload = json.loads(kw["input"])
                state["rulesets"].append(
                    {"id": len(state["rulesets"]) + 1, "name": payload["name"]}
                )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            mock.patch.object(repo_init, "_run", side_effect=fake_run),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        result = json.loads(printed.call_args[0][0])
        self.assertEqual(result["repo"], "acme/widget")
        self.assertEqual(result["branches"]["dev"], "created")
        self.assertEqual(result["branches"]["master"], "renamed to prd")
        self.assertEqual(result["default_branch"], "set to dev")
        self.assertEqual(result["delete_branch_on_merge"], "enabled")
        self.assertEqual(
            result["rulesets"]["protect-dev.json"], "created and verified live"
        )
        self.assertEqual(
            result["rulesets"]["protect-prd.json"], "created and verified live"
        )
        self.assertEqual(set(result["labels"]), {"dependencies"})
        self.assertEqual(rc, 0)

    def test_labels_created_when_automerge_workflow_was_scaffolded(self):
        """Regression: worktrail-repo-init used to generate the auto-merge
        workflow (build_automerge_workflow()) without ever creating the
        go:risk-*/go:no-automerge labels it depends on, so PR labeling
        silently no-opped on every freshly onboarded repo."""
        repo = self._repo_with_rulesets(("dev", "prd"))
        workflow_path = repo / repo_init.AUTOMERGE_WORKFLOW_RELPATH
        workflow_path.parent.mkdir(parents=True, exist_ok=True)
        workflow_path.write_text(repo_init.build_automerge_workflow(), encoding="utf-8")
        args = mock.Mock(repo=str(repo), as_json=True)
        label_calls = []

        def fake_run(cmd, **kw):
            if cmd[:3] == ["git", "-C", str(repo)]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="git@github.com:acme/widget.git\n", stderr=""
                )
            if cmd[:3] == ["gh", "label", "create"]:
                label_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if " ".join(cmd) == "gh api repos/acme/widget -q .default_branch":
                return subprocess.CompletedProcess(cmd, 0, stdout="dev\n", stderr="")
            if " ".join(cmd) == "gh api repos/acme/widget -q .delete_branch_on_merge":
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if " ".join(cmd) == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {"id": 1, "name": "protect-dev"},
                            {"id": 2, "name": "protect-prd"},
                        ]
                    ),
                    stderr="",
                )
            if cmd[:4] == ["gh", "api", "--method", "PUT"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            mock.patch.object(repo_init, "_run", side_effect=fake_run),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        result = json.loads(printed.call_args[0][0])
        self.assertEqual(len(label_calls), 6)
        self.assertEqual(
            set(result["labels"].keys()),
            {
                "dependencies",
                "go:risk-low",
                "go:risk-medium",
                "go:risk-high",
                "go:risk-critical",
                "go:no-automerge",
            },
        )
        self.assertTrue(all(status == "ok" for status in result["labels"].values()))
        self.assertEqual(rc, 0)

    def test_rerun_after_success_does_not_rename_dev(self):
        """Idempotency guard: once `apply` has succeeded, the default branch
        is 'dev' -- a naive re-run must not try to rename 'dev' to 'prd'."""
        repo = self._repo_with_rulesets(("dev", "prd"))
        args = mock.Mock(repo=str(repo), as_json=True)

        def fake_run(cmd, **kw):
            joined = " ".join(cmd)
            if cmd[:3] == ["git", "-C", str(repo)]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="git@github.com:acme/widget.git\n", stderr=""
                )
            if joined == "gh api repos/acme/widget -q .default_branch":
                return subprocess.CompletedProcess(cmd, 0, stdout="dev\n", stderr="")
            if joined == "gh api repos/acme/widget -q .delete_branch_on_merge":
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if joined == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {"id": 1, "name": "protect-dev"},
                            {"id": 2, "name": "protect-prd"},
                        ]
                    ),
                    stderr="",
                )
            if cmd[:4] == ["gh", "api", "--method", "PUT"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if joined == "gh variable list --json name -R acme/widget":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"name": "RELEASE_NOTES_APP_ID"}]),
                    stderr="",
                )
            if joined == "gh secret list --json name -R acme/widget":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"name": "RELEASE_NOTES_APP_PRIVATE_KEY"}]),
                    stderr="",
                )
            if cmd[:3] == ["gh", "label", "create"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            # Any attempt to touch branches (create/rename) or re-enable an
            # already-enabled setting is a bug on a re-run.
            self.fail(
                f"unexpected branch/setting-mutating call on an already-applied repo: {cmd}"
            )

        with (
            mock.patch.object(repo_init, "_run", side_effect=fake_run),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        result = json.loads(printed.call_args[0][0])
        self.assertEqual(result["branches"], {})
        self.assertIn("already", " ".join(result["warnings"]))
        self.assertEqual(result["default_branch"], "already dev")
        self.assertEqual(result["delete_branch_on_merge"], "already enabled")
        self.assertEqual(rc, 0)

    def test_gh_repo_unresolvable_errors(self):
        repo = self._repo_with_rulesets(("dev", "prd"))
        args = mock.Mock(repo=str(repo), as_json=True)
        with mock.patch.object(
            repo_init,
            "_run",
            return_value=subprocess.CompletedProcess(
                [], 1, stdout="", stderr="not a repo"
            ),
        ):
            rc = repo_init.cmd_apply(args)
        self.assertEqual(rc, 1)

    def _fake_run_already_applied(self, repo, variable_names, secret_names):
        """An 'already applied' repo (default is dev) so branch/ruleset calls
        are all no-ops, isolating the credential-reminder check under test."""

        def fake_run(cmd, **kw):
            joined = " ".join(cmd)
            if cmd[:3] == ["git", "-C", str(repo)]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="git@github.com:acme/widget.git\n", stderr=""
                )
            if joined == "gh api repos/acme/widget -q .default_branch":
                return subprocess.CompletedProcess(cmd, 0, stdout="dev\n", stderr="")
            if joined == "gh api repos/acme/widget -q .delete_branch_on_merge":
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if joined == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {"id": 1, "name": "protect-dev"},
                            {"id": 2, "name": "protect-prd"},
                        ]
                    ),
                    stderr="",
                )
            if cmd[:4] == ["gh", "api", "--method", "PUT"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gh", "label", "create"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if joined == "gh variable list --json name -R acme/widget":
                data = [{"name": name} for name in variable_names]
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(data), stderr=""
                )
            if joined == "gh secret list --json name -R acme/widget":
                data = [{"name": name} for name in secret_names]
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(data), stderr=""
                )
            self.fail(f"unexpected call in credential-reminder test: {cmd}")

        return fake_run

    def test_reminder_printed_when_app_credentials_missing(self):
        repo = self._repo_with_rulesets(("dev", "prd"))
        args = mock.Mock(repo=str(repo), as_json=True)
        fake_run = self._fake_run_already_applied(
            repo, variable_names=[], secret_names=[]
        )

        with (
            mock.patch.object(repo_init, "_run", side_effect=fake_run),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        result = json.loads(printed.call_args[0][0])
        self.assertEqual(rc, 0)
        self.assertTrue(
            any(
                "RELEASE_NOTES_APP_ID" in w and "RELEASE_NOTES_APP_PRIVATE_KEY" in w
                for w in result["warnings"]
            ),
            result["warnings"],
        )

    def test_no_reminder_when_app_credentials_present(self):
        repo = self._repo_with_rulesets(("dev", "prd"))
        args = mock.Mock(repo=str(repo), as_json=True)
        fake_run = self._fake_run_already_applied(
            repo,
            variable_names=["RELEASE_NOTES_APP_ID"],
            secret_names=["RELEASE_NOTES_APP_PRIVATE_KEY"],
        )

        with (
            mock.patch.object(repo_init, "_run", side_effect=fake_run),
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        result = json.loads(printed.call_args[0][0])
        self.assertEqual(rc, 0)
        self.assertFalse(
            any("RELEASE_NOTES_APP_ID" in w for w in result["warnings"]),
            result["warnings"],
        )


class ApplyMainOnlyTests(unittest.TestCase):
    def _repo_with_rulesets(self, branches) -> Path:
        repo = _tmp_repo()
        rulesets_dir = repo / ".github" / "rulesets"
        rulesets_dir.mkdir(parents=True)
        for branch in branches:
            ruleset = repo_init.build_ruleset_for_branch(branch, "main")
            (rulesets_dir / f"protect-{branch}.json").write_text(json.dumps(ruleset))
        return repo

    def test_main_only_apply_never_migrates_branches(self):
        repo = self._repo_with_rulesets(["main"])
        args = mock.Mock(repo=str(repo), as_json=True)
        with (
            mock.patch.object(repo_init, "resolve_gh_repo", return_value="acme/widget"),
            mock.patch.object(repo_init, "current_default_branch", return_value="main"),
            mock.patch.object(repo_init, "branch_sha") as sha,
            mock.patch.object(repo_init, "branch_exists") as exists,
            mock.patch.object(repo_init, "create_branch") as create,
            mock.patch.object(repo_init, "rename_branch") as rename,
            mock.patch.object(repo_init, "set_default_branch") as set_default,
            mock.patch.object(
                repo_init, "get_delete_branch_on_merge", return_value=False
            ),
            mock.patch.object(
                repo_init, "set_delete_branch_on_merge", return_value=True
            ),
            mock.patch.object(
                repo_init, "apply_ruleset", return_value=(True, "created (id 1)")
            ) as apply_rs,
            mock.patch.object(
                repo_init, "app_credentials_configured", return_value=True
            ),
            mock.patch.object(
                repo_init,
                "ensure_repo_default_labels",
                return_value={"dependencies": "ok"},
            ) as default_labels,
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        self.assertEqual(rc, 0)
        for helper in (sha, exists, create, rename, set_default):
            helper.assert_not_called()
        apply_rs.assert_called_once()
        self.assertEqual(apply_rs.call_args[0][1]["name"], "protect-main")
        result = json.loads(printed.call_args[0][0])
        self.assertEqual(result["branch_model"], "main")
        self.assertEqual(result["branches"], {})
        self.assertEqual(result["default_branch"], "already main")
        self.assertEqual(result["delete_branch_on_merge"], "enabled")
        self.assertEqual(result["rulesets"], {"protect-main.json": "created (id 1)"})
        self.assertEqual(result["labels"], {"dependencies": "ok"})
        default_labels.assert_called_once()

    def test_main_only_apply_fails_closed_when_default_is_not_main(self):
        repo = self._repo_with_rulesets(["main"])
        args = mock.Mock(repo=str(repo), as_json=True)
        with (
            mock.patch.object(repo_init, "resolve_gh_repo", return_value="acme/widget"),
            mock.patch.object(
                repo_init, "current_default_branch", return_value="master"
            ),
            mock.patch.object(repo_init, "create_branch") as create,
            mock.patch.object(repo_init, "rename_branch") as rename,
            mock.patch.object(repo_init, "set_default_branch") as set_default,
            mock.patch.object(repo_init, "apply_ruleset") as apply_rs,
        ):
            rc = repo_init.cmd_apply(args)
        self.assertEqual(rc, 1)
        for helper in (create, rename, set_default, apply_rs):
            helper.assert_not_called()

    def test_mixed_main_and_dev_prd_declaration_errors(self):
        repo = self._repo_with_rulesets(["main", "dev", "prd"])
        args = mock.Mock(repo=str(repo), as_json=True)
        with mock.patch.object(repo_init, "resolve_gh_repo") as resolve:
            rc = repo_init.cmd_apply(args)
        self.assertEqual(rc, 1)
        resolve.assert_not_called()

    def test_main_alone_with_only_dev_errors(self):
        repo = self._repo_with_rulesets(["main", "dev"])
        args = mock.Mock(repo=str(repo), as_json=True)
        with mock.patch.object(repo_init, "resolve_gh_repo") as resolve:
            rc = repo_init.cmd_apply(args)
        self.assertEqual(rc, 1)
        resolve.assert_not_called()

    def test_apply_provisions_missing_app_credentials_from_flags(self):
        repo = self._repo_with_rulesets(["main"])
        args = mock.Mock(
            repo=str(repo),
            as_json=True,
            release_notes_app_id="Iv23liTestApp",
            release_notes_app_private_key_file="/tmp/test-key.pem",
        )
        with (
            mock.patch.object(repo_init, "resolve_gh_repo", return_value="acme/widget"),
            mock.patch.object(repo_init, "current_default_branch", return_value="main"),
            mock.patch.object(
                repo_init, "get_delete_branch_on_merge", return_value=True
            ),
            mock.patch.object(
                repo_init, "apply_ruleset", return_value=(True, "updated")
            ),
            mock.patch.object(
                repo_init,
                "ensure_repo_default_labels",
                return_value={"dependencies": "ok"},
            ),
            mock.patch.object(
                repo_init, "app_credentials_configured", side_effect=[False, True]
            ),
            mock.patch.object(
                repo_init,
                "provision_app_credentials",
                return_value={"variable": "ok", "secret": "ok"},
            ) as provision,
            mock.patch("builtins.print") as printed,
        ):
            rc = repo_init.cmd_apply(args)

        self.assertEqual(rc, 0)
        provision.assert_called_once_with(
            "acme/widget",
            app_id="Iv23liTestApp",
            private_key_file="/tmp/test-key.pem",
        )
        result = json.loads(printed.call_args[0][0])
        self.assertEqual(result["app_credentials"], {"variable": "ok", "secret": "ok"})
        self.assertFalse(any("RELEASE_NOTES_APP_ID" in w for w in result["warnings"]))


class ResolveRepoDisplayNameTests(unittest.TestCase):
    def test_no_git_remote_falls_back_to_directory_name(self):
        repo = _tmp_repo()
        with mock.patch.object(repo_init, "resolve_gh_repo", return_value=None):
            self.assertEqual(repo_init.resolve_repo_display_name(repo), repo.name)

    def test_worktree_directory_name_does_not_leak_into_repo_name(self):
        # Regression: a worktree checkout conventionally lives at
        # <repo>-worktrees/<branch>/, so repo.name alone would resolve to
        # the branch name ("repo-standards"), not the actual repo ("hearsay").
        worktree_path = Path("/home/user/projects/hearsay-worktrees/repo-standards")
        with mock.patch.object(
            repo_init, "resolve_gh_repo", return_value="behindthedash/hearsay"
        ):
            self.assertEqual(
                repo_init.resolve_repo_display_name(worktree_path), "hearsay"
            )


class ApplyRulesetTests(unittest.TestCase):
    def test_creates_when_no_live_ruleset_shares_name(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            joined = " ".join(cmd)
            if joined == "gh api repos/acme/widget/rulesets":
                already_created = any(
                    c[:4] == ["gh", "api", "--method", "POST"] for c in calls
                )
                data = [{"id": 9, "name": "protect-dev"}] if already_created else []
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(data), stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            ok, detail = repo_init.apply_ruleset("acme/widget", {"name": "protect-dev"})
        self.assertTrue(ok)
        self.assertIn("created", detail)

    def test_updates_when_live_ruleset_shares_name(self):
        def fake_run(cmd, **kw):
            joined = " ".join(cmd)
            if joined == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"id": 9, "name": "protect-dev"}]),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            ok, detail = repo_init.apply_ruleset("acme/widget", {"name": "protect-dev"})
        self.assertTrue(ok)
        self.assertIn("updated", detail)

    def test_put_failure_reports_failed(self):
        def fake_run(cmd, **kw):
            joined = " ".join(cmd)
            if joined == "gh api repos/acme/widget/rulesets":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"id": 9, "name": "protect-dev"}]),
                    stderr="",
                )
            if cmd[:4] == ["gh", "api", "--method", "PUT"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            ok, detail = repo_init.apply_ruleset("acme/widget", {"name": "protect-dev"})
        self.assertFalse(ok)
        self.assertIn("FAILED", detail)


class EnsureAutomergeLabelsTests(unittest.TestCase):
    def test_creates_or_updates_all_five_labels_via_force(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.ensure_automerge_labels("acme/widget")

        expected_names = {
            "go:risk-low",
            "go:risk-medium",
            "go:risk-high",
            "go:risk-critical",
            "go:no-automerge",
        }
        self.assertEqual(set(result.keys()), expected_names)
        self.assertTrue(all(status == "ok" for status in result.values()))
        self.assertEqual(len(calls), 5)
        for cmd in calls:
            self.assertEqual(cmd[:3], ["gh", "label", "create"])
            self.assertIn("--force", cmd)
            self.assertIn("--repo", cmd)
            self.assertEqual(cmd[cmd.index("--repo") + 1], "acme/widget")

    def test_one_label_failure_is_reported_without_aborting_the_rest(self):
        def fake_run(cmd, **kw):
            if cmd[3] == "go:risk-high":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.ensure_automerge_labels("acme/widget")

        self.assertIn("FAILED", result["go:risk-high"])
        self.assertEqual(result["go:risk-low"], "ok")
        self.assertEqual(result["go:no-automerge"], "ok")

    def test_creates_dependencies_label_for_dependabot(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.ensure_repo_default_labels("acme/widget")

        self.assertEqual(result, {"dependencies": "ok"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ["gh", "label", "create", "dependencies"])
        self.assertEqual(calls[0][calls[0].index("--color") + 1], "0366d6")
        self.assertEqual(calls[0][calls[0].index("--repo") + 1], "acme/widget")


class ProvisionAppCredentialsTests(unittest.TestCase):
    def _key_file(self) -> tuple[Path, str]:
        repo = _tmp_repo()
        key_file = repo / "app.private-key.pem"
        key_text = "-----BEGIN RSA PRIVATE KEY-----\nsynthetic-test-key\n"
        key_file.write_text(key_text)
        return key_file, key_text

    def test_sets_missing_variable_and_secret_without_echoing_key(self):
        key_file, key_text = self._key_file()
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            joined = " ".join(cmd)
            if joined.startswith(("gh variable list", "gh secret list")):
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.provision_app_credentials(
                "acme/widget",
                app_id="Iv23liTestApp",
                private_key_file=str(key_file),
            )

        self.assertEqual(result, {"variable": "ok", "secret": "ok"})
        self.assertNotIn(key_text, json.dumps(result))
        variable_calls = [c for c in calls if c[0][:3] == ["gh", "variable", "set"]]
        secret_calls = [c for c in calls if c[0][:3] == ["gh", "secret", "set"]]
        self.assertEqual(len(variable_calls), 1)
        cmd, _ = variable_calls[0]
        self.assertEqual(
            cmd[:4],
            ["gh", "variable", "set", "RELEASE_NOTES_APP_ID"],
        )
        self.assertEqual(cmd[cmd.index("--body") + 1], "Iv23liTestApp")
        self.assertEqual(len(secret_calls), 1)
        self.assertEqual(
            secret_calls[0][0][:4],
            ["gh", "secret", "set", "RELEASE_NOTES_APP_PRIVATE_KEY"],
        )
        self.assertEqual(secret_calls[0][1]["input"], key_text)
        self.assertNotIn(key_text, " ".join(secret_calls[0][0]))

    def test_already_configured_credentials_are_not_rewritten(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            joined = " ".join(cmd)
            if joined.startswith("gh variable list"):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"name": "RELEASE_NOTES_APP_ID"}]),
                    stderr="",
                )
            if joined.startswith("gh secret list"):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"name": "RELEASE_NOTES_APP_PRIVATE_KEY"}]),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.provision_app_credentials(
                "acme/widget", app_id="unused", private_key_file="/unused"
            )

        self.assertEqual(result, {"variable": "already set", "secret": "already set"})
        self.assertEqual(len(calls), 2)

    def test_missing_key_file_reports_failure_without_raising(self):
        key_file, _ = self._key_file()
        key_file.unlink()

        def fake_run(cmd, **kw):
            if " list " in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(repo_init, "_run", side_effect=fake_run):
            result = repo_init.provision_app_credentials(
                "acme/widget",
                app_id="Iv23liTestApp",
                private_key_file=str(key_file),
            )

        self.assertEqual(result["variable"], "ok")
        self.assertIn("FAILED", result["secret"])


class InitOpenspecTests(unittest.TestCase):
    def test_already_initialized_is_a_noop(self):
        repo = _tmp_repo()
        (repo / "openspec").mkdir()
        (repo / "openspec" / "config.yaml").write_text("schema: spec-driven\n")
        with mock.patch.object(repo_init, "_run") as run_mock:
            changed, warning = repo_init.init_openspec(repo)
        self.assertFalse(changed)
        self.assertIsNone(warning)
        run_mock.assert_not_called()

    def test_failure_is_reported_as_warning_not_raised(self):
        repo = _tmp_repo()
        with mock.patch.object(
            repo_init,
            "_run",
            return_value=subprocess.CompletedProcess(
                [], 1, stdout="", stderr="npx exploded"
            ),
        ):
            changed, warning = repo_init.init_openspec(repo)
        self.assertFalse(changed)
        self.assertIn("npx exploded", warning)


if __name__ == "__main__":
    unittest.main()
