# Independent dual-account runtime

## Scope

Run_WeChat_Drafts_Parallel.bat is the explicit entry point for running Guoke and Research in two independent runtime instances. The existing Run_WeChat_Drafts_Guoke.bat, Run_WeChat_Drafts_Research.bat, and combined Run_WeChat_Drafts.bat are not changed and do not enable parallel mode by default.

The parallel launcher never publishes articles, schedules publication, mass-sends, submits drafts for review, or enables a paid-model fallback. It invokes the existing manual draft-only launcher for each account after a shared preflight and one manual confirmation.

## Runtime layout

The default external runtime root is %LOCALAPPDATA%\WeChatDraftParallel (override with -ParallelRoot). It is outside the repository checkout:

    WeChatDraftParallel/
      shared/
        coordinator.sqlite3
        editorial/
          history_ledger.json
          history_ledger.json.lock
          candidate_reservations.json
          candidate_reservations.json.lock
        .parallel-launcher.lock
      instances/
        guoke_lowcarbon/
          .parallel_instance.json
          config/                 # account-filtered local JSON config
          data/                   # controller, pipeline, Worker jobs, checkpoints, caches
          logs/
          scripts/
          .opencode/agents/
        research_subscription/
          .parallel_instance.json
          config/
          data/
          logs/
          scripts/
          .opencode/agents/

The launcher copies the active source code and the two existing restricted Worker Agent policy files to each instance. It excludes .git, local data, logs, environment files, .opencode machine/provider configuration, and all configured browser-profile directory trees. JSON configuration is filtered recursively to retain only the selected account. It copies only that account's native profile-card asset when collections are enabled.

The two profile_dir values remain absolute external paths from the local config/accounts.json. The launcher verifies that both are present and non-overlapping. It does not copy, clean, recreate, or delete either Edge Profile or its cookies. The preflight still opens each configured profile in the existing authenticated headless-session verification path.

The cross-account editorial history and active candidate reservations are deliberately shared: this preserves the repository's existing cross-account anti-duplicate rule. Before starting, a newer legacy-checkout history ledger is synchronized into the shared directory; after the selected children reach terminal states, the shared ledger is synchronized back. Do not run the legacy single-account BATs concurrently with the parallel entrypoint because their local file locks are independent. The weekly topic plan is a shared user-level strategy input because it has separate account-specific sections and explicit custom-topic account membership; the instances read only their own section. Topic-learning state is initialized separately in each instance with that account's learned weights. All Controller/Pipeline runs, Worker Job records, Supervisor sidecars, checkpoints, logs, caches, model-success preferences, analytics and reports remain per-instance.

Only the two existing restricted Worker Agent policy files are copied from .opencode/agents. The rest of .opencode, including machine/provider settings and credentials, is excluded from instance deployment.

## Start and monitor

1. Configure the existing Windows Python/OpenCode runtime with scripts/Initialize_WeChat_Drafts.ps1.
2. Ensure local, gitignored config/accounts.json, config/browser.json, and (unless explicitly skipping collections) config/collections.json exist. Ensure the two existing restricted Worker Agent policy files are present under .opencode/agents. Never commit real credentials.
3. Launch Run_WeChat_Drafts_Parallel.bat. By default it selects both accounts and starts them concurrently.
4. Both selected account instances run isolated preflight checks. A failure in any selected account stops before Worker dispatch. Once all selected instances pass, type YES at the single manual confirmation prompt.
5. The launcher starts the selected account launchers without waiting for one to finish first. Each child's console output is prefixed by account; process PID, instance ID, Controller Run ID, Pipeline Run ID, status and current stage are reported. A failure in one child does not terminate the other.

Useful switches (PowerShell parameter syntax):

    # Use a different external runtime root
    .\Run_WeChat_Drafts_Parallel.bat -ParallelRoot "D:\WeChatDraftParallel"

    # Run one isolated account (default is both)
    .\Run_WeChat_Drafts_Parallel.bat -Account guoke_lowcarbon

    # Explicitly omit native collection assignment, matching the existing single-account option
    .\Run_WeChat_Drafts_Parallel.bat -SkipCollections

    # Resume exact, account-bound Controller or Pipeline run IDs
    .\Run_WeChat_Drafts_Parallel.bat -ResumeGuokeRun "<guoke-run-id>" -ResumeResearchRun "<research-run-id>"

    # Print redacted coordinator/lease/capacity/cooldown/budget status
    .\scripts\Run_WeChat_Drafts_Parallel.ps1 -Status

    # Non-interactive invocation only after the operator has reviewed all selected preflight reports
    .\Run_WeChat_Drafts_Parallel.bat -Confirm

-Confirm bypasses the interactive YES prompt; it does not bypass any selected-account preflight. Prefer the interactive prompt for ordinary desktop use.

