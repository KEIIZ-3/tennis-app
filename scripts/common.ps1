Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Set-WorkflowUtf8 {
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $global:OutputEncoding = [Console]::OutputEncoding
}

function Get-RepositoryRoot {
    param([string]$RepositoryRoot)

    if (-not [string]::IsNullOrWhiteSpace($RepositoryRoot)) {
        return (Resolve-Path -LiteralPath $RepositoryRoot).Path
    }
    return (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
}

function Add-GitHubCliToPath {
    $ghCommand = Get-Command gh -ErrorAction SilentlyContinue
    if ($null -eq $ghCommand) {
        $candidates = @(
            (Join-Path $env:ProgramFiles "GitHub CLI"),
            (Join-Path $env:LOCALAPPDATA "Programs\GitHub CLI")
        )
        foreach ($candidate in $candidates) {
            if (Test-Path (Join-Path $candidate "gh.exe")) {
                $env:PATH = "$candidate;$env:PATH"
                $ghCommand = Get-Command gh -ErrorAction SilentlyContinue
                break
            }
        }
    }
    if ($null -eq $ghCommand) {
        throw "GitHub CLI (gh) が見つかりません。インストールとPATHを確認してください。"
    }

    $ghDirectory = Split-Path -Parent $ghCommand.Source
    if (($env:PATH -split ";") -notcontains $ghDirectory) {
        $env:PATH = "$ghDirectory;$env:PATH"
    }
}

function Assert-CommandAvailable {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$InstallMessage
    )
    if ($null -eq (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw $InstallMessage
    }
}

function Invoke-NativeChecked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory = $true)][string]$FailureMessage,
        [switch]$Quiet
    )

    if ($Quiet) {
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            $output = & $FilePath @Arguments 2>&1
            $exitCode = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($exitCode -ne 0) {
            $details = ($output | Out-String).Trim()
            throw "$FailureMessage $details".Trim()
        }
        return $output
    }

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw $FailureMessage
    }
}

function Initialize-Workflow {
    param([switch]$RequireCodex, [string]$RepositoryRoot)

    Set-WorkflowUtf8
    Add-GitHubCliToPath
    Assert-CommandAvailable -Name "git" -InstallMessage "Gitが見つかりません。インストールとPATHを確認してください。"
    if ($RequireCodex) {
        Assert-CommandAvailable -Name "codex" -InstallMessage "Codex CLIが見つかりません。インストールとPATHを確認してください。"
    }

    $repoRoot = Get-RepositoryRoot -RepositoryRoot $RepositoryRoot
    Set-Location -LiteralPath $repoRoot
    Invoke-NativeChecked -FilePath "gh" -Arguments @("--version") -FailureMessage "GitHub CLIの確認に失敗しました。" -Quiet | Out-Null
    Invoke-NativeChecked -FilePath "gh" -Arguments @("auth", "status") -FailureMessage "GitHub CLIの認証に失敗しました。gh auth loginを実行してください。" -Quiet | Out-Null
    return $repoRoot
}

function Assert-CleanWorktree {
    $status = Invoke-NativeChecked -FilePath "git" -Arguments @("status", "--porcelain") -FailureMessage "Git状態の確認に失敗しました。" -Quiet
    if ($status) {
        throw "未コミット変更があります。変更を整理してから再実行してください。"
    }
}

function Sync-MainBranch {
    Invoke-NativeChecked -FilePath "git" -Arguments @("switch", "main") -FailureMessage "mainへの切り替えに失敗しました。" -Quiet | Out-Null
    Invoke-NativeChecked -FilePath "git" -Arguments @("fetch", "origin", "main") -FailureMessage "origin/mainの取得に失敗しました。" -Quiet | Out-Null
    Invoke-NativeChecked -FilePath "git" -Arguments @("pull", "--ff-only", "origin", "main") -FailureMessage "mainをfast-forward同期できませんでした。" -Quiet | Out-Null
}

