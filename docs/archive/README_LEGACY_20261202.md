> **Archived snapshot — 2026-12-02.** Preserved for traceability only. This file is not the active agent policy, current setup guide, or implementation contract. For current navigation use AGENTS.md, docs/REPO_MAP.md, the canonical Skill entrypoint, and the task-specific current documents. Historical commands and assertions must be re-verified against root code before use.

---

# WeChat_control

An agent skill and deterministic toolkit for discovering relevant AI/science developments, preparing original Chinese WeChat articles, and managing WeChat Official Account drafts and delivery.

**Status:** Phase 1 foundation plus a selector-driven Phase 2 browser draft workflow. Actual account selectors, credentials, API capabilities, and live save/upload behavior still require verification in the user's account. No real account operation has been claimed in this repository update.

## Growth objective

The WeChat channel is designed to bring qualified researchers and R&D decision-makers to [Aequo](https://www.aequoai.com/). Editorial selection prioritizes scientific agents, computational chemistry, multiscale simulation, scientific machine learning, research data workflows, literature synthesis, and industrial R&D. Generic AI trends are included only when they connect credibly to these audiences. See [EDITORIAL_GROWTH_STRATEGY.md](docs/EDITORIAL_GROWTH_STRATEGY.md).

## Design principles

- **Qualified traffic over vanity reach:** score topics by Aequo relevance and target-audience fit; do not fill quotas with unrelated trending stories.
- **Research before rewriting:** aggregate RSS/Atom/JSON Feed sources, preserve canonical URLs and publication dates, deduplicate, score, and prepare a source-backed editorial brief.
- **No wholesale republication:** explain verified facts in original prose, preserve attribution, and separate reported facts from analysis.
- **Draft is not publish:** draft creation, public publication, and fan mass-send are separate operations with different permissions and safety gates.
- **Per-account policy:** each account has its own intended delivery mode and permissions.
- **Headless persistent profiles by default:** daily tasks never auto-open a QR/login window. A visible headed browser is allowed only for a separately and explicitly invoked manual-maintenance operation; never bypass QR/2FA/CAPTCHA.
- **Auditable artifacts:** preserve sources, selection rationale, article Markdown, rendered HTML, preflight results, and draft-delivery state.

## Quick start

1. Install Python 3.10+.
2. Copy the example configurations:

   ```powershell
   Copy-Item config/sources.example.json config/sources.json
   Copy-Item config/editorial.example.json config/editorial.json
   Copy-Item config/accounts.example.json config/accounts.json
   Copy-Item config/schedule.example.json config/schedule.json
   Copy-Item config/browser.example.json config/browser.json
   Copy-Item config/opencode_models_policy.example.json config/opencode_models_policy.json
   ```

3. Set account-specific environment variable names in config/accounts.json, then set those environment variables. Never commit credentials, account configuration, access tokens, or browser profile data.
4. Run a collection and selection dry run:

   ```powershell
   python scripts/run_daily.py --prepare-only
   ```

5. For the complete two-account draft workflow, enable Edge remote debugging (`edge://inspect/#remote-debugging`, default `http://127.0.0.1:9222`) with both accounts logged in on the running Edge, then use the autonomous controller after local configuration and OpenCode CLI/OpenCode Go authentication are ready:

   ```powershell
   python scripts/run_autonomous.py
   ```

   Before the first full run or after an environment upgrade, validate the local Python/Edge/Playwright runtime, Edge CDP connectivity, both authenticated account tabs/identities, all seven collection mappings, profile-card assets and OpenCode CLI without starting Workers or creating drafts:

   ```powershell
   python scripts/run_autonomous.py --preflight-only
   ```

   The report is also saved to `data/autonomous_runs/preflight_last.json`. This check does not create a controller run, dispatch Workers, or create drafts. CDP/account/tab/identity problems fail closed with explicit errors and required user action. The routine never launches a separate browser/profile, never opens a QR/login window, and never resets user Edge data; re-login is a separate manual operation in the running Edge.

   It runs the two configured accounts sequentially, persists a separate resumable pipeline for each, and writes a controller run under data/autonomous_runs/. If exactly one incomplete controller run exists, the next invocation resumes it automatically. If multiple incomplete runs exist, specify --resume-run with the exact controller run directory. This entry point creates and verifies drafts only; it never publishes, schedules publication, or mass-sends.

   The older run_daily.py and run_dual_account_pipeline.py draft commands remain available for compatibility and single-account diagnosis. They are not the recommended autonomous entry point.

6. Initialize the Windows manual launcher without installing or modifying any scheduled task:

   ```powershell
   .\scripts\Initialize_WeChat_Drafts.ps1 -PythonExe "D:\Anaconda\python.exe"
   ```

   The initializer discovers OpenCode CLI on PATH (or accepts `-OpenCodeExe "C:\path\to\opencode.exe"`), validates Python 3.10+ and OpenCode CLI 2.2.5+, and writes the local ignored `config/windows_runtime.json`. It does not register, enable, disable, or modify any Windows scheduled task.

7. Double-click `Preflight_WeChat_Drafts.bat`. It verifies the local runtime, Edge CDP availability, both authenticated account tabs/identities on the running Edge, all seven collection mappings and profile-card assets, plus OpenCode CLI/model routing. It does not start Workers or create drafts. Fix any reported blocker before continuing. The full report is saved to `data/autonomous_runs/preflight_last.json`.

8. Only after preflight passes, double-click `Run_WeChat_Drafts.bat` (`E:\Agent\WeChat\Run_WeChat_Drafts.bat`) to start the complete two-account workflow. In manual mode it runs preflight, shows the execution plan/models/policy summary, and requires explicit confirmation (`YES`) before any real Worker dispatch. It connects to the existing Edge over CDP, saves and verifies drafts only, never publishes/schedules/mass-sends, and disconnects without closing the user's browser or tabs. See [docs/WINDOWS_ONE_CLICK_CDP.md](docs/WINDOWS_ONE_CLICK_CDP.md).

   Installing the optional 01:00 daily Windows task is a separate, explicit action. Only run the following command when unattended scheduling is actually wanted:

   ```powershell
   .\scripts\Install_WeChat_Drafts_Task.ps1 -PythonExe "D:\Anaconda\python.exe"
   ```

   The installer registers only `WeChat_Drafts_Autonomous_0100` and disables only the old duplicate task `WeChat_Daily_Draft_Automation`, if present. It does not touch the unrelated weekly Analytics task. The scheduled task runs in the current user's interactive session; the screen may be locked, but the user must remain signed in. Use `scripts/Uninstall_WeChat_Drafts_Task.ps1` to remove only the new task.

   On failure, inspect `logs/launcher/latest_error.txt` and double-click `Collect_Last_Error.bat` to create a sanitized diagnostic ZIP. Raw Worker prompts/events, credentials, cookies and browser profiles are excluded.

9. Review the generated work/YYYY-MM-DD/ directory. The agent reads editorial_brief.md and sources.json, writes article.md, and then renders and validates it:

   ```powershell
   python scripts/render_wechat.py work/YYYY-MM-DD/article.md
   python scripts/preflight.py work/YYYY-MM-DD/article.html --metadata work/YYYY-MM-DD/metadata.json
   ```

10. The two-account album mapping is committed in config/collections.json. The article metadata must include account_key and pillar_id; the renderer appends the correct album URL and the locally captured native account card. First capture one card per account as described in SKILL.md.
11. Create a draft with the WeChat API adapter when the account has the relevant API permission:

   ```powershell
   python scripts/wechat_api.py doctor --account <account-key>
   python scripts/wechat_api.py draft --account <account-key> --article work/YYYY-MM-DD/article.html --metadata work/YYYY-MM-DD/metadata.json
   ```

## Browser editor workflow

Install the optional dependency with `python -m pip install -e ".[browser]"`. Automation connects to the user's already running, logged-in Edge via CDP (`edge://inspect/#remote-debugging`, default `http://127.0.0.1:9222`) and reuses existing tabs; it never launches a separate profile and never opens QR/login windows.

```powershell
python scripts/browser_control.py status --account <account-key> --browser-config config/browser.json
python scripts/browser_control.py inspect-editor --account <account-key> --browser-config config/browser.json
```

Set the exact observed editor URL/selectors in local ignored `config/browser.json`, including the unique visible account-name selector matching the real `display_name`. Configure a save-success marker observed on the real account. Then create a UI draft (draft-save only):

```powershell
python scripts/browser_control.py draft --account <account-key> --browser-config config/browser.json --article work/YYYY-MM-DD/article.html --metadata work/YYYY-MM-DD/metadata.json
```

The browser commands use guarded focus/read-back assertions, configured image upload/paste behavior, a single guarded save click, and fail closed on ambiguous identity, missing tabs, or unsaved content. They disconnect from Edge without closing the browser or other tabs. A UI save-success marker is not an API `media_id` or proof of public delivery. See [BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md) and [docs/WINDOWS_ONE_CLICK_CDP.md](docs/WINDOWS_ONE_CLICK_CDP.md).

## Draft-only operating boundary

The recommended Skill and `scripts/run_autonomous.py` are strictly draft-only. They may create, save, reopen and verify WeChat drafts and their native collection selections. They must not invoke public publication, scheduled publication, fan mass-send, or any external scheduler.

Keep `allow_api_publish`, `allow_api_mass_send`, `allow_scheduled_publish`, and `allow_scheduled_mass_send` disabled in the local account configuration. Legacy dispatch modules remain in the repository for historical compatibility, but they are outside the supported draft workflow and must not be called by the Skill or autonomous controller.

## OpenCode model governance

Existing Translator/Writer/Reviewer Worker calls use the shared OpenCode Go model catalogue and router. The catalogue refreshes once per process/project run and falls back to the last valid snapshot if the API is unavailable. Eligible free models are tried first; paid fallback remains disabled until exact model IDs and per-task cost ceilings are explicitly configured in the local, gitignored config/opencode_models_policy.json. The academic Translator runs before the Slot 1 Writer, saves hash-checked paragraph chunks and a full translation manifest, and requires a translation Reviewer PASS. Model usage is recorded in data/runtime/opencode/model_usage.jsonl.

The Python Controller launches each restricted Worker directly with OpenCode CLI in standalone mode. No Antigravity MCP host or custom Worker Bridge service is required. See docs/MODEL_GOVERNANCE.md and docs/PIPELINE_RECOVERY.md.

## Tests

```powershell
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```

See [SKILL.md](SKILL.md), [docs/ROADMAP.md](docs/ROADMAP.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/MODEL_GOVERNANCE.md](docs/MODEL_GOVERNANCE.md), [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md), [docs/WECHAT_OPERATIONS.md](docs/WECHAT_OPERATIONS.md), and [docs/EDITORIAL_GROWTH_STRATEGY.md](docs/EDITORIAL_GROWTH_STRATEGY.md).


## Legacy per-account pipeline runs (internal recovery utility)

`scripts/run_daily_draft.py` remains the internal per-account pipeline component. The supported dual-account workflow is `python scripts/run_autonomous.py`; do not launch the per-account script as a competing top-level controller. The examples below are for isolated compatibility/recovery work only.

```powershell
# Start a new run for one account
python scripts/run_daily_draft.py --account guoke_lowcarbon

# Resume the exact run (do not omit --resume-run or substitute a new run)
python scripts/run_daily_draft.py --account guoke_lowcarbon --resume-run <run_id>

# Equivalent unified entry point
python scripts/run_daily.py --workflow drafts --accounts guoke_lowcarbon --resume-run <run_id>
```

The single-account compatibility path is account-scoped; `--accounts all` is rejected with `--resume-run`. The recommended autonomous controller owns both account run IDs, acquires a process lease, and automatically resumes one incomplete Controller Run. Completed stages are reused only when their input signatures and artifact hashes validate. Translator chunks, Writer slots and Reviewer jobs retain their OpenCode job IDs; verified atomic file handoffs may be consumed before remote Job completion, while the remote state is reconciled independently. Ambiguous WeChat draft creation outcomes stay blocked until the operator reconciles the account's draft box; no blind second create is allowed. The controller stops at saved drafts and never publishes, schedules publication or mass-sends. See [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md).

## Cross-account delivery safeguards

The legacy two-account draft path now uses the same body renderer for both accounts, verifies that a cover CDN asset/file ID is not reused inside body image tags, persists a fingerprinted delivery intent before the non-idempotent WeChat save, and records per-account stage progress. Writer slot cache reuse requires matching input and output hashes rather than file existence/length alone.

The autonomous controller is started explicitly by the user with `python scripts/run_autonomous.py`; it is not installed as a scheduled task and does not depend on an Agent staying alive.

**Collection status is explicit:** after a confirmed draft save, the adapter selects the mapped native collection for each article through the authenticated WeChat editor, saves the draft and reopens it for exact read-back. The live editor selectors must first be configured in the local ignored `config/browser.json`; failures preserve the saved draft as `DRAFT_CREATED_COLLECTION_PENDING`. A successful read-back is reported as `DRAFT_CREATED_COLLECTION_CONFIGURED`, while public album visibility remains outside this draft-only workflow. Inspect an existing multi-article editor read-only with `python scripts/native_collection_assigner.py inspect --account <account-key> --appmsgid <saved-appmsgid> --headed`, then repair it without creating another draft with `python scripts/native_collection_assigner.py assign --account <account-key> --appmsgid <saved-appmsgid> --headed`. No publication or mass-send action is performed. See [docs/DELIVERY_SAFETY.md](docs/DELIVERY_SAFETY.md) and [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md).


## Autonomous Controller run records

The controller writes `data/autonomous_runs/YYYY-MM-DD/<controller_run_id>/` with an atomic `controller_manifest.json`, append-only `events.jsonl`, per-account state and logs, `worker_jobs.jsonl`, and `final_report.json`. Worker job IDs, session IDs, roles, model IDs, remote states, artifact states and returned usage are reconciled from the global `data/runtime/opencode/pending_worker_jobs.jsonl` index as well as the pipeline run directories. Runtime records are local and must not be committed.

The browser configuration supports the confirmed collection sequence: `下一步` → `更多设置` → `合集` → exact collection option → confirm → save/reopen/read-back. The default exact-text locators are uniqueness-checked; local selectors can override them. UI ambiguity fails closed and saves local diagnostics. No collection is created automatically.
