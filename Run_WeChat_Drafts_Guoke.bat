@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "MODE=manual"
set "SKIPCOL="
set "ACCOUNT=guoke_lowcarbon"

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

echo [启动] WeChat 公众号草稿自动工作流 (账号: %ACCOUNT%, 模式: %MODE%)...
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Run_WeChat_Drafts.ps1" -Mode %MODE% -Account %ACCOUNT% %SKIPCOL%
set "EXITCODE=%ERRORLEVEL%"
if not defined EXITCODE set "EXITCODE=2"

if /I not "%MODE%"=="manual" goto exit_now
echo.
if "%EXITCODE%"=="0" goto manual_success

:manual_failure
echo [结束] 任务失败 (退出码: %EXITCODE%)，请查看上方失败阶段与诊断文件 logs\launcher\latest_error.%ACCOUNT%.txt。
goto manual_pause

:manual_success
echo [结束] 任务已完成，请查看上方汇总与报告路径。

:manual_pause
echo 按任意键退出...
pause >nul

:exit_now
exit /b %EXITCODE%
