param(
    [ValidateSet("all", "guoke_lowcarbon", "research_subscription")]
    [string]$Account = "all",
    [switch]$SkipCollections,
    [switch]$Confirm,
    [switch]$Status,
    [string]$ParallelRoot,
    [string]$ResumeGuokeRun,
    [string]$ResumeResearchRun
)

$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$RepoRoot = Split-Path -Parent $PSScriptRoot
$RuntimeConfig = Join-Path $RepoRoot "config\windows_runtime.json"
if (-not (Test-Path -LiteralPath $RuntimeConfig -PathType Leaf)) {
    throw "Windows runtime is not configured. Run scripts\Initialize_WeChat_Drafts.ps1 once."
}
$Runtime = Get-Content -LiteralPath $RuntimeConfig -Raw -Encoding UTF8 | ConvertFrom-Json
$Python = [string]$Runtime.python_executable
if (-not $Python -or -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Configured Python executable is missing: $Python. Re-run scripts\Initialize_WeChat_Drafts.ps1."
}
if ($Runtime.opencode_cli_path) {
    $OpenCode = [string]$Runtime.opencode_cli_path
    if (-not (Test-Path -LiteralPath $OpenCode -PathType Leaf)) {
        throw "Configured OpenCode CLI executable is missing: $OpenCode. Re-run scripts\Initialize_WeChat_Drafts.ps1."
    }
    $env:OPENCODE_CLI_PATH = $OpenCode
}

$Arguments = @()
if ($Account -ne "all") { $Arguments += @("--account", $Account) }
if ($SkipCollections) { $Arguments += "--skip-collections" }
if ($Confirm) { $Arguments += "--confirm" }
if ($Status) { $Arguments += "--status" }
if ($ParallelRoot) { $Arguments += @("--parallel-root", $ParallelRoot) }
if ($ResumeGuokeRun) { $Arguments += @("--resume-guoke-run", $ResumeGuokeRun) }
if ($ResumeResearchRun) { $Arguments += @("--resume-research-run", $ResumeResearchRun) }

Write-Host "============================================================"
Write-Host ("WeChat 独立草稿运行器 (Account={0})" -f $Account)
Write-Host "运行边界: 仅创建/保存/回读验证草稿；不会发布或群发"
Write-Host "共享协调器: SQLite WAL | 每账号独立运行实例"
Write-Host "============================================================"
& $Python -X utf8 (Join-Path $PSScriptRoot "parallel_launcher.py") @Arguments
$Code = $LASTEXITCODE
if ($null -eq $Code) { $Code = 2 }
exit [int]$Code
