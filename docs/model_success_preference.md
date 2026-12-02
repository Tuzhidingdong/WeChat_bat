# Dynamic model success preference

The preference layer is advisory state, not model authorization. It only reorders candidates already returned by the current live OpenCode catalogue and the existing role policy.

## Runtime state

The project-local file is:

`data/runtime/opencode/model_selection_state.json`

Schema version 1 stores one latest-success record per role, task scope, and profile scope:

```json
{
  "schema_version": 1,
  "updated_at": "2026-12-02T00:00:00+00:00",
  "records": {
    "translator|pdf_text_translation|default": {
      "schema_version": 1,
      "role": "translator",
      "task_scope": "pdf_text_translation",
      "profile_scope": "default",
      "model_id": "provider/model-id",
      "last_success_at": "2026-12-02T00:00:00+00:00",
      "success_count": 2,
      "verification_category": "translator_pdf_text_validation_artifact_provenance",
      "catalog_snapshot_sha256": "<sha256>",
      "policy_fingerprint": "<sha256>"
    }
  }
}
```

The state stores no prompts, article text, cookies, tokens, or credentials. Records expire after 30 days. Missing/corrupt/oversized files, unknown schemas, malformed records, expired records, or model IDs absent from the current role route are ignored. Writes use a same-directory temporary file, fsync, atomic replace, an in-process reentrant lock, and an OS-level cross-process lock. Failure to persist preference never blocks a Worker.

Set `dynamic_success_preference_enabled` to `false` in `config/opencode_models_policy.json` to disable both reading and writing dynamic preference. The default is enabled; existing account configs need no changes.

## Task scopes and success gates

| Role | Task scope | Success is recorded only after |
|---|---|---|
| Translator | `pdf_text_translation` | All chunks pass the existing numeric/unit/placeholder validation and artifact receipt checks; the confirmed text Worker artifact passes the provenance gate and the article quality gate. Unvalidated PDF/Vision fallback output is excluded. |
| Reviewer | `pdf_translation_review` | A completed translation review has a valid PASS/FAIL report, and any issue evidence correction is accepted. Truncated reports and failed evidence correction are excluded. |
| Reviewer | `wechat_article_editorial_review` | Structured report parsing succeeds with the expected attempt ID and article hashes; only `VALID_PASS`/`VALID_FAIL` results count. |
| Writer | `paper_article_authoring` or `general_article_authoring` | The Worker is completed, the artifact receipt/hash is accepted, and the existing heading and Chinese-character-count checks pass. |

Writer may use a stable `account_key` as a profile scope when one is provided; otherwise the scope is `default`. Roles without an implemented Worker path and explicit quality gate are not recorded.

## Ordering and diagnostics

The last-success model is promoted to the front of its existing price tier only. Free candidates remain ahead of paid candidates. After the remembered model, static `preferred_model_ids` and the original deterministic fallback order remain intact. Current availability/cooldown ordering still applies; a cooling model is not promoted. A model missing from the current live authorized route is never reintroduced.

New Jobs may use the remembered preference. Active or resumed Jobs bypass it and continue with the model ID in their existing Job checkpoint. Usage diagnostics include `selection_reason` (`last_success`, `static_preferred`, `catalog_order`, `cost_order`, or `cooldown_skip`) and the policy/catalog fingerprints.

This change does not alter real-time catalogue fail-closed behavior, allowlists, price parsing, free-first policy, paid fallback permissions/budgets, task-capability filtering, Worker retry/recovery, Job identity, artifact receipts, draft saving, uploading, or publishing.
