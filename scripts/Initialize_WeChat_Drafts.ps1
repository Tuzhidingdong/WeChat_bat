param(
    [string]$PythonExe = "",
    [string]$OpenCodeExe = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$ConfigDir = Join-Path $RepoRoot "config"
$RuntimeConfig = Join-Path $ConfigDir "windows_runtime.json"

if (-not $PythonExe) {
    if ($env:WECHAT_PYTHON_EXE) {
        $PythonExe = $env:WECHAT_PYTHON_EXE
    } else {
        $PythonCommand = Get-Command python -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($PythonCommand) { $PythonExe = $PythonCommand.Source }
    }
}
if (-not $PythonExe -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python was not found. Re-run with -PythonExe 'D:\path\to\python.exe'."
}

$PythonVersionText = (& $PythonExe --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw "Cannot execute Python: $PythonVersionText" }
$PythonVersionMatch = [regex]::Match($PythonVersionText, "(\d+)\.(\d+)")
if (-not $PythonVersionMatch.Success -or
    [int]$PythonVersionMatch.Groups[1].Value -lt 3 -or
    ([int]$PythonVersionMatch.Groups[1].Value -eq 3 -and [int]$PythonVersionMatch.Groups[2].Value -lt 10)) {
    throw "Python 3.10 or newer is required. Detected: $PythonVersionText"
}

if (-not $OpenCodeExe) {
    if ($env:OPENCODE_CLI_PATH) {
        $OpenCodeExe = $env:OPENCODE_CLI_PATH
    } else {
        $OpenCodeCommand = Get-Command opencode -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($OpenCodeCommand) { $OpenCodeExe = $OpenCodeCommand.Source }
    }
}
if (-not $OpenCodeExe -or -not (Test-Path -LiteralPath $OpenCodeExe -PathType Leaf)) {
    throw "OpenCode CLI was not found. Re-run with -OpenCodeExe 'C:\path\to\opencode.exe' or set OPENCODE_CLI_PATH."
}

$OpenCodeVersionText = (& $OpenCodeExe --version 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw "Cannot execute OpenCode CLI: $OpenCodeVersionText" }
$OpenCodeVersionMatch = [regex]::Match($OpenCodeVersionText, "(\d+)\.(\d+)\.(\d+)")
if (-not $OpenCodeVersionMatch.Success) {
    throw "Cannot parse OpenCode CLI version: $OpenCodeVersionText"
}
$OpenCodeVersion = [version]::new(
    [int]$OpenCodeVersionMatch.Groups[1].Value,
    [int]$OpenCodeVersionMatch.Groups[2].Value,
    [int]$OpenCodeVersionMatch.Groups[3].Value
)
if ($OpenCodeVersion -lt [version]"2.2.5") {
    throw "OpenCode CLI 2.2.5 or newer is required. Detected: $OpenCodeVersionText"
}

New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
$Runtime = [ordered]@{
    python_executable = (Resolve-Path -LiteralPath $PythonExe).Path
    python_version = $PythonVersionText
    opencode_cli_path = (Resolve-Path -LiteralPath $OpenCodeExe).Path
    opencode_cli_version = $OpenCodeVersionText
    configured_at = (Get-Date).ToString("o")
    project_root = $RepoRoot
}
$TemporaryConfig = "$RuntimeConfig.$PID.tmp"
try {
    $Json = $Runtime | ConvertTo-Json -Depth 4
    # Write UTF-8 without BOM so Python's utf-8 JSON readers can consume it safely.
    [System.IO.File]::WriteAllText(
        $TemporaryConfig,
        $Json + [Environment]::NewLine,
        [System.Text.UTF8Encoding]::new($false)
    )
    Move-Item -LiteralPath $TemporaryConfig -Destination $RuntimeConfig -Force
} finally {
    if (Test-Path -LiteralPath $TemporaryConfig) {
        Remove-Item -LiteralPath $TemporaryConfig -Force
    }
}

Write-Host "Windows runtime initialized." -ForegroundColor Green
Write-Host "Python: $PythonExe ($PythonVersionText)"
Write-Host "OpenCode CLI: $OpenCodeExe ($OpenCodeVersionText)"
Write-Host "Runtime config: $RuntimeConfig"
Write-Host "No Windows Task Scheduler task was created or modified." -ForegroundColor Cyan
