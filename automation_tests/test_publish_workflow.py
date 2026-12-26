from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
PUBLISH_SCRIPT = ROOT / "scripts" / "publish-from-handoff.ps1"
COMMON_SCRIPT = ROOT / "scripts" / "common.ps1"


class PublishWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = PUBLISH_SCRIPT.read_text(encoding="utf-8")
        cls.common = COMMON_SCRIPT.read_text(encoding="utf-8")

    def test_pr_is_created_as_draft_then_marked_ready(self):
        create = self.text.index("gh pr create --draft")
        ready = self.text.index('@("pr", "ready", $prUrl)')
        register = self.text.index("$autoMergeResult = Register-HandoffAutoMerge", ready)
        self.assertLess(create, ready)
        self.assertLess(ready, register)
        helper = self.text[self.text.index("function Register-HandoffAutoMerge"):create]
        quality = helper.index("Wait-PullRequestQualityGate")
        merge = helper.index('"pr", "merge", [string]$Number')
        self.assertLess(quality, merge)
        self.assertIn("if (-not $hosted)", helper)

    def test_quality_gate_requires_current_codex_review_ci_and_no_findings(self):
        required = (
            "Get-PullRequestReviewState",
            "headRefOid -ne $ExpectedHeadSha",
            "chatgpt-codex-connector|codex",
            "$_.commit.oid -eq $ExpectedHeadSha",
            "$unresolved.Count -gt 0",
            "$checks.Count -gt 0",
            "品質確認がタイムアウトしました",
        )
        for value in required:
            with self.subTest(value=value):
                self.assertIn(value, self.common)

    def test_auto_merge_is_squashed_and_pinned_to_pushed_head(self):
        self.assertIn('git rev-parse HEAD', self.text)
        self.assertIn("-ExpectedHeadSha $commitSha -ExistingPr:$existingPrMode", self.text)
        self.assertIn('"--auto", "--squash", "--match-head-commit", $ExpectedHeadSha', self.text)

    def test_existing_handoff_and_staging_safety_checks_remain(self):
        required = (
            "handoff.json is missing a required property",
            "Local workflow artifacts cannot be published",
            'git diff --cached --quiet --',
            'The staged files do not match the handoff allowlist.',
        )
        for value in required:
            with self.subTest(value=value):
                self.assertIn(value, self.text)

    def test_staging_is_path_scoped_and_includes_deletions(self):
        self.assertIn('@("add", "-A", "--") + $validatedFiles.ToArray()', self.text)
        self.assertNotIn('git add -A .', self.text)
        self.assertNotIn('@("add", "-A", ".")', self.text)

    def test_tracked_deletion_is_allowed_but_missing_unknown_path_is_rejected(self):
        tracked = self.text.index("git ls-files -- $relativePath")
        missing = self.text.index(
            "The specified path is neither a file nor a tracked deletion"
        )
        self.assertLess(tracked, missing)
        self.assertNotIn("git ls-files --error-unmatch", self.text)
        self.assertNotIn("The specified file does not exist", self.text)

    def test_each_allowlisted_path_must_have_a_worktree_change(self):
        self.assertIn("git diff --quiet -- $relativePath", self.text)
        self.assertIn("The specified tracked file has no working tree change", self.text)

    def test_rename_requires_old_and_new_paths(self):
        self.assertIn('"GIT_INDEX_FILE", $temporaryIndex', self.text)
        self.assertIn("Remove-Item Env:GIT_INDEX_FILE", self.text)
        clear = self.text.index("Remove-Item Env:GIT_INDEX_FILE")
        stage = self.text.index('$addArguments = @("add", "-A", "--")')
        restore = self.text.index(
            'SetEnvironmentVariable("GIT_INDEX_FILE", $previousIndex, "Process")'
        )
        self.assertLess(clear, stage)
        self.assertLess(stage, restore)
        self.assertIn('@("add", "-A", "--", ".")', self.text)
        self.assertIn("Both the old and new path of a rename must be listed", self.text)
        self.assertIn("git diff --cached --name-only --no-renames --", self.text)

    def test_local_artifacts_remain_forbidden_and_cleanup_requires_success(self):
        for artifact in ("report.md", "handoff.json", ".pr-body.md", ".codex-prompt.tmp"):
            self.assertIn(artifact, self.text)
        self.assertIn("if ($published -and $prBodyPath", self.text)
        self.assertIn("if ($published -and $handoffPath", self.text)

    def test_new_pull_request_flow_remains_intact(self):
        self.assertIn('@("switch", "-c", $branch)', self.text)
        self.assertIn("gh pr create --draft", self.text)

    def test_quality_gate_runs_after_allowlist_check_and_before_commit(self):
        allowlist = self.text.index("The staged files do not match the handoff allowlist")
        quality = self.text.index("Assert-StagedDiffQuality", allowlist)
        commit = self.text.index('@("commit", "-m"')
        self.assertLess(allowlist, quality)
        self.assertLess(quality, commit)
        self.assertIn('Assert-DiffQuality -Arguments @("--cached")', self.text)
        self.assertIn('"core.whitespace=cr-at-eol", "diff"', self.common)
        self.assertIn('"--ignore-cr-at-eol"', self.common)

    def test_quality_failure_restores_only_staged_paths(self):
        self.assertIn("git restore --staged -- $validatedFiles.ToArray()", self.text)
        self.assertNotIn("git reset", self.text)


if __name__ == "__main__":
    unittest.main()
