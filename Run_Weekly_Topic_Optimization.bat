@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo [Start] WeChat Weekly Topic Optimization and Analytics Sync...
call "%~dp0scripts\run_weekly_analytics.bat" %*
set "EXITCODE=%ERRORLEVEL%"
if not defined EXITCODE set "EXITCODE=1"

echo.
echo [Done] Weekly topic optimization sync finished (ExitCode: %EXITCODE%). Log: data\logs\analytics_scheduler.log

if "%~1"=="" (
    echo Press any key to exit...
    pause >nul
)
exit /b %EXITCODE%