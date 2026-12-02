@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Run_WeChat_Drafts_Parallel.ps1" %*
set "EXITCODE=%ERRORLEVEL%"
if not defined EXITCODE set "EXITCODE=2"

echo.
if "%EXITCODE%"=="0" (
  echo [结束] 双账号并行草稿流程均已完成。请核对各自 Controller 报告与草稿箱回读结果。
) else (
  echo [结束] 双账号并行流程未全部完成 (退出码: %EXITCODE%)。两个账号互不因对方失败而取消，请查看实例目录下各自的 logs 和 data 报告。
)
echo 按任意键退出...
pause >nul
exit /b %EXITCODE%
