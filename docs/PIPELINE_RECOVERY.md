# Pipeline Recovery and Delivery Safety

## Runtime and account preflight evidence

Before any Worker dispatch, the controller writes `preflight.json` under the autonomous run directory. Its `runtime` section records the actual Python executable/version, platform, installed Playwright version, Microsoft Edge channel/version, configured OpenCode CLI executable, CLI version and restricted Worker Agent path. The account section records each configured persistent Profile path, while `wechat_sessions` is marked ready only after both authentication and the configured account-display-name selector have been verified. The `collection_assets` section validates all seven account-scoped album mappings, their album IDs, and each account's native profile-card template before any Worker work. The `--preflight-only` mode runs these checks without dispatching Workers, creating drafts, or creating a controller run.

This report is the source of truth for the environment used by a particular run. Do not infer the Python or Playwright version from another project or install a second Python environment merely because a different machine path appears in an old note.

The current multi-article draft transport reuses the authenticated Edge session and submits through the in-page `/cgi-bin/operate_appmsg` request. Official WeChat AppID/AppSecret values are not prerequisites for this browser transport; account publish, scheduled-publish and mass-send permissions remain disabled.

## Purpose and guarantee boundary

The daily draft workflow uses an explicit, account-scoped run directory and hash-verified checkpoints. A restart must identify the exact run with `--resume-run`; the program must never guess the latest run or mix two Official Accounts.

A checkpoint is reusable only when its input signature matches and every recorded output artifact still exists with the same size and SHA-256. A status string alone is not proof of completion.

The system distinguishes three kinds of state:

- **Local deterministic state:** source PDF, extraction bundle, generated covers, manifests, article Markdown/HTML and QC reports.
- **OpenCode Worker state:** role, model, job ID, input signature, terminal state and output artifact hash.
- **Remote WeChat state:** the delivery ledger and the actual saved `appmsgid`. Local checkpoints never override the remote delivery ledger.

The workflow does not publish or mass-send. Publication remains an explicit manual action.

## Run layout

Each invocation creates a unique run:

```text
data/daily_runs/YYYY-MM-DD/<account_key>/<run_id>/
  run_manifest.json
  run_state.json
  execution_events.jsonl
  bundle_plan.json
  source_context.json
  pdf_extraction_manifest.json
  uploaded_assets_manifest.json
  worker_summary.json
  slot1.md ... slot4.md
  slotN.manifest.json
  review_report.md
  review_report.manifest.json
  prepared_articles.json
  preflight_report.json
  delivery_result.json
  pipeline_run_summary.json
```

The `run_manifest.json` freezes the run ID, account and invocation settings. `run_state.json` is the current state snapshot. `execution_events.jsonl` is append-only. Do not hand-edit these files to make a failed stage appear complete.

An exclusive `.run-lease.json` is held for the entire process lifetime. A second invocation cannot resume the same run concurrently. After a process crash, a same-host lease is reclaimed only after the recorded PID is confirmed gone; a lease from another host or an unreadable lease fails closed and requires operator inspection.

## Stage sequence and reuse rules

| Stage | Durable output / signature | Resume behavior |
|---|---|---|
| SOURCE_ACQUISITION | Topic plan, DOI, PDF path and PDF SHA-256 | Reuse the exact saved plan and paper context. Reject a changed PDF. |
| PDF_EXTRACTION | Bundle, extracted full text, figure artifacts and manifest | Reuse only when PDF SHA-256, extractor contract and all output hashes match. |
| ASSET_GENERATION_UPLOAD | Cover files and CDN/file-ID manifest | Reuse the manifest only when all recorded output hashes match. If interrupted during upload, the uploader reconciles the media library by deterministic asset filename before uploading again. |
| WRITER_AND_REVIEW | Translation manifest/chunks, four Writer outputs/manifests, Reviewer report/manifest | Translation chunks and article slots resume independently. Reviewer PASS is reusable only for the exact slot and translation inputs. |
| ARTICLE_ASSEMBLY | The prepared four-article HTML payload | Reuse only when slot Markdown, cover/media manifest, collection config and renderer contract match. |
| DEDUPE_AND_PREFLIGHT | Preflight report | Always rerun against the current history ledger immediately before delivery. |
| DRAFT_DELIVERY | Delivery fingerprint, delivery ledger, appmsgid and saved-editor collection read-back | Reuse a confirmed draft; retry only the post-save collection operation when its saved appmsgid is known. An unknown create outcome is never blindly retried. |

When a stage's inputs change, that stage and its dependent downstream stages must be regenerated. Unrelated completed stages remain reusable.

## Worker job recovery

Every long-running Worker task follows this order:

