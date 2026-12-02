$ErrorActionPreference = "Stop"
$TaskName = "WeChat_Drafts_Autonomous_0100"
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Existing) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed task: $TaskName" -ForegroundColor Green
} else {
    Write-Host "Task not found: $TaskName"
}
