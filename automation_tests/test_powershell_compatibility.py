import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMON_SCRIPT = ROOT / "scripts" / "common.ps1"
WINDOWS_POWERSHELL = shutil.which("powershell.exe")
ANY_POWERSHELL = WINDOWS_POWERSHELL or shutil.which("pwsh")


class PowerShellEncodingTests(unittest.TestCase):
    def test_scripts_do_not_have_duplicate_utf8_bom(self):
        duplicate_bom = b"\xef\xbb\xbf" * 2
        for path in sorted((ROOT / "scripts").rglob("*.ps1")):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertFalse(path.read_bytes().startswith(duplicate_bom))

    def test_scripts_with_non_ascii_text_have_utf8_bom(self):
        for path in sorted((ROOT / "scripts").rglob("*.ps1")):
            content = path.read_bytes()
            if any(byte >= 0x80 for byte in content):
                with self.subTest(path=path.relative_to(ROOT)):
                    self.assertTrue(content.startswith(b"\xef\xbb\xbf"))

    def test_windows_powershell_entrypoints_have_utf8_bom(self):
        for name in ("common.ps1", "publish-from-handoff.ps1", "merge-pr.ps1"):
            with self.subTest(name=name):
                self.assertTrue((ROOT / "scripts" / name).read_bytes().startswith(b"\xef\xbb\xbf"))


