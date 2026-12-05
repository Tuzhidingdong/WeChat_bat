param(
    [ValidateSet("manual", "scheduled", "preflight", "collect")]
    [string]$Mode = "manual",
    [ValidateSet("all", "guoke_lowcarbon", "research_subscription")]
    [string]$Account = "all",
    [switch]$SkipCollections,
    [AllowEmptyString()][string]$ResumeRun
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "Resolve_OpenCode_CLI.ps1")
$HasResumeRun = $PSBoundParameters.ContainsKey("ResumeRun")
if ($HasResumeRun -and [string]::IsNullOrWhiteSpace($ResumeRun)) {
    throw "--ResumeRun requires a non-empty run ID."
}
if ($HasResumeRun -and ($Account -ne "research_subscription" -or $Mode -ne "manual")) {
    throw "--ResumeRun is restricted to manual research_subscription runs."
}
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RepoRoot = Split-Path -Parent $PSScriptRoot
$LogRoot = Join-Path $RepoRoot "logs\launcher"
$RuntimeConfig = Join-Path $RepoRoot "config\windows_runtime.json"
New-Item -ItemType Directory -Force -Path $LogRoot | Out-Null

try {
    $Runtime = $null
    if ($Mode -eq "collect") {
        # Diagnostics remain collectable even when the runtime config is missing or malformed.
        try {
            if (Test-Path -LiteralPath $RuntimeConfig -PathType Leaf) {
                $Runtime = Get-Content -LiteralPath $RuntimeConfig -Raw -Encoding UTF8 | ConvertFrom-Json
            }
        } catch {
            $Runtime = $null
        }
        $Python = if ($Runtime -and $Runtime.python_executable) {
            [string]$Runtime.python_executable
        } else {
            $PythonCommand = Get-Command python -CommandType Application -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($PythonCommand) { $PythonCommand.Source } else { "" }
        }
        if (-not $Python -or -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
            throw "Python was not found to build the diagnostic bundle. Restore Python or set it on PATH."
        }
        & $Python -X utf8 (Join-Path $PSScriptRoot "collect_failure_bundle.py")
    } else {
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
                $ResolvedOpenCode = Resolve-OpenCodeCliPath -AppDataDir $env:APPDATA
                if (-not $ResolvedOpenCode) {
                    throw "Configured OpenCode CLI executable is missing: $OpenCode. No OpenCode CLI was found under AppData or PATH. Re-run scripts\Initialize_WeChat_Drafts.ps1."
                }
                $VerifiedOpenCode = Test-OpenCodeCliVersion -Path $ResolvedOpenCode
                $Runtime.opencode_cli_path = $VerifiedOpenCode.Path
                if ($Runtime.PSObject.Properties.Match("opencode_cli_version").Count -gt 0) {
                    $Runtime.opencode_cli_version = $VerifiedOpenCode.VersionText
                } else {
                    $Runtime | Add-Member -NotePropertyName "opencode_cli_version" -NotePropertyValue $VerifiedOpenCode.VersionText
                }
                if ($Runtime.PSObject.Properties.Match("configured_at").Count -gt 0) {
                    $Runtime.configured_at = (Get-Date).ToString("o")
                } else {
                    $Runtime | Add-Member -NotePropertyName "configured_at" -NotePropertyValue ((Get-Date).ToString("o"))
                }
                Save-WindowsRuntimeConfig -Path $RuntimeConfig -Runtime $Runtime
                Write-Host "[Bootstrap] OpenCode CLI missing at '$OpenCode'; auto-updated to '$($VerifiedOpenCode.Path)' ($($VerifiedOpenCode.VersionText))." -ForegroundColor Yellow
                $OpenCode = $VerifiedOpenCode.Path
            }
            $env:OPENCODE_CLI_PATH = $OpenCode
        }

        if ($Account -eq "research_subscription" -and -not $env:WECHAT_PROVENANCE_GATE_V1) {
            $env:WECHAT_PROVENANCE_GATE_V1 = "1"
        }
        $provVal = if ($env:WECHAT_PROVENANCE_GATE_V1) { $env:WECHAT_PROVENANCE_GATE_V1 } else { "0" }
        Write-Host ("[Config] Account={0} | WECHAT_PROVENANCE_GATE_V1={1}" -f $Account, $provVal)

        $ErrorActionPreference = "Continue"
        if ($Mode -eq "preflight") {
            $StartTime = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss zzz")
            $ColText = if ($SkipCollections) { "是 (--skip-collections)" } else { "否 (含原生合集检查)" }
            Write-Host "============================================================"
            Write-Host "任务名称: WeChat 双账号正式运行前置检查 (Preflight)"
            Write-Host "启动时间: $StartTime"
            Write-Host "运行模式: preflight (Headless Edge 会话检查 | 跳过合集: $ColText)"
            Write-Host "============================================================"
            Write-Host "[阶段 1/8] 环境检查 & [阶段 2/8] 账号会话检查：开始执行 ($Account)..."
            $pfArgs = @("--preflight-only", "--accounts", $Account)
            if ($SkipCollections) { $pfArgs += "--skip-collections" }
            & $Python -X utf8 (Join-Path $PSScriptRoot "run_autonomous.py") @pfArgs
            $Code = $LASTEXITCODE
            if ($null -eq $Code) { $Code = 2 }
            $LauncherPath = Join-Path $PSScriptRoot "windows_launcher.py"
            if (Test-Path -LiteralPath $LauncherPath -PathType Leaf) {
                & $Python -X utf8 $LauncherPath --print-preflight-summary --account $Account
            }
            exit [int]$Code
        } else {
            $launchArgs = @("--mode", $Mode, "--account", $Account)
            if ($SkipCollections) { $launchArgs += "--skip-collections" }
            if ($HasResumeRun) { $launchArgs += @("--resume-run", $ResumeRun) }
            & $Python -X utf8 (Join-Path $PSScriptRoot "windows_launcher.py") @launchArgs
        }
    }
    $Code = $LASTEXITCODE
    if ($null -eq $Code) { $Code = 2 }
    exit [int]$Code
}
catch {
    $Message = "[Bootstrap] " + $_.Exception.Message
    $Timestamp = Get-Date -Format o
    $Path = if ($Account -eq "all") { Join-Path $LogRoot "bootstrap-error.txt" } else { Join-Path $LogRoot "bootstrap-error.$Account.txt" }
    $LatestErr = if ($Account -eq "all") { Join-Path $LogRoot "latest_error.txt" } else { Join-Path $LogRoot "latest_error.$Account.txt" }
    Add-Content -LiteralPath $Path -Value ("[{0}] {1}" -f $Timestamp, $Message) -Encoding UTF8
    Set-Content -LiteralPath $LatestErr -Value (
        @(
            "WECHAT DRAFT AUTOMATION FAILED",
            "Mode: $Mode",
            "Started: $Timestamp",
            "Exit code: 2",
            "Failed stage: 阶段 1/8：环境检查 (Bootstrap)",
            "Error: $Message",
            "Bootstrap log: $Path"
        ) -join "`r`n"
    ) -Encoding UTF8
    Write-Host $Message -ForegroundColor Red
    exit 2
}