When no explicit resume ID is supplied, each selected instance uses the existing exact-account recoverable-run discovery within its own instance root. Explicit resume validates the account, instance ID, runtime root, Controller target account, and Pipeline mapping. A Guoke run cannot be resumed from Research and vice versa. Completed runs are not replayed. The existing single-account BATs retain their original behavior, but do not run them while the parallel runtime is active: those legacy entrypoints do not use the isolated instance's global lease.

## Shared coordinator policy

The coordinator uses a local SQLite database in WAL mode and BEGIN IMMEDIATE transactions for lease, request-admission, cooldown, and budget mutations. Worker leases enforce global, per-account, per-model and per-Provider active limits in the same transaction. Set WECHAT_PARALLEL_MODEL_MAX_WORKERS and WECHAT_PARALLEL_PROVIDER_MAX_WORKERS before launch to override their defaults. Defaults are conservative and can be set with environment variables before launch:

| Resource | Default |
|---|---:|
| Global active Worker leases | 2 |
| Active Workers per account | 1 |
| Active Workers per model | 2 |
| Active Workers per Provider | 2 |
| Global rolling RPM | 3 |
| Global rolling TPM | 1,600,000 |
| Per-account rolling RPM / TPM | 3 / 1,600,000 |
| Per-model rolling RPM / TPM | 3 / 1,600,000 |
| Per-Provider rolling RPM / TPM | 3 / 1,600,000 |
| Minimum interval between requests | 15 seconds |
| Per-account / global daily cost budget | USD 0 / USD 0 |

The global token admission uses estimated input/output tokens until actual usage is available. A completed Worker reconciles the request event to its actual token count. When actual usage is unknown, the estimate remains, conservatively consuming quota for the rolling window.

Daily budget estimates are reserved before dispatch. Known actual usage reconciles the reservation. Unknown price or unknown usage does not create additional spending authority; an unreconciled reservation remains reserved. The existing model allowlist, free-only policy, paid_fallback_enabled=false, allow_over_limit=false, unknown-price exclusion, and zero budget defaults remain in effect.

A 429 or other classified model/provider cooldown is written to the same DB and is visible to both account instances. Model-success preference state remains in the account instance.

Controller and Worker leases store host, PID and process-start identity, with heartbeats. Worker Job records and Supervisor sidecars also carry account_key, instance_id, runtime_root, controller_run_id, pipeline_run_id and coordinator lease identity for exact recovery ownership. A lease is removed only when the original process identity is proven gone. PID reuse, inaccessible process identity, another host, missing/corrupt Job sidecar, or database errors are not treated as proof of death. Any ambiguity blocks new dispatch rather than opening capacity. A controller lease is not released while its Worker process is still alive or unverified.

The --status option reports active leases, Worker counts by account/model/Provider, recent request counts/tokens/wait time, active cooldowns and daily budget reservations. It does not expose prompts, tokens, cookies or raw headers.

## Deployment refresh and rollback

The launcher refreshes the code copy only after the shared coordinator reports no active or unverifiable controller/Worker leases. It preserves the instance data and logs directories and recreates only that account's filtered config directory. If the DB cannot be read or any lease remains active/unknown, code refresh is blocked.

To roll back:

1. Stop starting new parallel runs. Let every selected account process reach a terminal result, or stop it through the existing controller recovery/cancellation path.
2. Run Run_WeChat_Drafts_Parallel.ps1 -Status and confirm there are no active controller or Worker leases. An unknown lease is not safe to delete by age.
3. Back up the external shared directory and each instance's data and logs directories.
4. Stop using the parallel BAT. The original single-account BATs remain available and use the original checkout/runtime paths.
5. Only after verifying that no process uses the parallel root, archive or remove the external parallel root. Do not delete the original checkout's data, logs, account config or Edge Profiles.

If the coordinator database is missing while either instance already contains runtime state, startup refuses to create a new empty DB. Restore the original database before resuming. If SQLite is unreadable/corrupt or a process identity cannot be verified, preserve the DB, Job record and Supervisor sidecar. Identify the exact process/Job and reconcile it first; do not delete the lease file or DB to force a restart.

## Automated verification and deployment boundary

The synthetic unit tests use temporary folders, fake account JSON, fake Profile directories and fake profile-card files. They do not require WeChat credentials, a real Edge Profile, browser cookies, OpenCode credentials or publication access.

GitHub Actions runs the coordinator and instance-isolation tests on the supported Python matrix and on Windows. The synthetic launcher integration test starts two real child processes and verifies their start windows overlap; it also verifies one child's failure does not terminate the other. The actual desktop/WeChat account workflow is not executed by CI: it requires the operator's local account configuration, Edge Profiles and authorized manual run. The issue implementation itself does not access or modify the local WeChat workspace or any real account Profile.
