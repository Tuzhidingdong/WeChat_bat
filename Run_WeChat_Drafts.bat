@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "MODE=manual"
set "SKIPCOL="
set "ACCOUNT=all"

:parse_args
if "%~1"=="" goto prepare_env
if /I "%~1"=="--scheduled" set "MODE=scheduled"
if /I "%~1"=="--skip-collections" set "SKIPCOL=-SkipCollections"
if /I "%~1"=="-SkipCollections" set "SKIPCOL=-SkipCollections"
if /I "%~1"=="--with-collections" set "SKIPCOL="
if /I "%~1"=="-WithCollections" set "SKIPCOL="
if /I "%~1"=="--ask-confirm" set "WECHAT_DRAFTS_CONFIRM=PROMPT"
if /I "%~1"=="--confirm" set "WECHAT_DRAFTS_CONFIRM=PROMPT"
shift
goto parse_args

:prepare_env
if /I not "%MODE%"=="manual" goto after_confirm_env
if not defined WECHAT_DRAFTS_CONFIRM set "WECHAT_DRAFTS_CONFIRM=YES"
:after_confirm_env
if not defined WECHAT_WORKER_DISPATCH_INTERVAL set "WECHAT_WORKER_DISPATCH_INTERVAL=15.0"
if not defined WECHAT_WORKER_MAX_RPM set "WECHAT_WORKER_MAX_RPM=3"
if not defined WECHAT_WORKER_MAX_TPM set "WECHAT_WORKER_MAX_TPM=2000000"
if not defined WECHAT_WORKER_TPM_SAFETY_FACTOR set "WECHAT_WORKER_TPM_SAFETY_FACTOR=0.80"
if not defined WECHAT_WORKER_MODEL_MAX_RPM set "WECHAT_WORKER_MODEL_MAX_RPM=3"
if not defined WECHAT_WORKER_MODEL_MAX_TPM set "WECHAT_WORKER_MODEL_MAX_TPM=1600000"
if not defined WECHAT_WORKER_RATE_LIMIT_COOLDOWN set "WECHAT_WORKER_RATE_LIMIT_COOLDOWN=30.0"
if not defined WECHAT_ACCOUNT_PACE_SECONDS set "WECHAT_ACCOUNT_PACE_SECONDS=5.0"

echo [启动] WeChat 公众号草稿自动工作流 (账号: all, 模式: %MODE%)...
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Run_WeChat_Drafts.ps1" -Mode %MODE% -Account all %SKIPCOL%
set "EXITCODE=%ERRORLEVEL%"
if not defined EXITCODE set "EXITCODE=2"

if /I not "%MODE%"=="manual" goto exit_now
echo.
if "%EXITCODE%"=="0" (
  echo [结束] 两个账号的草稿流程均已完成。请核对各自 Controller 报告与草稿箱回读结果。
) else (
  echo [结束] 双账号顺序流程未全部完成 (退出码: %EXITCODE%)，请查看对应账号的日志与报告。
)
echo 按任意键退出...
pause >nul

:exit_now
exit /b %EXITCODE%
