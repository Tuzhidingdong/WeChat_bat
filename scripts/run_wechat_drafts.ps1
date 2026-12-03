param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("guoke_lowcarbon", "research_subscription")]
    [string]$Account,

    [switch]$NoWorkers,
    [switch]$ForceFreshHarvest,
    [string]$UpdateAppMsgId = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

# Load .env into process environment if present (without overwriting existing vars)
$EnvFile = Join-Path $RepoRoot ".env"
if (Test-Path $EnvFile) {
    Get-Content $EnvFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $idx = $line.IndexOf("=")
        if ($idx -gt 0) {
            $key = $line.Substring(0, $idx).Trim()
            $val = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
            if ($key -and -not [Environment]::GetEnvironmentVariable($key, "Process")) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

# Resolve Python interpreter (prefer local .venv, fallback to system python)
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    $PythonExe = $VenvPython
} else {
    $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PythonCmd) {
        Write-Error "Python 3.10+ not found. Please install Python or create .venv in $RepoRoot."
        exit 1
    }
    $PythonExe = $PythonCmd.Source
}

$AccountsConfig = Join-Path $RepoRoot "config\accounts.json"
if (-not (Test-Path $AccountsConfig)) {
    Write-Error "Missing config\accounts.json. Copy config\accounts.example.json to config\accounts.json and fill in your local settings."
    exit 1
}

$LogDir = Join-Path $RepoRoot "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "draft_$Account.log"

$Timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Add-Content -Path $LogFile -Value "========================================================" -Encoding UTF8
Add-Content -Path $LogFile -Value "  WeChat Draft Run [$Account] @ $Timestamp" -Encoding UTF8
Add-Content -Path $LogFile -Value "========================================================" -Encoding UTF8

$PyArgs = @("-m", "scripts.run_daily_draft", "--account", $Account)
if ($NoWorkers) { $PyArgs += "--no-workers" }
if ($ForceFreshHarvest) { $PyArgs += "--force-fresh-harvest" }
if ($UpdateAppMsgId) { $PyArgs += @("--update-appmsgid", $UpdateAppMsgId) }

$ErrorActionPreference = "Continue"
if (Get-Variable -Name PSNativeCommandUseErrorActionPreference -ErrorAction SilentlyContinue) {
    $PSNativeCommandUseErrorActionPreference = $false
}
& $PythonExe @PyArgs 2>&1 | Tee-Object -FilePath $LogFile -Append
$ExitCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"

$EndTimestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Add-Content -Path $LogFile -Value "Finished [$Account] @ $EndTimestamp [ExitCode=$ExitCode]`n" -Encoding UTF8
exit $ExitCode