function Initialize-WorkflowArtifacts {
    param([Parameter(Mandatory = $true)][string]$RepositoryRoot)

    $reportPath = Join-Path $RepositoryRoot "report.md"
    $repositoryKeyBytes = [System.Text.Encoding]::UTF8.GetBytes(
        [System.IO.Path]::GetFullPath($RepositoryRoot).ToUpperInvariant()
    )
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $repositoryKeyHash = $sha256.ComputeHash($repositoryKeyBytes)
    }
    finally {
        $sha256.Dispose()
    }
    $repositoryKey = [System.BitConverter]::ToString($repositoryKeyHash).Replace("-", "").Substring(0, 16).ToLowerInvariant()
    $artifactDirectory = Join-Path ([System.IO.Path]::GetTempPath()) "tennis-app-workflow-$repositoryKey"
    [System.IO.Directory]::CreateDirectory($artifactDirectory) | Out-Null
    $previousReportPath = Join-Path $artifactDirectory "report.previous.md"
    if (Test-Path -LiteralPath $reportPath -PathType Leaf) {
        Move-Item -LiteralPath $reportPath -Destination $previousReportPath -Force
    }
    foreach ($name in @("handoff.json", ".pr-body.md", ".codex-prompt.tmp")) {
        $path = Join-Path $RepositoryRoot $name
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            Remove-Item -LiteralPath $path -Force
        }
    }
}

function Get-OpenPullRequestHead {
    param([Parameter(Mandatory = $true)][int]$Number)

    $repository = (Get-GitHubRepository).nameWithOwner
    $json = Invoke-NativeChecked -FilePath "gh" -Arguments @(
        "pr", "view", [string]$Number, "--repo", $repository, "--json",
        "number,url,state,headRefName,headRefOid,headRepository"
    ) -FailureMessage "PR #${Number}を取得できませんでした。" -Quiet
    $pullRequest = (($json -join [Environment]::NewLine) | ConvertFrom-Json)
    if ($pullRequest.state -ne "OPEN") {
        throw "PR #${Number}はOPENではありません: $($pullRequest.state)"
    }
    if ([string]::IsNullOrWhiteSpace($pullRequest.headRefName)) {
        throw "PR #${Number}のhead branchを取得できませんでした。"
    }
    if ($null -eq $pullRequest.headRepository -or
        $pullRequest.headRepository.nameWithOwner -ne $repository) {
        throw "PR #${Number}のhead repositoryが現在のrepositoryと一致しません。"
    }
    return $pullRequest
}

function Sync-PullRequestBranch {
    param([Parameter(Mandatory = $true)][int]$Number)

    $pullRequest = Get-OpenPullRequestHead -Number $Number
    $branch = $pullRequest.headRefName
    Invoke-NativeChecked -FilePath "git" -Arguments @("check-ref-format", "--branch", $branch) `
        -FailureMessage "PR head branch名が不正です。" -Quiet | Out-Null
    Invoke-NativeChecked -FilePath "git" -Arguments @("fetch", "origin", $branch) `
        -FailureMessage "origin/$branch の取得に失敗しました。" -Quiet | Out-Null

    & git show-ref --verify --quiet "refs/heads/$branch"
    $localExists = $LASTEXITCODE -eq 0
    if ($localExists) {
        $upstream = @(& git for-each-ref --format="%(upstream)" "refs/heads/$branch")
        if ($LASTEXITCODE -ne 0 -or ($upstream -join "").Trim() -ne "refs/remotes/origin/$branch") {
            throw "ローカルbranch $branch のupstreamがorigin/$branchではありません。"
        }
        & git merge-base --is-ancestor "refs/heads/$branch" "refs/remotes/origin/$branch"
        if ($LASTEXITCODE -ne 0) {
            throw "ローカルbranch $branch はorigin/$branchへfast-forward同期できません。"
        }
        Invoke-NativeChecked -FilePath "git" -Arguments @("switch", $branch) `
            -FailureMessage "$branch への切り替えに失敗しました。" -Quiet | Out-Null
        Invoke-NativeChecked -FilePath "git" -Arguments @("merge", "--ff-only", "origin/$branch") `
            -FailureMessage "$branch をfast-forward同期できませんでした。" -Quiet | Out-Null
    }
    else {
        Invoke-NativeChecked -FilePath "git" -Arguments @(
            "switch", "-c", $branch, "--track", "origin/$branch"
        ) -FailureMessage "origin/$branch からローカルbranchを作成できませんでした。" -Quiet | Out-Null
    }

    $localHead = (& git rev-parse HEAD).Trim()
    $remoteHead = (& git rev-parse "refs/remotes/origin/$branch").Trim()
    if ($LASTEXITCODE -ne 0 -or $localHead -ne $remoteHead -or $localHead -ne $pullRequest.headRefOid) {
        throw "同期後のheadがPR #${Number}のheadと一致しません。"
    }
    return $pullRequest
}