1. Atomically persist a `starting` intent with the input signature and selected model before dispatch.
2. After dispatch returns, persist the exact `job_id` and `running` state.
3. On resume, first recover a matching Python-ready artifact (role, model, input signature and SHA-256); validate its contents before accepting it.
4. When no usable artifact exists, reconcile the exact Job and its Supervisor sidecar. Terminate only processes whose Job ownership is proved by PID + process-creation token, or by the unique Job-specific command line plus a live creation token for legacy child records.
5. Confirm both Supervisor and CLI child are stopped before marking the Job `interrupted` and releasing the chunk slot. If identity or termination is uncertain, keep the slot occupied and fail closed.
6. Retry the same chunk with the same input signature using a new Job ID only after the old process tree is confirmed stopped. Never run two Workers against one chunk.
7. Persist the output hash and terminal state before marking the higher-level stage complete.

The rules apply to translation chunks, the translation Reviewer, individual Writer slots and the final article Reviewer.

| Worker state | Recovery action |
|---|---|
| `completed` + valid output hash | Reuse the output; do not call the model again. |
| `running` / `outcome_unknown` + matching ready artifact | Recover and validate that exact result first; do not dispatch a replacement. |
| `running` / `outcome_unknown` + no usable result | Safely stop the verified Supervisor + CLI process tree. Retry only after both are confirmed stopped; otherwise retain the chunk lock. |
| `starting` without job ID | Stop for local CLI Job reconciliation. The process may have started before the controller lost its response. |
| `failed` / `interrupted` | Record the terminal result, then use the authorized fallback route or retry policy. |
| Input signature or authorized model route changed while a job is active | Stop; do not redirect the active task to a different input/model. |

A completed output is reusable only with a matching input signature, a matching output SHA-256, and the deterministic content checks. Writer slot caches do not rely on file length alone. Reviewer PASS caches additionally require exactly one explicit PASS verdict.

## Remote WeChat draft recovery

Draft creation is non-idempotent. The existing `DraftDeliveryLedger` remains authoritative:

- Persist the intent and content fingerprint before the create request.
- Persist a reliable `appmsgid` immediately after a confirmed response.
- If the request result is ambiguous, preserve `OUTCOME_UNKNOWN` and block another create request.
- If a saved `appmsgid` is known, resume only the post-save collection assignment against that same draft.
- Never infer remote success from a local run checkpoint, screenshot attempt, exception text or missing response.

**Operator reconciliation is still required** when the WeChat create response was lost and the ledger is `SUBMITTING` / `OUTCOME_UNKNOWN`. Inspect the correct account's draft box, determine whether the exact delivery exists, and reconcile the ledger before retrying. Automatic exact-match search/reconciliation of ambiguous drafts is not yet claimed by this version.

Native collection selection remains a separate post-save step. `DRAFT_SELECTION_VERIFIED` means the saved draft editor was reopened and every configured selection read back. It does not prove public album visibility. Public membership remains pending until a later authorized publication and a separate public album-list read-back.

## CLI

Create a new run (default behavior):

```powershell
python scripts/run_daily_draft.py --account guoke_lowcarbon
```

Resume the exact run printed by the first invocation:

```powershell
python scripts/run_daily_draft.py --account guoke_lowcarbon --resume-run 20261112T145000-a1b2c3d4
```

Equivalent unified entry point:

```powershell
python scripts/run_daily.py --workflow drafts --accounts guoke_lowcarbon --resume-run 20261112T145000-a1b2c3d4
```

The dual-account entry point also accepts `--resume-run`, but only with one explicit account:

```powershell
python scripts/run_dual_account_pipeline.py --accounts research_subscription --resume-run <run_id-or-exact-run-directory>
```

Do not use `--accounts all` with `--resume-run`: one run belongs to one account. Starting a new run and resuming an existing run are distinct operations. The resume command restores saved invocation settings; an `update_appmsgid` mismatch is rejected.

## Operational sequence for interruption testing

1. Run one account and record the emitted run ID.
2. Interrupt during a deterministic local stage, then resume the exact run. Verify prior hash-valid stages are reported as reused.
3. Interrupt while one Writer/Translator/Reviewer job is running. Verify the next invocation reattaches to the same job ID and does not dispatch a duplicate.
4. Interrupt during media upload. Verify the media-library filename reconciliation reuses uploaded objects.
5. Test delivery only after local stages pass. Do not simulate a lost WeChat response against a production account unless the operator is prepared to reconcile the remote draft manually.
6. Confirm no workflow stage publishes or mass-sends.

## Remaining qualification limits

