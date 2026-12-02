# WeChat BAT

Windows entry points for the two-account WeChat Official Account draft workflow.

This repository contains the current root-level runtime from [WeChat_control](https://github.com/Tuzhidingdong/WeChat_control), not its historical agent-skill snapshots or unrelated article/run artifacts.

## Entry points

- `Run_WeChat_Drafts_Guoke.bat` — `guoke_lowcarbon` / 国科低碳视界
- `Run_WeChat_Drafts_Research.bat` — `research_subscription` / 成核生长

Both BAT files call the same PowerShell → Windows launcher → autonomous controller → `run_daily_pipeline(account_name=...)` path. Account selection and account-specific state remain isolated.

## Security and local state

Live credentials, WeChat cookies, Edge persistent browser profiles, runtime executable paths, logs, run data, and local account configuration are machine-local and must never be committed. See `config/*.example.json` and `docs/INSTALL_WINDOWS.md`.

## Status

This repository is being populated from the current supported implementation. Do not use it to publish or mass-send; the workflow is draft-only.