function Get-PromptTemplate {
    param([Parameter(Mandatory = $true)][string]$Name)
    $path = Join-Path (Join-Path $PSScriptRoot "prompts") $Name
    if (-not (Test-Path -LiteralPath $path)) {
        throw "プロンプトテンプレートが見つかりません: $Name"
    }
    return Get-Content -Raw -Encoding utf8 -LiteralPath $path
}

function Read-ImprovementRequest {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $form = New-Object System.Windows.Forms.Form
    $form.Text = "Tennis-App 開発"
    $form.StartPosition = "CenterScreen"
    $form.Size = New-Object System.Drawing.Size(760, 560)
    $form.MinimumSize = New-Object System.Drawing.Size(600, 420)

    $label = New-Object System.Windows.Forms.Label
    $label.Text = "改善内容を入力してください"
    $label.AutoSize = $true
    $label.Location = New-Object System.Drawing.Point(12, 12)

    $textBox = New-Object System.Windows.Forms.TextBox
    $textBox.Multiline = $true
    $textBox.AcceptsReturn = $true
    $textBox.AcceptsTab = $true
    $textBox.ScrollBars = "Both"
    $textBox.WordWrap = $false
    $textBox.Font = New-Object System.Drawing.Font("Meiryo UI", 10)
    $textBox.Anchor = "Top,Bottom,Left,Right"
    $textBox.Location = New-Object System.Drawing.Point(12, 40)
    $textBox.Size = New-Object System.Drawing.Size(718, 425)

    $okButton = New-Object System.Windows.Forms.Button
    $okButton.Text = "開始"
    $okButton.DialogResult = [System.Windows.Forms.DialogResult]::OK
    $okButton.Anchor = "Bottom,Right"
    $okButton.Location = New-Object System.Drawing.Point(574, 478)
    $okButton.Size = New-Object System.Drawing.Size(75, 30)

    $cancelButton = New-Object System.Windows.Forms.Button
    $cancelButton.Text = "キャンセル"
    $cancelButton.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $cancelButton.Anchor = "Bottom,Right"
    $cancelButton.Location = New-Object System.Drawing.Point(655, 478)
    $cancelButton.Size = New-Object System.Drawing.Size(75, 30)

    $form.Controls.AddRange(@($label, $textBox, $okButton, $cancelButton))
    $form.AcceptButton = $okButton
    $form.CancelButton = $cancelButton
    $form.Add_Shown({ $textBox.Focus() })
    $result = $form.ShowDialog()
    $request = $textBox.Text
    $form.Dispose()

    if ($result -ne [System.Windows.Forms.DialogResult]::OK) {
        throw "作業をキャンセルしました。"
    }
    if ([string]::IsNullOrWhiteSpace($request)) {
        throw "改善内容が入力されていません。"
    }
    return $request.Trim()
}

function Get-GitHubRepository {
    $json = Invoke-NativeChecked -FilePath "gh" -Arguments @("repo", "view", "--json", "nameWithOwner") -FailureMessage "GitHubリポジトリ情報を取得できませんでした。" -Quiet
    return (($json -join [Environment]::NewLine) | ConvertFrom-Json)
}

function Get-PullRequest {
    param([Parameter(Mandatory = $true)][int]$Number, [Parameter(Mandatory = $true)][string]$Repository)
    $json = Invoke-NativeChecked -FilePath "gh" -Arguments @(
        "pr", "view", [string]$Number, "--repo", $Repository, "--json",
        "number,url,state,isDraft,headRefOid,mergeable,mergeStateStatus,reviewDecision,statusCheckRollup"
    ) -FailureMessage "PR #${Number}を取得できませんでした。" -Quiet
    return (($json -join [Environment]::NewLine) | ConvertFrom-Json)
}

function Get-PullRequestReviewState {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][int]$Number,
        [Parameter(Mandatory = $true)][string]$Repository
    )

    $owner, $repo = $Repository -split "/", 2
    $query = @'
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid
      reviews(first: 100) {
        nodes { author { login } state commit { oid } submittedAt }
        pageInfo { hasNextPage }
      }
      comments(first: 100) {
        nodes { author { login } body }
        pageInfo { hasNextPage }
      }
      reviewThreads(first: 100) {
        nodes { isResolved }
        pageInfo { hasNextPage }
      }
    }
  }
}
'@
    $json = Invoke-NativeChecked -FilePath "gh" -Arguments @(
        "api", "graphql", "-f", "query=$query", "-F", "owner=$owner",
        "-F", "repo=$repo", "-F", "number=$Number"
    ) -FailureMessage "PR #${Number}のレビュー状態を取得できませんでした。" -Quiet
    $pullRequest = (($json -join [Environment]::NewLine) | ConvertFrom-Json).data.repository.pullRequest
    if ($null -eq $pullRequest) {
        throw "PR #${Number}のレビュー状態を取得できませんでした。"
    }
    if ($pullRequest.reviews.pageInfo.hasNextPage -or $pullRequest.comments.pageInfo.hasNextPage -or $pullRequest.reviewThreads.pageInfo.hasNextPage) {
        throw "PR #${Number}のレビュー、コメント、または指摘が100件を超えています。GitHub上で確認してください。"
    }
    return $pullRequest
}

