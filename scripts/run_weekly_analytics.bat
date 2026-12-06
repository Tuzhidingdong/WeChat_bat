@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0.."

set "REPO_ROOT=%CD%"
set "LOG_DIR=%REPO_ROOT%\data\logs"
set "LOG_FILE=%LOG_DIR%\analytics_scheduler.log"
set "COLLECTOR=%REPO_ROOT%\scripts\analytics_collector.py"
set "PYTHON_EXE="
set "PYTHONUTF8=1"

for /f "usebackq delims=" %%P in (`powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$cfg = Join-Path '%REPO_ROOT%' 'config\windows_runtime.json'; $py = ''; if (Test-Path -LiteralPath $cfg -PathType Leaf) { try { $j = Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json; if ($j.python_executable -and (Test-Path -LiteralPath $j.python_executable -PathType Leaf)) { $py = [string]$j.python_executable } } catch {} }; if (-not $py) { $cmd = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1; if ($cmd) { $py = $cmd.Source } }; if ($py) { Write-Output $py }"`) do (
    if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
)

if not defined PYTHON_EXE (
    echo [ERROR] Python executable not found in config\windows_runtime.json or PATH. 1>&2
    exit /b 1
)

if not exist "%COLLECTOR%" (
    echo [ERROR] Missing collector script: %COLLECTOR% 1>&2
    exit /b 1
)

if /I "%~1"=="--help" goto run_direct
if /I "%~1"=="-h" goto run_direct

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

echo ================================================== >> "%LOG_FILE%"
echo [%DATE% %TIME%] Starting weekly analytics sync >> "%LOG_FILE%"
if "%~1"=="" (
    echo [WeeklyAnalytics] Running: "%PYTHON_EXE%" -X utf8 -m scripts.analytics_collector --account all --days 14
    "%PYTHON_EXE%" -X utf8 -m scripts.analytics_collector --account all --days 14 >> "%LOG_FILE%" 2>&1
) else (
    echo [WeeklyAnalytics] Running: "%PYTHON_EXE%" -X utf8 -m scripts.analytics_collector %*
    "%PYTHON_EXE%" -X utf8 -m scripts.analytics_collector %* >> "%LOG_FILE%" 2>&1
)
set "EXITCODE=%ERRORLEVEL%"
echo [%DATE% %TIME%] Running 7-day history cleanup >> "%LOG_FILE%"
"%PYTHON_EXE%" -X utf8 -m scripts.cleanup_old_history --days 7 >> "%LOG_FILE%" 2>&1
if errorlevel 1 (
    echo [%DATE% %TIME%] Warning: 7-day history cleanup returned non-zero (%ERRORLEVEL%) >> "%LOG_FILE%"
)
echo [%DATE% %TIME%] Finished with exit code %EXITCODE% >> "%LOG_FILE%"
echo [WeeklyAnalytics] Finished with exit code %EXITCODE%. Log: %LOG_FILE%
exit /b %EXITCODE%

:run_direct
"%PYTHON_EXE%" -X utf8 -m scripts.analytics_collector %*
exit /b %ERRORLEVEL%