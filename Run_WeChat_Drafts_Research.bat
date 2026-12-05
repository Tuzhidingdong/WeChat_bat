@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "MODE=manual"
set "SKIPCOL="
set "ACCOUNT=research_subscription"
set "RESUME_RUN="
set "RESUME_RUN_SET=0"

:parse_args
if "%~1"=="" goto prepare_env
if /I "%~1"=="--scheduled" set "MODE=scheduled"
if /I "%~1"=="--resume-run" goto parse_resume_run
if /I "%~1"=="--skip-collections" set "SKIPCOL=-SkipCollections"
if /I "%~1"=="-SkipCollections" set "SKIPCOL=-SkipCollections"
if /I "%~1"=="--with-collections" set "SKIPCOL="
if /I "%~1"=="-WithCollections" set "SKIPCOL="
if /I "%~1"=="--ask-confirm" set "WECHAT_DRAFTS_CONFIRM=PROMPT"
if /I "%~1"=="--confirm" set "WECHAT_DRAFTS_CONFIRM=PROMPT"
shift
goto parse_args

:parse_resume_run
if "%~2"=="" goto resume_missing_value
set "NEXT_ARG=%~2"
if /I "%NEXT_ARG:~0,2%"=="--" goto resume_missing_value
if "%RESUME_RUN_SET%"=="1" if /I not "%RESUME_RUN%"=="%~2" goto resume_conflicting_values
if "%RESUME_RUN_SET%"=="0" set "RESUME_RUN=%~2"
set "RESUME_RUN_SET=1"
shift
shift
goto parse_args

:prepare_env
if defined RESUME_RUN if /I not "%MODE%"=="manual" goto resume_manual_only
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
if not defined WECHAT_PROVENANCE_GATE_V1 set "WECHAT_PROVENANCE_GATE_V1=1"

echo [启动] WeChat 公众号草稿自动工作流 (账号: %ACCOUNT%, 模式: %MODE%)...
if defined RESUME_RUN (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Run_WeChat_Drafts.ps1" -Mode %MODE% -Account %ACCOUNT% %SKIPCOL% -ResumeRun "%RESUME_RUN%"
) else (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Run_WeChat_Drafts.ps1" -Mode %MODE% -Account %ACCOUNT% %SKIPCOL%
)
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

:resume_missing_value
echo [参数错误] --resume-run 必须提供非空 run ID。
goto resume_argument_error

:resume_conflicting_values
echo [参数错误] 检测到多个不同的 --resume-run 值，已停止。
goto resume_argument_error

:resume_manual_only
echo [参数错误] --resume-run 仅允许 Research 手动模式。
goto resume_argument_error

:resume_argument_error
set "EXITCODE=2"
if /I "%MODE%"=="manual" (
  echo 按任意键退出...
  pause >nul
)
exit /b 2
