# Repository map and context-loading guide

This file is the navigation layer for agents. It describes where to look; it is not a replacement for the source code or task-specific contracts.

## Canonical sources

| Concern | Canonical location | Notes |
|---|---|---|
| Agent-wide constraints | AGENTS.md | Short, always-loaded rules only |
| Skill instructions | .agents/skills/wechat-control/SKILL.md | Task router; do not read the bundle recursively |
| Project landing page | README.md | Human-facing summary |
| Runtime implementation | root scripts/ | Active code for this repository |
| Tests | root tests/ | Active regression coverage |
| Runtime/config examples | root config/ and pyproject.toml | Never expose local secrets |
| Current technical/operational docs | root docs/*.md | Select by task using the table below |
| Historical snapshots | docs/archive/, docs/reports/ | Not current policy or implementation truth |
| Portable Skill bundle | .agents/skills/wechat-control/ | Copied distribution snapshot; may lag root code |

The root SKILL.md is a compatibility pointer. The canonical Skill entry is under .agents/skills/wechat-control/.

## Explicit isolated dual-account runtime

The opt-in Run_WeChat_Drafts_Parallel.bat entrypoint prepares two external account-filtered runtime roots, keeps each Edge Profile outside the copied instances, and coordinates account/Worker leases, global RPM/TPM, Model/Provider cooldowns and budgets through SQLite WAL. The cross-account editorial history and account-sectioned weekly topic plan are shared inputs; Controller/Pipeline/Worker state, model-success preference and topic-learning state remain per-instance. It supports default `all` parallel execution and an explicit single-account selector. Read docs/PARALLEL_RUNTIME.md before changing or operating this path; do not use it for ordinary single-account runs.

## Read by task — not by repository

| Task | Minimum first reads | Then inspect |
|---|---|---|
| Understand the system | docs/ARCHITECTURE.md | Only the entrypoint/module involved |
| Start or resume an autonomous run | docs/PIPELINE_RECOVERY.md, docs/WINDOWS_ONE_CLICK_CDP.md when Windows is involved | scripts/run_autonomous.py, scripts/windows_launcher.py, or the exact owning module |
| Run isolated Guoke/Research instances concurrently | docs/PARALLEL_RUNTIME.md | Run_WeChat_Drafts_Parallel.bat, scripts/parallel_launcher.py, scripts/global_worker_coordinator.py, scripts/parallel_runtime.py |
| Worker dispatch, process/session state, recovery | docs/PIPELINE_RECOVERY.md, docs/MODEL_GOVERNANCE.md | scripts/worker_orchestrator.py, scripts/opencode_cli_runner.py; inspect only named functions |
| Model discovery, role routing, cost/paid-call controls | docs/MODEL_GOVERNANCE.md | Search root scripts/ for the specific route/API symbol |
| Literature acquisition, PDF extraction, translation | docs/RESEARCH_ENGINE.md | scripts/prepare_full_articles.py, scripts/literature_harvester.py, scripts/literature_pdf_extractor.py, and the relevant tests |
| Browser/editor interaction | docs/BROWSER_AUTOMATION.md | scripts/browser_control.py and the matching browser tests |
| Draft save, media, collection, idempotency | docs/DELIVERY_SAFETY.md, then docs/PIPELINE_RECOVERY.md for interrupted saves | The exact delivery adapter and its tests |
| Topic selection and analytics | docs/EDITORIAL_GROWTH_STRATEGY.md | Relevant configuration and the selected script/test |
| Windows BAT/PowerShell parameter path | docs/WINDOWS_ONE_CLICK_CDP.md | The relevant BAT, PowerShell bridge, launcher, and focused tests |

Do not read every document in a row if only one concern is being changed. A task should normally begin with one operational document, one or two implementation modules, and the matching test file(s).


## Actual local BAT launch path (current supported entry)

The two account-specific BAT files are thin selectors over one shared launch/control path. They are not separate implementations of the publishing workflow.

```text
Run_WeChat_Drafts_Guoke.bat
  ACCOUNT=guoke_lowcarbon
                  \
                   +--> scripts/Run_WeChat_Drafts.ps1 -Account <account>
                  /             |
Run_WeChat_Drafts_Research.bat   |  load config/windows_runtime.json
  ACCOUNT=research_subscription  |  resolve configured Python/OpenCode CLI
  [Research-only --resume-run]   |
                                v
                    scripts/windows_launcher.py
                       | preflight / manual confirmation
                       | exact account-scope recovery discovery
                       v
                    scripts/run_autonomous.py
                       | one shared Autonomous Controller
                       | account-scoped leases and run manifest
                       v
                    run_controller(target_accounts)
                       | ordered account loop
                       v
                    scripts/run_daily_draft.py
                       run_daily_pipeline(account_name=<selected account>)
```

- Guoke BAT sets only `guoke_lowcarbon`; Research BAT sets only `research_subscription`. The Research BAT additionally accepts the explicit `--resume-run <id>` path. For an ordinary new run, both use the same PowerShell and Python launchers.
- `scripts/Run_WeChat_Drafts.ps1` is the shared Windows bootstrap. It reads the local, gitignored `config/windows_runtime.json`, then invokes `scripts/windows_launcher.py` with the selected account.
- `scripts/windows_launcher.py` owns the Windows launch boundary: manual preflight, the Worker-dispatch authorization policy, recovery discovery / exact Research resume resolution, log capture, and the final call to the shared `scripts/run_autonomous.py`. The account BATs currently default `WECHAT_DRAFTS_CONFIRM=YES`; `--ask-confirm` / `--confirm` switches to an interactive PROMPT gate.
- `scripts/run_autonomous.py` is the shared Controller entrypoint. Its `--accounts` argument selects one account or `all`; `run_controller()` obtains the corresponding leases, preflights the selected scope, and iterates the selected accounts.
- Inside that common Controller, each selected account is processed by the same `scripts/run_daily_draft.py:run_daily_pipeline(account_name=...)` implementation. Account configuration, run IDs, checkpoints, and delivery records remain account-scoped.
- The combined `Run_WeChat_Drafts.bat` invokes the same PowerShell bootstrap with its default `-Account all`, so it uses the same Controller for both accounts sequentially.
- Do not mistake `scripts/run_daily_draft.bat` / `scripts/run_daily.py --workflow drafts` for the current account-specific interactive BAT route. That is a legacy/internal compatibility entry into the older dual-account wrapper, not the shared launcher chain described above.

When a task concerns the actual local launch path, read in this order: the relevant root BAT, `scripts/Run_WeChat_Drafts.ps1`, `scripts/windows_launcher.py`, `scripts/run_autonomous.py`, and only then the relevant account pipeline function/tests. Do not load all of these files in full by default; search for the argument or function being traced and inspect bounded ranges.

## Large-file handling

Several modules and test files are intentionally substantial because they contain mature orchestration or regression evidence. Their size is not a reason to ingest them wholesale.

At the PR #58 baseline, the largest modules include:

- scripts/worker_orchestrator.py — about 584 KB
- scripts/prepare_full_articles.py — about 148 KB
- scripts/opencode_cli_runner.py — about 132 KB
- scripts/run_autonomous.py — about 112 KB
- scripts/run_daily_draft.py — about 111 KB
- scripts/pdf_vision_fallback.py — about 82 KB
- scripts/build_and_ingest_fresh_drafts.py — about 74 KB
- scripts/browser_control.py — about 66 KB

For these files:
1. Search first (for example, rg -n "function_or_class|error text" scripts tests).
2. Read the definition and immediate callers in bounded line ranges.
3. Read only the corresponding test(s), not the entire test directory.
4. Expand scope only when the call graph or failing test demonstrates a dependency.

Do not confuse documentation with implementation. Verify behavior in the active root code and tests; a comment or historical report alone does not prove current behavior.

## Reports and package copies

- LOCAL_SOURCE_SYNC_MANIFEST_20261129.md is a dated inventory, not a current source manifest or setup guide. Its archived copy is under docs/reports/archive/.
- Files under docs/reports/ are evidence/report artifacts. Read one only when the task references that report or needs its specific evidence.
- The .agents/skills/wechat-control/ subtree contains 40 bundled files copied from an earlier project snapshot. Root and bundle copies have diverged. For repository runtime changes, edit/test root files; update the bundle only for a deliberate Skill packaging/release.
- Do not perform broad synchronization of the bundle to root or root to bundle as a cleanup shortcut. Select the canonical file and preserve the runtime behavior.
