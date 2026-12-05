$ErrorActionPreference = "Stop"
$TaskName = "UCAS_WebVPN_Heartbeat"

$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Existing) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Unregistered task: $TaskName" -ForegroundColor Yellow
} else {
    Write-Host "Task not found (already removed): $TaskName" -ForegroundColor Gray
}
