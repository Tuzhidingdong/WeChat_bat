# Local deployment closure: vision candidate selection on the Project Model API

Deployed to `E:\Agent\WeChat` on 2026-12-03 for GitHub Issue #2.
Backup of the pre-fix files lives in `backups/vision_model_fix_20261203T000813/`.

| file | sha256 before | sha256 after | changed |
|---|---|---|---|
| scripts/opencode_model_catalog.py | 81ea56483a6a02e0 | ab984b10da410b80 | yes |
| scripts/opencode_model_router.py | 7909a9dfb28b8286 | 76356e22288a2fb6 | yes |
| scripts/pdf_vision_fallback.py | cfbc5a51a1dd5198 | 66a0485a031ce710 | yes |
| scripts/worker_orchestrator.py | 30ba93b4b58b1498 | 5a76c00ff8bea9d3 | yes |
| scripts/free_model_pool.py | a0a8777c4fae60d3 | e685c6e7da2a4f5d | yes |

## Root cause (measured on the deployment host)

- Go inference catalogue (`/inference/go/v1/models`, 35 cached models): 2 free, 0 free+image.
- Project Model API (`opencode api --standalone GET /api/model`, 548 models): 49 free, 25 free+image.
- `select_vision_candidates()` returned 0 candidates from the Go catalogue, which produced
  `NO_VISION_MODELS_AVAILABLE` -> chunk `NUMERIC_MISMATCH` -> `SOURCE_RECOVERY_REQUIRED`.
- After the fix the same function returns 25 free image-capable candidates.

## Second closure (2026-12-03): PR #14/#58 vision acceptance policy

The first closure (dynamic Project Model API vision candidates) was deployed from the older local
scripts and accidentally re-introduced strict translation content validation on visual-model
output. This closure restores the upstream user policy while keeping the dynamic candidate fix:

| file | policy |
|---|---|
| scripts/pdf_vision_fallback.py | both vision acceptance paths accept the visual Chinese translation after completeness/readability/truncation/internal-placeholder checks, evidence records alidator_reason=SKIPPED_BY_USER_REQUEST + ision_translation_unvalidated=true; no alidate_translation_chunk on vision output |
| scripts/worker_orchestrator.py | _try_vision_recovery() records post_recovery_validation.is_valid=None / reason_code=SKIPPED_BY_USER_REQUEST instead of re-validating; fine-grained ull_val becomes an explicit SKIPPED result when any subchunk used vision recovery; two subchunk vision-evidence reuse paths no longer re-validate; top-level cache reuse gate passes vision-recovered chunks without strict validation |
| 	ests/test_numeric_mismatch_pdf_vision_recovery.py | test_1 asserts a deliberately numeric-mismatched but readable visual translation is accepted directly with the SKIPPED marker; test_4 asserts the visual translation is never re-validated; test_8 asserts ordinary text translations still fail strict validation |
