[CmdletBinding()]
param([int]$PrNumber)

. (Join-Path $PSScriptRoot "common.ps1")

try {
    $repoRoot = Initialize-Workflow
    Assert-CleanWorktree

    if ($PrNumber -le 0) {
        $rawNumber = Read-Host "PR番号を入力してください"
        if (-not [int]::TryParse($rawNumber, [ref]$PrNumber) -or $PrNumber -le 0) {
            throw "正しいPR番号を入力してください。"
        }
    }

    $repository = Get-GitHubRepository
    $owner, $repo = $repository.nameWithOwner -split "/", 2
    $pr = Get-PullRequest -Number $PrNumber -Repository $repository.nameWithOwner

    if ($pr.state -ne "OPEN") { throw "PR #$($pr.number) はOPENではありません。" }
    [void](Wait-PullRequestQualityGate -Number $pr.number `
        -Repository $repository.nameWithOwner -ExpectedHeadSha $pr.headRefOid)
    $pr = Get-PullRequest -Number $PrNumber -Repository $repository.nameWithOwner
    if ($pr.mergeable -ne "MERGEABLE" -or $pr.mergeStateStatus -ne "CLEAN") {
        throw "PR #$($pr.number) は現在マージできません。mergeable=$($pr.mergeable), status=$($pr.mergeStateStatus)"
    }

    Write-Host "PR #$($pr.number) の検証に成功しました: $($pr.url)"
    if ($pr.isDraft) {
        Invoke-NativeChecked -FilePath "gh" -Arguments @("pr", "ready", [string]$pr.number, "--repo", $repository.nameWithOwner) -FailureMessage "PRをReady for reviewへ変更できませんでした。"
    }
    Invoke-NativeChecked -FilePath "gh" -Arguments @("pr", "merge", [string]$pr.number, "--repo", $repository.nameWithOwner, "--merge") -FailureMessage "PRのマージに失敗しました。"
    Invoke-NativeChecked -FilePath "git" -Arguments @("fetch", "origin", "main") -FailureMessage "マージ後のorigin/mainを取得できませんでした。"
    Invoke-NativeChecked -FilePath "git" -Arguments @("switch", "main") -FailureMessage "mainへ切り替えられませんでした。"
    Invoke-NativeChecked -FilePath "git" -Arguments @("pull", "--ff-only", "origin", "main") -FailureMessage "ローカルmainを同期できませんでした。"
    Assert-CleanWorktree

    $sha = Invoke-NativeChecked -FilePath "git" -Arguments @("rev-parse", "HEAD") -FailureMessage "mainの最新SHAを取得できませんでした。" -Quiet
    Write-Host "マージ完了: $($pr.url)"
    Write-Host "main: $(($sha | Select-Object -First 1).Trim())"
}
catch {
    Write-WorkflowError -ErrorRecord $_
    exit 1
}
