[CmdletBinding()]
param(
    [switch]$FunctionsOnly,
    [ValidateRange(1, [int]::MaxValue)][int]$PrNumber,
    [string]$RepositoryRoot
)

. (Join-Path $PSScriptRoot "common.ps1")

function Assert-StagedDiffQuality {
    [CmdletBinding()]
    param([switch]$AllowEolOnlyNormalization)

    Assert-DiffQuality -Arguments @("--cached") -Label "Staged diff" `
        -AllowEolOnlyNormalization:$AllowEolOnlyNormalization
}

function Invoke-HandoffStaging {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$RepositoryRoot,
        [Parameter(Mandatory = $true)][object[]]$Files,
        [switch]$AllowEolOnlyNormalization,
        [scriptblock]$BeforeStage
    )

    $repoRoot = (Resolve-Path -LiteralPath $RepositoryRoot).Path
    $repoPrefix = $repoRoot.TrimEnd([IO.Path]::DirectorySeparatorChar) +
        [IO.Path]::DirectorySeparatorChar
    $forbiddenArtifacts = @("report.md", "handoff.json", ".pr-body.md", ".codex-prompt.tmp")
    $validatedFiles = New-Object System.Collections.Generic.List[string]
    $seenFiles = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    $previousIndex = [Environment]::GetEnvironmentVariable("GIT_INDEX_FILE", "Process")

    # Never inherit an index belonging to the caller's repository. This is
    # especially important when tests invoke this function for a temporary
    # repository from a checked-out GitHub Actions workspace.
    Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
    Push-Location -LiteralPath $repoRoot
    try {
        foreach ($file in $Files) {
            if ($file -isnot [string] -or [string]::IsNullOrWhiteSpace($file)) {
                throw "Every files entry must be a non-empty string."
            }

            $relativePath = $file.Trim().Replace('\', '/')
            if ([IO.Path]::IsPathRooted($relativePath)) {
                throw "Absolute paths are not allowed: $file"
            }
            if (($relativePath -split '/') -contains "..") {
                throw "Parent path segments are not allowed: $file"
            }
            if ($relativePath.StartsWith(":") -or $relativePath.IndexOfAny(@('*', '?', '[')) -ge 0) {
                throw "Git pathspec syntax is not allowed: $file"
            }
            if ($forbiddenArtifacts -contains $relativePath) {
                throw "Local workflow artifacts cannot be published: $file"
            }

            $candidatePath = [IO.Path]::GetFullPath((Join-Path $repoRoot $relativePath))
            if (-not $candidatePath.StartsWith($repoPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Files outside the repository are not allowed: $file"
            }
            if (Test-Path -LiteralPath $candidatePath -PathType Container) {
                throw "Directory entries are not allowed: $file"
            }
            if (-not $seenFiles.Add($relativePath)) {
                throw "Duplicate files entry: $file"
            }

            $trackedPaths = @(& git ls-files -- $relativePath)
            if ($LASTEXITCODE -ne 0) {
                throw "The tracked file state could not be inspected: $file"
            }
            $isTracked = $trackedPaths.Count -gt 0
            if ($isTracked) {
                & git diff --quiet -- $relativePath
                if ($LASTEXITCODE -eq 0) {
                    throw "The specified tracked file has no working tree change: $file"
                }
                if ($LASTEXITCODE -ne 1) {
                    throw "The working tree change could not be inspected: $file"
                }
            }
            elseif (-not (Test-Path -LiteralPath $candidatePath -PathType Leaf)) {
                throw "The specified path is neither a file nor a tracked deletion: $file"
            }
            $validatedFiles.Add($relativePath)
        }

        & git diff --cached --quiet --
        if ($LASTEXITCODE -ne 0) {
            throw "The index already contains staged changes. Clear them before publishing."
        }

        # A path-scoped git add can stage only one side of a rename. Inspect the
        # complete working tree through a disposable index so both rename paths
        # are visible without changing the repository's real index.
        $temporaryIndex = Join-Path ([IO.Path]::GetTempPath()) (
            "tennis-handoff-index-{0}" -f [Guid]::NewGuid().ToString("N")
        )
        try {
            [Environment]::SetEnvironmentVariable("GIT_INDEX_FILE", $temporaryIndex, "Process")
            Invoke-NativeChecked -FilePath "git" -Arguments @("read-tree", "HEAD") `
                -FailureMessage "The temporary Git index could not be initialized."
            Invoke-NativeChecked -FilePath "git" -Arguments @("add", "-A", "--", ".") `
                -FailureMessage "The working tree could not be inspected for renames."
            $workingTreeChanges = @(& git diff --cached --name-status --find-renames --)
            if ($LASTEXITCODE -ne 0) {
                throw "The working tree rename list could not be read."
            }
            foreach ($change in $workingTreeChanges) {
                $fields = @($change -split "`t")
                if ($fields.Count -eq 3 -and $fields[0].StartsWith("R")) {
                    $oldListed = $seenFiles.Contains($fields[1])
                    $newListed = $seenFiles.Contains($fields[2])
                    if ($oldListed -xor $newListed) {
                        throw "Both the old and new path of a rename must be listed in handoff files."
                    }
                }
            }
        }
        finally {
            # Removing the variable is required here. Restoring a null value
            # with SetEnvironmentVariable leaves an empty variable on Unix,
            # and the following git add then has no writable index path.
            Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
            if (Test-Path -LiteralPath $temporaryIndex -PathType Leaf) {
                Remove-Item -LiteralPath $temporaryIndex -Force
            }
        }

        if ($BeforeStage) {
            & $BeforeStage
        }

        $addArguments = @("add", "-A", "--") + $validatedFiles.ToArray()
        $stagingStarted = $false
        try {
            Invoke-NativeChecked -FilePath "git" -Arguments $addArguments `
                -FailureMessage "The allowed files could not be staged."
            $stagingStarted = $true

            # --no-renames keeps the final allowlist comparison path-for-path after
            # the complete-working-tree rename validation above.
            $stagedFiles = @(& git diff --cached --name-only --no-renames --)
            if ($LASTEXITCODE -ne 0) {
                throw "The staged file list could not be read."
            }
            $expectedFiles = @($validatedFiles | Sort-Object)
            $actualFiles = @($stagedFiles | ForEach-Object { $_.Replace('\', '/') } | Sort-Object)
            if (($expectedFiles -join "`n") -cne ($actualFiles -join "`n")) {
                throw "The staged files do not match the handoff allowlist."
            }

            Assert-StagedDiffQuality -AllowEolOnlyNormalization:$AllowEolOnlyNormalization
            return $validatedFiles.ToArray()
        }
        catch {
            if ($stagingStarted) {
                # The index was verified clean above. Restore only the paths this
                # function staged; --worktree is intentionally omitted.
                & git restore --staged -- $validatedFiles.ToArray() 2>$null
                if ($LASTEXITCODE -ne 0) {
                    throw "Quality gate failed and the staged index could not be restored safely. $($_.Exception.Message)"
                }
            }
            throw
        }
    }
    finally {
        Pop-Location
        if ($null -ne $previousIndex) {
            [Environment]::SetEnvironmentVariable("GIT_INDEX_FILE", $previousIndex, "Process")
        }
        else {
            Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
        }
    }
}

function Test-HostedReviewGateEnforced {
    [CmdletBinding()]
    param([Parameter(Mandatory = $true)][string]$Repository)

    try {
        # Only active rules for main are returned by this endpoint. Refuse
        # early registration when evidence is missing or incomplete.
        $rawRules = Invoke-NativeChecked -FilePath "gh" -Arguments @(
            "api", "repos/$Repository/rules/branches/main?per_page=100"
        ) -FailureMessage "Unable to read active main rules." -Quiet
        $rules = @(($rawRules -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop)
        if ($rules.Count -eq 0 -or $rules.Count -ge 100) { return $false }

        # Determine the expected GitHub Actions app ID from the existing CI
        # check, rather than trusting an arbitrary status source.
        $rawChecks = Invoke-NativeChecked -FilePath "gh" -Arguments @(
            "api", "repos/$Repository/commits/main/check-runs?check_name=test&per_page=100"
        ) -FailureMessage "Unable to identify the CI check source." -Quiet
        $checks = ($rawChecks -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
        $appIds = @($checks.check_runs | Where-Object {
            $null -ne $_.app -and $_.app.slug -eq "github-actions" -and $_.name -eq "test"
        } | ForEach-Object { [long]$_.app.id } | Select-Object -Unique)
        if ($appIds.Count -ne 1 -or $appIds[0] -le 0) { return $false }

        foreach ($rule in $rules) {
            if ($null -eq $rule -or $rule.type -ne "required_status_checks" -or
                $rule.ruleset_source_type -ne "Repository" -or $rule.ruleset_source -ne $Repository) {
                continue
            }
            $required = @($rule.parameters.required_status_checks)
            $hasCI = @($required | Where-Object {
                $_.context -eq "test" -and
                $_.PSObject.Properties.Name -contains "integration_id" -and
                $null -ne $_.integration_id -and [long]$_.integration_id -eq $appIds[0]
            }).Count -gt 0
            $hasReviewGate = @($required | Where-Object {
                $_.context -eq "codex-review-gate" -and
                $_.PSObject.Properties.Name -contains "integration_id" -and
                $null -ne $_.integration_id -and [long]$_.integration_id -eq $appIds[0]
            }).Count -gt 0
            if (-not ($hasCI -and $hasReviewGate)) { continue }

            # Require GitHub's native conversation-resolution rule as well,
            # because it protects against new unresolved threads between
            # hosted status evaluations.
            $threadRule = @($rules | Where-Object {
                $_.type -eq "pull_request" -and $_.ruleset_id -eq $rule.ruleset_id -and
                $_.parameters.PSObject.Properties.Name -contains "required_review_thread_resolution" -and
                $_.parameters.required_review_thread_resolution -is [bool] -and
                $_.parameters.required_review_thread_resolution
            })
            if ($threadRule.Count -eq 0) { continue }

            $rawRuleset = Invoke-NativeChecked -FilePath "gh" -Arguments @(
                "api", "repos/$Repository/rulesets/$($rule.ruleset_id)"
            ) -FailureMessage "Unable to verify main ruleset enforcement." -Quiet
            $ruleset = ($rawRuleset -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
            if ($ruleset.enforcement -eq "active" -and
                $ruleset.PSObject.Properties.Name -contains "bypass_actors" -and
                $ruleset.bypass_actors -is [System.Array] -and $ruleset.bypass_actors.Count -eq 0) {
                return $true
            }
        }
    }
    catch {
        Write-Warning "GitHub-hosted review enforcement could not be verified. Using the existing local policy."
    }
    return $false
}

function Register-HandoffAutoMerge {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$Repository,
        [Parameter(Mandatory = $true)][int]$Number,
        [Parameter(Mandatory = $true)][string]$ExpectedHeadSha,
        [switch]$ExistingPr
    )

    $hosted = Test-HostedReviewGateEnforced -Repository $Repository
    if (-not $hosted) {
        if ($ExistingPr) { return "not_requested" }
        # Preserve the previous fail-closed workflow until the hosted gate
        # is demonstrably required by GitHub.
        [void](Wait-PullRequestQualityGate -Number $Number -Repository $Repository -ExpectedHeadSha $ExpectedHeadSha)
    }

    $rawPr = Invoke-NativeChecked -FilePath "gh" -Arguments @(
        "pr", "view", [string]$Number, "--repo", $Repository, "--json",
        "state,isDraft,baseRefName,headRefOid,autoMergeRequest"
    ) -FailureMessage "Unable to verify the pull request before auto-merge." -Quiet
    $pr = ($rawPr -join [Environment]::NewLine) | ConvertFrom-Json -ErrorAction Stop
    if ($pr.headRefOid -ne $ExpectedHeadSha -or $pr.state -ne "OPEN" -or $pr.baseRefName -ne "main") {
        throw "PR #$Number changed or no longer targets main; auto-merge was not registered."
    }
    if ($pr.isDraft -ne $false) {
        if ($ExistingPr) { return "not_requested" }
        throw "The pull request is not ready for review."
    }
    if ($null -ne $pr.autoMergeRequest) { return "already_enabled" }

    # No --admin, no direct merge, no branch deletion. GitHub enforces its
    # required checks before executing the native auto-merge request.
    Invoke-NativeChecked -FilePath "gh" -Arguments @(
        "pr", "merge", [string]$Number, "--repo", $Repository,
        "--auto", "--squash", "--match-head-commit", $ExpectedHeadSha
    ) -FailureMessage "Auto-merge could not be enabled for the PR." | Out-Host
    return "registered"
}

if ($FunctionsOnly) {
    return
}

$handoffPath = $null
$prBodyPath = $null
$published = $false

try {
    Set-WorkflowUtf8
    Add-GitHubCliToPath
    Assert-CommandAvailable -Name "git" -InstallMessage "Git was not found. Check the installation and PATH."
    $repoRoot = Get-RepositoryRoot -RepositoryRoot $RepositoryRoot
    Set-Location -LiteralPath $repoRoot
    Invoke-NativeChecked -FilePath "gh" -Arguments @("--version") `
        -FailureMessage "GitHub CLI validation failed."
    Invoke-NativeChecked -FilePath "gh" -Arguments @("auth", "status") `
        -FailureMessage "GitHub CLI authentication failed. Run gh auth login."
    $handoffPath = Join-Path $repoRoot "handoff.json"
    $prBodyPath = Join-Path $repoRoot ".pr-body.md"

    if (-not (Test-Path -LiteralPath $handoffPath -PathType Leaf)) {
        throw "handoff.json was not found."
    }

    try {
        $handoff = Get-Content -Raw -Encoding utf8 -LiteralPath $handoffPath |
            ConvertFrom-Json -ErrorAction Stop
    }
    catch {
        throw "handoff.json is not valid JSON: $($_.Exception.Message)"
    }

    foreach ($name in @("branch", "files", "commit_message", "pr_title", "pr_body")) {
        if ($handoff.PSObject.Properties.Name -notcontains $name) {
            throw "handoff.json is missing a required property: $name"
        }
    }

    foreach ($name in @("branch", "commit_message", "pr_title", "pr_body")) {
        if ($handoff.$name -isnot [string] -or [string]::IsNullOrWhiteSpace($handoff.$name)) {
            throw "handoff.json property $name must be a non-empty string."
        }
    }

    if ($handoff.files -isnot [System.Array] -or $handoff.files.Count -eq 0) {
        throw "handoff.json property files must be a non-empty array."
    }

    $existingPrMode = $PSBoundParameters.ContainsKey("PrNumber")
    if ($existingPrMode) {
        if ($handoff.PSObject.Properties.Name -notcontains "publish_mode" -or
            $handoff.publish_mode -ne "existing_pr" -or
            $handoff.PSObject.Properties.Name -notcontains "pr_number" -or
            [int]$handoff.pr_number -ne $PrNumber) {
            throw "handoff.json does not match existing PR mode for PR #${PrNumber}."
        }
        $pullRequest = Get-OpenPullRequestHead -Number $PrNumber
        if ($handoff.branch.Trim() -ne $pullRequest.headRefName) {
            throw "handoff branch does not match PR #${PrNumber} head branch."
        }
        $currentBranch = (& git branch --show-current).Trim()
        if ($LASTEXITCODE -ne 0 -or $currentBranch -ne $pullRequest.headRefName) {
            throw "The current branch does not match PR #${PrNumber} head branch."
        }
        $previousHead = $pullRequest.headRefOid
    }
    elseif (($handoff.PSObject.Properties.Name -contains "publish_mode" -and
        $handoff.publish_mode -eq "existing_pr") -or
        $handoff.PSObject.Properties.Name -contains "pr_number") {
        throw "Existing PR handoff requires the explicit -PrNumber parameter."
    }

    $branch = $handoff.branch.Trim()
    if (-not $existingPrMode -and $branch -notmatch '^agent/[a-z0-9]+(?:-[a-z0-9]+)*$') {
        throw "branch must start with agent/ and use lowercase kebab-case."
    }
    Invoke-NativeChecked -FilePath "git" -Arguments @("check-ref-format", "--branch", $branch) `
        -FailureMessage "The branch name is not valid for Git."

    $allowEolOnlyNormalization = (
        $handoff.PSObject.Properties.Name -contains "eol_normalization" -and
        $handoff.eol_normalization -eq $true
    )
    if ($existingPrMode) {
        [void](Invoke-HandoffStaging -RepositoryRoot $repoRoot -Files @($handoff.files) `
            -AllowEolOnlyNormalization:$allowEolOnlyNormalization)
    }
    else {
        [void](Invoke-HandoffStaging -RepositoryRoot $repoRoot -Files @($handoff.files) `
            -AllowEolOnlyNormalization:$allowEolOnlyNormalization -BeforeStage {
            Invoke-NativeChecked -FilePath "git" -Arguments @("switch", "-c", $branch) `
                -FailureMessage "The work branch could not be created."
        })
    }

    Invoke-NativeChecked -FilePath "git" -Arguments @("commit", "-m", $handoff.commit_message.Trim()) `
        -FailureMessage "The commit failed."
    if ($existingPrMode) {
        Invoke-NativeChecked -FilePath "git" -Arguments @("push", "origin", $branch) `
            -FailureMessage "The existing PR branch push failed."
    }
    else {
        Invoke-NativeChecked -FilePath "git" -Arguments @("push", "-u", "origin", $branch) `
            -FailureMessage "The push failed."
    }

    $commitSha = (& git rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($commitSha)) {
        throw "The latest commit SHA could not be read."
    }

    if ($existingPrMode) {
        $updatedPullRequest = Get-OpenPullRequestHead -Number $PrNumber
        if ($updatedPullRequest.headRefName -ne $branch -or
            $updatedPullRequest.headRefOid -ne $commitSha -or
            $updatedPullRequest.headRefOid -eq $previousHead) {
            throw "PR #${PrNumber} head SHA was not updated to the pushed commit."
        }
        $prUrl = $updatedPullRequest.url
        $publishedPrNumber = [string]$PrNumber
    }
    else {
        [IO.File]::WriteAllText(
            $prBodyPath,
            $handoff.pr_body,
            [Text.UTF8Encoding]::new($false)
        )
        $prOutput = & gh pr create --draft --title $handoff.pr_title.Trim() --body-file $prBodyPath
        if ($LASTEXITCODE -ne 0) {
            throw "Draft PR creation failed."
        }
        $prUrl = ($prOutput | Select-Object -Last 1).Trim()
        if ([string]::IsNullOrWhiteSpace($prUrl)) {
            throw "The Draft PR URL was not returned."
        }
        Invoke-NativeChecked -FilePath "gh" -Arguments @("pr", "ready", $prUrl) `
            -FailureMessage "The Draft PR could not be marked ready for review."
        $publishedPrNumber = [IO.Path]::GetFileName($prUrl.TrimEnd('/'))
    }
    $repository = Get-GitHubRepository
    $autoMergeResult = Register-HandoffAutoMerge -Repository $repository.nameWithOwner `
        -Number ([int]$publishedPrNumber) -ExpectedHeadSha $commitSha -ExistingPr:$existingPrMode
    $reportPath = Join-Path $repoRoot "report.md"
    if (Test-Path -LiteralPath $reportPath -PathType Leaf) {
        $report = Get-Content -Raw -Encoding utf8 -LiteralPath $reportPath
        $report = $report.Replace("{{PR_NUMBER}}", $publishedPrNumber)
        $report = $report.Replace("{{PR_URL}}", $prUrl)
        $report = $report.Replace("{{COMMIT_SHA}}", $commitSha)
        [IO.File]::WriteAllText($reportPath, $report, [Text.UTF8Encoding]::new($false))
    }

    if ($existingPrMode) {
        Write-Host "Existing PR updated: $prUrl" -ForegroundColor Green
    }
    if ($autoMergeResult -in @("registered", "already_enabled")) {
        Write-Host "Auto-merge enabled: $prUrl" -ForegroundColor Green
    }
    elseif (-not $existingPrMode) {
        throw "Auto-merge was not registered for the new pull request."
    }
    if (Test-Path -LiteralPath $reportPath -PathType Leaf) {
        Write-Host ""
        Get-Content -Raw -Encoding utf8 -LiteralPath $reportPath
    }
    $published = $true
}
catch {
    Write-WorkflowError -ErrorRecord $_
    exit 1
}
finally {
    if ($published -and $prBodyPath -and (Test-Path -LiteralPath $prBodyPath)) {
        Remove-Item -LiteralPath $prBodyPath -Force
    }
    if ($published -and $handoffPath -and (Test-Path -LiteralPath $handoffPath)) {
        Remove-Item -LiteralPath $handoffPath -Force
    }
}