function Test-CodexReviewSummary {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$Comments,
        [Parameter(Mandatory = $true)][string]$ExpectedHeadSha
    )

    foreach ($comment in $Comments) {
        if ($null -eq $comment) {
            continue
        }
        $commentPropertyNames = @($comment.PSObject.Properties | ForEach-Object { $_.Name })
        if ($commentPropertyNames -notcontains "author" -or $null -eq $comment.author) {
            continue
        }
        $authorPropertyNames = @($comment.author.PSObject.Properties | ForEach-Object { $_.Name })
        if (
            $authorPropertyNames -notcontains "login" -or
            [string]$comment.author.login -notmatch '^(chatgpt-codex-connector|codex)(\[bot\])?$'
        ) {
            continue
        }
        $body = if ($commentPropertyNames -contains "body") { [string]$comment.body } else { "" }
        $match = [regex]::Match(
            $body,
            '<!--\s*codex-review-state:v1\s+(\{.*?\})\s*-->',
            [Text.RegularExpressions.RegexOptions]::Singleline
        )
        if (-not $match.Success) {
            continue
        }
        try {
            $summary = $match.Groups[1].Value | ConvertFrom-Json -ErrorAction Stop
        }
        catch {
            continue
        }
        if ($null -eq $summary) {
            continue
        }
        $summaryPropertyNames = @($summary.PSObject.Properties | ForEach-Object { $_.Name })
        if ($summaryPropertyNames -notcontains "code_review" -or $null -eq $summary.code_review) {
            continue
        }
        $codeReview = $summary.code_review
        $codeReviewPropertyNames = @($codeReview.PSObject.Properties | ForEach-Object { $_.Name })
        if (
            $codeReviewPropertyNames -contains "commit_sha" -and
            $codeReviewPropertyNames -contains "status" -and
            $codeReviewPropertyNames -contains "has_unresolved_findings" -and
            [string]$codeReview.commit_sha -eq $ExpectedHeadSha -and
            [string]$codeReview.status -eq "completed" -and
            $codeReview.has_unresolved_findings -is [bool] -and
            -not $codeReview.has_unresolved_findings
        ) {
            return $true
        }
    }
    return $false
}

function Get-PullRequestCheckSummary {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)]
        [AllowEmptyCollection()]
        [object[]]$Checks
    )

    $failedCount = 0
    $pendingCount = 0
    foreach ($check in $Checks) {
        $propertyNames = @($check.PSObject.Properties.Name)
        if ($propertyNames -contains "conclusion" -or $propertyNames -contains "status") {
            $status = if ($propertyNames -contains "status") { [string]$check.status } else { "" }
            $conclusion = if ($propertyNames -contains "conclusion") { [string]$check.conclusion } else { "" }
            if ($status -ne "COMPLETED") {
                $pendingCount++
            }
            elseif ($conclusion -notin @("SUCCESS", "NEUTRAL", "SKIPPED")) {
                $failedCount++
            }
        }
        elseif ($propertyNames -contains "state") {
            $state = [string]$check.state
            if ($state -in @("PENDING", "EXPECTED")) {
                $pendingCount++
            }
            elseif ($state -ne "SUCCESS") {
                $failedCount++
            }
        }
        else {
            $pendingCount++
        }
    }

    return [PSCustomObject]@{
        FailedCount = $failedCount
        PendingCount = $pendingCount
    }
}

