@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\run_wechat_drafts.ps1" -Account "research_subscription" %*
exit /b %ERRORLEVEL%
