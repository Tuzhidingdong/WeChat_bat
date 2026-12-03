<#
.SYNOPSIS
Registers isolated daily Windows Scheduled Tasks for both WeChat Official Account draft BAT entry points.
Run this script from any PowerShell window (Administrator recommended if registering system-wide).
#>

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

$GuokeBat = Join-Path $RepoRoot "Run_WeChat_Drafts_Guoke.bat"
$ResearchBat = Join-Path $RepoRoot "Run_WeChat_Drafts_Research.bat"

if (-not (Test-Path $GuokeBat) -or -not (Test-Path $ResearchBat)) {
    Write-Error "Entry BAT files not found under $RepoRoot"
    exit 1
}

$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

$Tasks = @(
    @{
        Name        = "WeChat_Drafts_Guoke"
        BatPath     = $GuokeBat
        Time        = "01:00AM"
        Description = "Daily WeChat Official Account Draft Automation (guoke_lowcarbon)"
    },
    @{
        Name        = "WeChat_Drafts_Research"
        BatPath     = $ResearchBat
        Time        = "01:15AM"
        Description = "Daily WeChat Official Account Draft Automation (research_subscription)"
    }
)

foreach ($t in $Tasks) {
    try {
        $action = New-ScheduledTaskAction -Execute $t.BatPath -WorkingDirectory $RepoRoot
        $trigger = New-ScheduledTaskTrigger -Daily -At $t.Time
        Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false -ErrorAction SilentlyContinue
        Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger -Settings $Settings -Description $t.Description | Out-Null
        Write-Host "[SUCCESS] Registered '$($t.Name)' daily at $($t.Time) -> $($t.BatPath)" -ForegroundColor Green
    } catch {
        Write-Host "[ERROR] Failed to register '$($t.Name)': $_" -ForegroundColor Red
    }
}