function Wait-PullRequestQualityGate {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][int]$Number,
        [Parameter(Mandatory = $true)][string]$Repository,
        [Parameter(Mandatory = $true)][string]$ExpectedHeadSha,
        [ValidateRange(1, 3600)][int]$TimeoutSeconds = 900,
        [ValidateRange(1, 300)][int]$PollSeconds = 15
    )

    $deadline = [DateTimeOffset]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        $pr = Get-PullRequest -Number $Number -Repository $Repository
        $reviewState = Get-PullRequestReviewState -Number $Number -Repository $Repository
        if ($pr.state -ne "OPEN") { throw "PR #${Number}はOPENではありません。" }
        if ($reviewState.headRefOid -ne $ExpectedHeadSha) {
            throw "PR #${Number}のhead commitが品質確認開始時から変更されました。"
        }
        if ($pr.reviewDecision -eq "CHANGES_REQUESTED") {
            throw "PR #${Number}には変更要求が残っています。"
        }

        $unresolved = @($reviewState.reviewThreads.nodes | Where-Object { -not $_.isResolved })
        $codexReviews = @($reviewState.reviews.nodes | Where-Object {
            $null -ne $_ -and
            @($_.PSObject.Properties | ForEach-Object { $_.Name }) -contains "author" -and
            $null -ne $_.author -and
            @($_.author.PSObject.Properties | ForEach-Object { $_.Name }) -contains "login" -and
            [string]$_.author.login -match '^(chatgpt-codex-connector|codex)(\[bot\])?$' -and
            @($_.PSObject.Properties | ForEach-Object { $_.Name }) -contains "commit" -and
            $null -ne $_.commit -and
            @($_.commit.PSObject.Properties | ForEach-Object { $_.Name }) -contains "oid" -and
            $_.commit.oid -eq $ExpectedHeadSha -and
            @($_.PSObject.Properties | ForEach-Object { $_.Name }) -contains "state" -and
            $_.state -ne "DISMISSED"
        })
        $hasCodexReviewSummary = Test-CodexReviewSummary -Comments @($reviewState.comments.nodes) -ExpectedHeadSha $ExpectedHeadSha
        $checks = @($pr.statusCheckRollup)
        $checkSummary = Get-PullRequestCheckSummary -Checks $checks
        if ($checkSummary.FailedCount -gt 0) {
            throw "PR #${Number}のCIに失敗したチェックがあります。"
        }

        if ($unresolved.Count -gt 0) {
            throw "PR #${Number}に未解決のレビュー指摘が$($unresolved.Count)件あります。"
        }
        if (($codexReviews.Count -gt 0 -or $hasCodexReviewSummary) -and $checks.Count -gt 0 -and $checkSummary.PendingCount -eq 0) {
            return $pr
        }
        if ([DateTimeOffset]::UtcNow -ge $deadline) {
            $reasons = New-Object System.Collections.Generic.List[string]
            if ($codexReviews.Count -eq 0 -and -not $hasCodexReviewSummary) { $reasons.Add("最新head commitに対するCodexレビューが未完了") }
            if ($checks.Count -eq 0) { $reasons.Add("CIチェックを取得できない") }
            elseif ($checkSummary.PendingCount -gt 0) { $reasons.Add("CIが未完了") }
            throw "PR #${Number}の品質確認がタイムアウトしました: $($reasons -join '、')"
        }
        Start-Sleep -Seconds $PollSeconds
    } while ($true)
}

function Assert-LocalArtifactsIgnored {
    foreach ($name in @("report.md", "handoff.json", ".pr-body.md", ".codex-prompt.tmp")) {
        & git check-ignore --quiet -- $name
        if ($LASTEXITCODE -ne 0) {
            throw "$name が.gitignoreに登録されていません。"
        }
    }
}

function Get-DiffLineCounts {
    [CmdletBinding()]
    param(
        [string[]]$Arguments = @(),
        [string[]]$Paths = @(),
        [switch]$IgnoreCrAtEol,
        [switch]$AllowDifferencesExitCode
    )

    $gitArguments = @("diff") + $Arguments + @("--numstat")
    if ($IgnoreCrAtEol) {
        $gitArguments += "--ignore-cr-at-eol"
    }
    $gitArguments += @("--") + $Paths
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $output = @(& git @gitArguments 2>&1)
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($exitCode -ne 0 -and -not ($AllowDifferencesExitCode -and $exitCode -eq 1)) {
        throw "The diff size could not be inspected. $(($output | Out-String).Trim())".Trim()
    }

    $counts = @{}
    foreach ($line in $output) {
        $fields = @($line -split "`t")
        if ($fields.Count -ge 3 -and $fields[0] -match '^\d+$' -and $fields[1] -match '^\d+$') {
            $counts[$fields[2]] = [int64]$fields[0] + [int64]$fields[1]
        }
    }
    return $counts
}

