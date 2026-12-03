param(
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$RuntimeConfig = Join-Path $RepoRoot "config\windows_runtime.json"
$HeartbeatScript = Join-Path $PSScriptRoot "vpn_heartbeat.py"
$TaskName = "UCAS_WebVPN_Heartbeat"

if (-not (Test-Path -LiteralPath $HeartbeatScript -PathType Leaf)) {
    throw "Heartbeat script is missing: $HeartbeatScript"
}

if (-not $PythonExe -and (Test-Path -LiteralPath $RuntimeConfig -PathType Leaf)) {
    $Runtime = Get-Content -LiteralPath $RuntimeConfig -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($Runtime.python_executable) {
        $PythonExe = [string]$Runtime.python_executable
    }
}
if (-not $PythonExe) {
    $Cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($Cmd) {
        $PythonExe = $Cmd.Source
    }
}
if (-not $PythonExe -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python executable not found. Pass -PythonExe or run Initialize_WeChat_Drafts.ps1 first."
}

$Arguments = '"' + $HeartbeatScript + '" --service'
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $Arguments -WorkingDirectory $RepoRoot
$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 0)
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$Task = New-ScheduledTask -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Description "Keeps UCAS WebVPN session alive by polling getCurrentUser every 5 minutes."

Register-ScheduledTask -TaskName $TaskName -InputObject $Task -Force | Out-Null
Write-Host "Registered task: $TaskName (AtLogOn, MultipleInstances=IgnoreNew)." -ForegroundColor Green
Write-Host "Python: $PythonExe" -ForegroundColor Green