- Unit tests and live Windows/Edge/OpenCode/WeChat qualification must run in the deployed local environment; a repository commit alone does not qualify real account behavior.
- Local OpenCode CLI Job records retain the PID, OS process-creation token, Session ID, input signature and process state. After restart, the controller treats a PID as the same Worker only when its creation token still matches; a reused or unverifiable PID is never terminated or reconciled through an unnecessary session-export call. The result remains `outcome_unknown` until process ownership/completion can be proved. A clean CLI exit without recoverable final output is also `outcome_unknown`, not a retryable failure. The controller records Worker slot, model, task hash, Agent hash and output identity; an orphan Job without a sidecar is reattached only on an exact match, while conflicting or multiple unresolved Jobs block dispatch. Writer and Reviewer calls use fresh sessions. Translator may continue an explicit, verified parent session when continuous-context translation is enabled; session reuse without an explicit session ID is rejected.
- The source harvester is resumed from a persisted plan and completed source context. If the process stops before the harvester has returned and the source context was written, source acquisition must run again; deterministic DOI pinning across an interruption inside the harvester is a future enhancement.
- Unknown WeChat draft creation outcomes still require operator reconciliation as described above.
- Public album membership is not proven until publication and subsequent public-list verification.

For desktop and browser setup, see [WINDOWS_ONE_CLICK_CDP.md](WINDOWS_ONE_CLICK_CDP.md). Draft-delivery gates are implemented in `scripts/delivery_safety.py` and `scripts/wechat_api.py`.


## Autonomous two-account Controller

The recommended entry point is:

```powershell
python scripts/run_autonomous.py
```

The Controller runs `guoke_lowcarbon` and `research_subscription` sequentially. It allocates both account-specific Pipeline Run IDs before invoking either pipeline, creates their existing `PipelineRunStore` records, and calls `run_daily_pipeline(..., resume_run=<same-id>)`. Thus the Controller does not fork or duplicate the existing eight-stage business workflow.

Controller records live under:

```text
data/autonomous_runs/YYYY-MM-DD/<controller_run_id>/
  controller_manifest.json
  events.jsonl
  worker_jobs.jsonl
  preflight.json
  Account_A/account_state.json
  Account_A/stdout.log
  Account_A/stderr.log
  Account_A/delivery_result.json
  Account_A/collection_result.json
  Account_B/...
  final_report.json
```

The Controller's manifest is atomically replaced; `events.jsonl` and `worker_jobs.jsonl` are append-only. Sensitive account credentials, cookies and access tokens must not appear in the report or logs. A single incomplete run is discovered automatically on the next invocation. Multiple incomplete runs require explicit `--resume-run`. The local process lease prevents two Controller instances from operating on the same run.

Account states are independent. A failed account remains `RECOVERY_REQUIRED`; a draft whose collection selection was not verified remains `COLLECTION_PENDING`. Both remain discoverable and resume with the same Pipeline Run ID. The existing `DRAFT_DELIVERY` checkpoint retries only the post-save collection operation when a known appmsgid exists. An ambiguous draft-create result remains blocked by `DraftDeliveryLedger` and must be reconciled; do not submit a second create request.

The Controller preflight validates local account/browser/collection configuration, both accounts' seven album mappings and native profile-card assets, profile directories, Playwright + Microsoft Edge launchability, both persistent WeChat sessions (no QR/2FA challenge) and their configured account identities, model routes and the free-only policy. The proven draft transport uses the authenticated Edge session and in-page `/cgi-bin/operate_appmsg`; official AppID/AppSecret environment variables are not prerequisites for this transport. The editor checks the account identity again before changing collection selections.

The Controller is draft-only. It does not call publish, scheduled-dispatch, scheduler, or mass-send code. Windows Task Scheduler can start the same controller daily at 01:00 through the independent launcher; the task is installed explicitly by the Windows setup script.

## Atomic Worker artifact handoff

Translator and Writer result handoff uses `scripts/worker_artifacts.py`:

1. A restricted OpenCode CLI Worker returns the complete deliverable as its final response. It does not write files or execute shell commands.
2. The Python CLI adapter writes the response to a separate staging path and creates a ready JSON marker bound to protocol version, role, model ID and exact input signature.
3. Python validates the marker and UTF-8 content, snapshots bytes to the final output through a temporary file plus atomic replace, and writes a SHA-256 receipt.
4. The local CLI Job record preserves the process PID, OpenCode Session ID, terminal state, usage and result hash. The controller reconciles that local Job rather than querying a Bridge service.
5. The global `data/runtime/opencode/pending_worker_jobs.jsonl` index allows the Controller to locate receipts even when translation artifacts live beside the paper package outside `data/daily_runs/`.

Never treat a file's mere existence, a PASS message, or a local artifact-ready state as proof that the remote Job completed. The final Reviewer still requires a completed local CLI Job and a valid report.