function Assert-DiffQuality {
    [CmdletBinding()]
    param(
        [string[]]$Arguments = @(),
        [string[]]$Paths = @(),
        [string]$Label = "Diff",
        [switch]$AllowDifferencesExitCode,
        [switch]$AllowEolOnlyNormalization
    )

    $checkArguments = @("-c", "core.whitespace=cr-at-eol", "diff") +
        $Arguments + @("--check", "--") + $Paths
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $checkOutput = @(& git @checkArguments 2>&1)
        $checkExitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    $details = (($checkOutput | Where-Object { $_ -notmatch '^warning: ' }) | Out-String).Trim()
    if (($checkExitCode -ne 0 -and -not ($AllowDifferencesExitCode -and $checkExitCode -eq 1)) -or
        -not [string]::IsNullOrWhiteSpace($details)) {
        throw "$Label quality check failed (trailing whitespace or conflict marker). $details".Trim()
    }

    $normalCounts = Get-DiffLineCounts -Arguments $Arguments -Paths $Paths `
        -AllowDifferencesExitCode:$AllowDifferencesExitCode
    $crIgnoredCounts = Get-DiffLineCounts -Arguments $Arguments -Paths $Paths `
        -IgnoreCrAtEol -AllowDifferencesExitCode:$AllowDifferencesExitCode
    foreach ($path in $normalCounts.Keys) {
        $normal = [int64]$normalCounts[$path]
        $ignored = if ($crIgnoredCounts.ContainsKey($path)) { [int64]$crIgnoredCounts[$path] } else { 0 }
        if ($normal -ge 200 -and $ignored -le [Math]::Max(20, [Math]::Floor($normal * 0.2))) {
            if ($AllowEolOnlyNormalization -and $ignored -eq 0) {
                continue
            }
            throw "EOL normalization suspected: $path (normal diff lines: $normal; CR-at-EOL ignored diff lines: $ignored)."
        }
    }
}

function Assert-WorkingTreeDiffQuality {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$RepositoryRoot,
        [Parameter(Mandatory = $true)][object[]]$Files,
        [switch]$AllowEolOnlyNormalization
    )

    $repoRoot = (Resolve-Path -LiteralPath $RepositoryRoot).Path
    $repoPrefix = $repoRoot.TrimEnd([IO.Path]::DirectorySeparatorChar) +
        [IO.Path]::DirectorySeparatorChar
    Push-Location -LiteralPath $repoRoot
    try {
        $nullDevice = if ([IO.Path]::DirectorySeparatorChar -eq '\') { "NUL" } else { "/dev/null" }
        $trackedFiles = New-Object System.Collections.Generic.List[string]
        foreach ($file in $Files) {
            if ($file -isnot [string] -or [string]::IsNullOrWhiteSpace($file)) {
                throw "Every files entry must be a non-empty string."
            }
            $relativePath = $file.Trim().Replace('\', '/')
            if ([IO.Path]::IsPathRooted($relativePath) -or
                ($relativePath -split '/') -contains ".." -or
                $relativePath.StartsWith(":") -or
                $relativePath.IndexOfAny(@('*', '?', '[')) -ge 0) {
                throw "Unsafe files entry: $file"
            }
            $candidatePath = [IO.Path]::GetFullPath((Join-Path $repoRoot $relativePath))
            if (-not $candidatePath.StartsWith($repoPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Files outside the repository are not allowed: $file"
            }
            $tracked = @(& git ls-files -- $relativePath)
            if ($LASTEXITCODE -ne 0) {
                throw "The working tree file state could not be inspected: $relativePath"
            }
            if ($tracked.Count -gt 0) {
                $trackedFiles.Add($relativePath)
            }
            elseif (Test-Path -LiteralPath $candidatePath -PathType Leaf) {
                Assert-DiffQuality -Arguments @("--no-index") -Paths @($nullDevice, $relativePath) `
                    -Label "Working tree diff" -AllowDifferencesExitCode
            }
        }
        if ($trackedFiles.Count -gt 0) {
            Assert-DiffQuality -Arguments @("HEAD") -Paths $trackedFiles.ToArray() `
                -Label "Working tree diff" -AllowEolOnlyNormalization:$AllowEolOnlyNormalization
        }
    }
    finally {
        Pop-Location
    }
}

function Write-WorkflowError {
    param([Parameter(Mandatory = $true)]$ErrorRecord)
    Write-Host "エラー: $($ErrorRecord.Exception.Message)" -ForegroundColor Red
}