@unittest.skipUnless(ANY_POWERSHELL, "PowerShell is required")
class PowerShellQualityGateTests(unittest.TestCase):
    def run_script(self, body):
        with tempfile.NamedTemporaryFile(
            prefix=".powershell-test-", suffix=".ps1", dir=ROOT, delete=False
        ) as handle:
            script = Path(handle.name)
            handle.write(body.encode("utf-8-sig"))
        try:
            return subprocess.run(
                [ANY_POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        finally:
            script.unlink(missing_ok=True)

    def test_checkrun_and_statuscontext_states_execute_without_missing_property_errors(self):
        common = str(COMMON_SCRIPT).replace("'", "''")
        body = f"""
. '{common}'
$cases = @(
    @(@{{ status = 'COMPLETED'; conclusion = 'SUCCESS' }}, 0, 0),
    @(@{{ status = 'COMPLETED'; conclusion = 'FAILURE' }}, 1, 0),
    @(@{{ status = 'IN_PROGRESS'; conclusion = $null }}, 0, 1),
    @(@{{ state = 'SUCCESS' }}, 0, 0),
    @(@{{ state = 'FAILURE' }}, 1, 0),
    @(@{{ state = 'PENDING' }}, 0, 1)
)
foreach ($case in $cases) {{
    $summary = Get-PullRequestCheckSummary -Checks @([PSCustomObject]$case[0])
    if ($summary.FailedCount -ne $case[1] -or $summary.PendingCount -ne $case[2]) {{ exit 2 }}
}}
"""
        result = self.run_script(body)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_gate_case(
        self, *, checks, codex_review=True, reviews=None, unresolved=False, comments=None
    ):
        common = str(COMMON_SCRIPT).replace("'", "''")
        checks_json = json.dumps(checks, ensure_ascii=True).replace("'", "''")
        if reviews is not None:
            reviews_json = json.dumps(reviews, ensure_ascii=True).replace("'", "''")
            review = "@($script:reviews)"
        else:
            reviews_json = "[]"
            review = "@([PSCustomObject]@{ author = [PSCustomObject]@{ login = 'codex' }; commit = [PSCustomObject]@{ oid = 'head' }; state = 'APPROVED' })" if codex_review else "@()"
        thread = "@([PSCustomObject]@{ isResolved = $false })" if unresolved else "@()"
        comments_json = json.dumps(comments or [], ensure_ascii=True).replace("'", "''")
        body = f"""
. '{common}'
$script:checks = ConvertFrom-Json '{checks_json}'
$script:comments = ConvertFrom-Json '{comments_json}'
$script:reviews = ConvertFrom-Json '{reviews_json}'
function Get-PullRequest {{
    [PSCustomObject]@{{ state = 'OPEN'; reviewDecision = $null; statusCheckRollup = @($script:checks) }}
}}
function Get-PullRequestReviewState {{
    [PSCustomObject]@{{ headRefOid = 'head'; reviews = [PSCustomObject]@{{ nodes = {review} }}; comments = [PSCustomObject]@{{ nodes = @($script:comments) }}; reviewThreads = [PSCustomObject]@{{ nodes = {thread} }} }}
}}
try {{
    Wait-PullRequestQualityGate -Number 1 -Repository 'owner/repo' -ExpectedHeadSha 'head' -TimeoutSeconds 1 -PollSeconds 1 | Out-Null
    'SUCCESS'
}} catch {{
    $message = $_.Exception.Message
    if ($message -match 'CIに失敗') {{ 'FAILED_CI' }}
    elseif ($message -match 'CIチェックを取得できない') {{ 'MISSING_CI' }}
    elseif ($message -match 'Codexレビューが未完了') {{ 'MISSING_CODEX_REVIEW' }}
    elseif ($message -match 'CIが未完了') {{ 'RUNNING_CI' }}
    elseif ($message -match '未解決のレビュー指摘') {{ 'UNRESOLVED_REVIEW' }}
    else {{ 'UNEXPECTED_ERROR'; exit 3 }}
}}
"""
        return self.run_script(body)

    def test_quality_gate_success(self):
        result = self.run_gate_case(checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SUCCESS", result.stdout)

    def test_quality_gate_reports_failed_ci(self):
        result = self.run_gate_case(checks=[{"state": "FAILURE"}])
        self.assertIn("FAILED_CI", result.stdout)

    def test_quality_gate_reports_running_ci(self):
        result = self.run_gate_case(checks=[{"status": "IN_PROGRESS", "conclusion": None}])
        self.assertIn("RUNNING_CI", result.stdout)

    def test_quality_gate_reports_missing_ci(self):
        result = self.run_gate_case(checks=[])
        self.assertIn("MISSING_CI", result.stdout)

    def test_quality_gate_reports_missing_codex_review(self):
        result = self.run_gate_case(
            checks=[{"state": "SUCCESS"}], codex_review=False
        )
        self.assertIn("MISSING_CODEX_REVIEW", result.stdout)

    def test_quality_gate_accepts_pr_424_codex_summary_without_formal_review(self):
        summary = (
            '<!-- codex-pull-request-review-summary -->\n'
            '<!-- codex-review-state:v1 '
            '{"code_review":{"commit_sha":"head","has_any_findings":false,'
            '"has_unresolved_findings":false,"status":"completed"},'
            '"security_review":{"commit_sha":null,"has_any_findings":null,'
            '"has_unresolved_findings":null,"status":null}} -->\n'
            '<details><summary><strong>Codex Review Summary</strong>: '
            '✅ Completed</summary></details>'
        )
        result = self.run_gate_case(
            checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            codex_review=False,
            comments=[
                {
                    "author": {"login": "chatgpt-codex-connector[bot]"},
                    "body": summary,
                }
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SUCCESS", result.stdout)

    def test_quality_gate_rejects_untrusted_or_invalid_codex_summaries(self):
        cases = (
            ("someone", "head", "completed", False),
            ("chatgpt-codex-connector[bot]", "old-head", "completed", False),
            ("chatgpt-codex-connector[bot]", "head", "in_progress", False),
            ("chatgpt-codex-connector[bot]", "head", "completed", True),
        )
        for author, commit_sha, status, unresolved_findings in cases:
            with self.subTest(
                author=author,
                commit_sha=commit_sha,
                status=status,
                unresolved_findings=unresolved_findings,
            ):
                state = {
                    "code_review": {
                        "commit_sha": commit_sha,
                        "has_any_findings": unresolved_findings,
                        "has_unresolved_findings": unresolved_findings,
                        "status": status,
                    }
                }
                result = self.run_gate_case(
                    checks=[{"state": "SUCCESS"}],
                    codex_review=False,
                    comments=[
                        {
                            "author": {"login": author},
                            "body": "<!-- codex-review-state:v1 "
                            + json.dumps(state, separators=(",", ":"))
                            + " -->",
                        }
                    ],
                )
                self.assertIn("MISSING_CODEX_REVIEW", result.stdout)

    def test_quality_gate_skips_comments_and_reviews_with_null_authors(self):
        result = self.run_gate_case(
            checks=[{"state": "SUCCESS"}],
            reviews=[
                {"author": None, "commit": {"oid": "head"}, "state": "APPROVED"},
                {
                    "author": {"login": "codex"},
                    "commit": {"oid": "head"},
                    "state": "APPROVED",
                },
            ],
            comments=[{"author": None, "body": "ignored"}],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SUCCESS", result.stdout)

    def test_quality_gate_rejects_malformed_or_incomplete_codex_summary_json(self):
        bodies = (
            '<!-- codex-review-state:v1 {invalid json} -->',
            '<!-- codex-review-state:v1 null -->',
            '<!-- codex-review-state:v1 {} -->',
            '<!-- codex-review-state:v1 {"code_review":{}} -->',
            '<!-- codex-review-state:v1 '
            '{"code_review":{"commit_sha":"head","status":"completed"}} -->',
        )
        for body in bodies:
            with self.subTest(body=body):
                result = self.run_gate_case(
                    checks=[{"state": "SUCCESS"}],
                    codex_review=False,
                    comments=[
                        {
                            "author": {"login": "chatgpt-codex-connector[bot]"},
                            "body": body,
                        }
                    ],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("MISSING_CODEX_REVIEW", result.stdout)

    def test_quality_gate_reports_unresolved_review_thread(self):
        result = self.run_gate_case(
            checks=[{"state": "SUCCESS"}], unresolved=True
        )
        self.assertIn("UNRESOLVED_REVIEW", result.stdout)


    def test_hosted_review_gate_required_rules_are_verified(self):
        publish = str(ROOT / "scripts" / "publish-from-handoff.ps1").replace("'", "''")
        body = f"""
. '{publish}' -FunctionsOnly
$script:rules = @(
    [PSCustomObject]@{{ type = 'required_status_checks'; ruleset_source_type = 'Repository'; ruleset_source = 'owner/repo'; ruleset_id = 10; parameters = [PSCustomObject]@{{ required_status_checks = @(
        [PSCustomObject]@{{context = 'test'; integration_id = 42}}, [PSCustomObject]@{{context = 'codex-review-gate'; integration_id = 42}}
    ) }} }},
    [PSCustomObject]@{{ type = 'pull_request'; ruleset_id = 10; parameters = [PSCustomObject]@{{required_review_thread_resolution = $true}} }}
)
$script:bypass = @()
$script:enforcement = 'active'
$script:failure = $false
function Invoke-NativeChecked {{
    param($FilePath, $Arguments, $FailureMessage, [switch]$Quiet)
    if ($script:failure) {{ throw 'unavailable' }}
    if ($Arguments[1] -like '*/rules/branches/main*') {{ return (ConvertTo-Json -InputObject $script:rules -Depth 8 -Compress) }}
    if ($Arguments[1] -like '*/check-runs*') {{ return '{{"check_runs":[{{"name":"test","app":{{"slug":"github-actions","id":42}}}}]}}' }}
    if ($Arguments[1] -like '*/rulesets/10') {{ return (ConvertTo-Json -InputObject @{{enforcement=$script:enforcement;bypass_actors=$script:bypass}} -Depth 5 -Compress) }}
    throw 'unexpected API call'
}}
if (-not (Test-HostedReviewGateEnforced -Repository 'owner/repo')) {{ throw 'valid rules rejected' }}
$script:rules[0].parameters.required_status_checks[0].integration_id = 99
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'wrong CI source accepted' }}
$script:rules[0].parameters.required_status_checks[0].PSObject.Properties.Remove('integration_id')
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'unrestricted CI source accepted' }}
$script:rules[0].parameters.required_status_checks[0] | Add-Member -NotePropertyName integration_id -NotePropertyValue 42
$script:rules[0].parameters.required_status_checks[1].integration_id = 99
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'wrong source accepted' }}
$script:rules[0].parameters.required_status_checks[1].integration_id = 42
$script:rules[1].parameters.required_review_thread_resolution = $false
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'unresolved threads allowed' }}
$script:rules[1].parameters.required_review_thread_resolution = $true
$script:bypass = @([PSCustomObject]@{{actor_id=1}})
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'bypass accepted' }}
$script:bypass = @()
$script:enforcement = 'disabled'
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'disabled rules accepted' }}
$script:enforcement = 'active'
$script:failure = $true
if (Test-HostedReviewGateEnforced -Repository 'owner/repo') {{ throw 'unavailable rules accepted' }}
Write-Output 'RULES_OK'
"""
        result = self.run_script(body)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RULES_OK", result.stdout)

    def test_auto_merge_waits_locally_unless_remote_enforcement_is_verified(self):
        publish = str(ROOT / "scripts" / "publish-from-handoff.ps1").replace("'", "''")
        body = f"""
. '{publish}' -FunctionsOnly
$script:hosted = $true
$script:waited = 0
$script:merged = 0
$script:actualHead = 'head'
$script:draft = $false
$script:already = $false
function Test-HostedReviewGateEnforced {{ param($Repository) return $script:hosted }}
function Wait-PullRequestQualityGate {{ param($Number, $Repository, $ExpectedHeadSha) $script:waited++ }}
function Invoke-NativeChecked {{
    param($FilePath, $Arguments, $FailureMessage, [switch]$Quiet)
    if ($Arguments[1] -eq 'view') {{
        $request = if ($script:already) {{ @{{mergeMethod='SQUASH'}} }} else {{ $null }}
        return (ConvertTo-Json -InputObject @{{state='OPEN';isDraft=$script:draft;baseRefName='main';headRefOid=$script:actualHead;autoMergeRequest=$request}} -Compress)
    }}
    if ($Arguments[1] -eq 'merge') {{
        if ($Arguments -notcontains '--auto' -or $Arguments -notcontains '--squash' -or
            $Arguments -notcontains '--match-head-commit' -or $Arguments[-1] -ne 'head' -or
            $Arguments -contains '--admin') {{ throw 'unsafe merge arguments' }}
        $script:merged++
        return
    }}
    throw 'unexpected call'
}}
if ((Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head') -ne 'registered') {{ throw 'not registered' }}
if ($script:waited -ne 0 -or $script:merged -ne 1) {{ throw 'hosted gate waited locally' }}
$script:hosted = $false
if ((Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head') -ne 'registered') {{ throw 'local fallback failed' }}
if ($script:waited -ne 1 -or $script:merged -ne 2) {{ throw 'fallback skipped quality gate' }}
if ((Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head' -ExistingPr) -ne 'not_requested') {{ throw 'existing local PR changed' }}
$script:hosted = $true
$script:already = $true
if ((Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head' -ExistingPr) -ne 'already_enabled') {{ throw 'existing reservation not preserved' }}
$script:already = $false
$script:draft = $true
if ((Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head' -ExistingPr) -ne 'not_requested') {{ throw 'draft PR reserved' }}
$script:draft = $false
$script:actualHead = 'different'
$rejected = $false
try {{ Register-HandoffAutoMerge -Repository 'owner/repo' -Number 1 -ExpectedHeadSha 'head' }} catch {{ $rejected = $true }}
if (-not $rejected -or $script:merged -ne 2) {{ throw 'changed head accepted' }}
Write-Output 'REGISTRATION_OK'
"""
        result = self.run_script(body)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REGISTRATION_OK", result.stdout)


@unittest.skipUnless(WINDOWS_POWERSHELL, "Windows PowerShell 5.1 is required")
class WindowsPowerShell51Tests(unittest.TestCase):
    def test_windows_powershell_51_parses_all_scripts(self):
        command = """
if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) { exit 3 }
$failed = $false
Get-ChildItem -LiteralPath scripts -Filter *.ps1 -Recurse | ForEach-Object {
    $tokens = $null; $errors = $null
    [void][Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$tokens, [ref]$errors)
    if ($errors.Count -gt 0) { $failed = $true; $errors | ForEach-Object { Write-Error $_.Message } }
}
if ($failed) { exit 4 }
"""
        result = subprocess.run(
            [WINDOWS_POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
