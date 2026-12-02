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
