param(
    [string]$PythonExe = "",
    [string]$OpenCodeExe = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "Resolve_OpenCode_CLI.ps1")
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
    $OpenCodeExe = Resolve-OpenCodeCliPath -PreferredPath $env:OPENCODE_CLI_PATH -AppDataDir $env:APPDATA
}
if (-not $OpenCodeExe -or -not (Test-Path -LiteralPath $OpenCodeExe -PathType Leaf)) {
    throw "OpenCode CLI was not found. Re-run with -OpenCodeExe 'C:\path\to\opencode.exe' or set OPENCODE_CLI_PATH."
}

$VerifiedOpenCode = Test-OpenCodeCliVersion -Path $OpenCodeExe
$OpenCodeExe = $VerifiedOpenCode.Path
$OpenCodeVersionText = $VerifiedOpenCode.VersionText

$Runtime = [ordered]@{
    python_executable = (Resolve-Path -LiteralPath $PythonExe).Path
    python_version = $PythonVersionText
    opencode_cli_path = $OpenCodeExe
    opencode_cli_version = $OpenCodeVersionText
    configured_at = (Get-Date).ToString("o")
    project_root = $RepoRoot
}
Save-WindowsRuntimeConfig -Path $RuntimeConfig -Runtime $Runtime

Write-Host "Windows runtime initialized." -ForegroundColor Green
Write-Host "Python: $PythonExe ($PythonVersionText)"
Write-Host "OpenCode CLI: $OpenCodeExe ($OpenCodeVersionText)"
Write-Host "Runtime config: $RuntimeConfig"
Write-Host "No Windows Task Scheduler task was created or modified." -ForegroundColor Cyan
