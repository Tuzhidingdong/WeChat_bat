# Windows Installation & Setup Guide

This guide explains how to deploy **WeChat BAT** on a Windows machine after cloning or pulling the repository.

## 1. Prerequisites

- **Windows 10 / 11** with PowerShell 5.1+
- **Python 3.10+** (`python` on `PATH`, or a local `.venv` inside the repo root)
- **Microsoft Edge** (for WeChat Official Account browser session / draft operations)

## 2. Clone & Install Dependencies

```powershell
git clone https://github.com/Tuzhidingdong/WeChat_bat.git
cd WeChat_bat
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[browser,test]"
```

## 3. Local Configuration (Never Commit)

1. Copy `.env.example` to `.env` and fill in your account credentials:
   - `WECHAT_DEFAULT_APP_ID` / `WECHAT_DEFAULT_APP_SECRET` (`research_subscription` / 成核生长)
   - `WECHAT_GUOKE_APP_ID` / `WECHAT_GUOKE_APP_SECRET` (`guoke_lowcarbon` / 国科低碳视界)
   - Optional: `WECHAT_WEBVPN_COOKIE_PATH` (path to UCAS WebVPN cookie JSON if using subscription harvesting)
   - Optional: `OPENCODE_BRIDGE_DIR` (path to local `opencode-go-bridge` if using dual-worker drafting)
2. Copy `config\accounts.example.json` to `config\accounts.json` and verify account settings (`display_name`, `profile_dir`, `allow_api_draft`).
3. If using browser automation, copy `config\browser.example.json` to `config\browser.json` and fill in live selectors.

All local secrets, `.env`, `config/accounts.json`, `config/browser.json`, browser profiles, and `data/` logs are excluded by `.gitignore`.

## 4. Running the Entry Points

Double-click or run from PowerShell/CMD:

- `Run_WeChat_Drafts_Guoke.bat` — runs `guoke_lowcarbon` (国科低碳视界), logs to `data\logs\draft_guoke_lowcarbon.log`
- `Run_WeChat_Drafts_Research.bat` — runs `research_subscription` (成核生长), logs to `data\logs\draft_research_subscription.log`

Optional flags are forwarded to the PowerShell launcher, e.g.:

```bat
Run_WeChat_Drafts_Guoke.bat -ForceFreshHarvest
```

## 5. Registering Daily Windows Scheduled Tasks

To schedule both accounts automatically (01:00 AM and 01:15 AM daily):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_windows_schedule.ps1
```
