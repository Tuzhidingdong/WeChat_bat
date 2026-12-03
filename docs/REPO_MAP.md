# Repository map

Use this as a directory, not as a request to read every listed file. The root runtime and tests are authoritative; do not load a whole subsystem unless a concrete task requires it.

## Canonical layout

- `AGENTS.md`: agent work and safety rules.
- `README.md`: project overview and supported entrypoints.
- `SKILL.md`: short repository entrypoint; there is no mirrored bundle.
- `scripts/`: active runtime.
- `tests/`: automated tests.
- `config/`: examples only; real account config is local and ignored.
- `docs/`: current operational references.
- `tools/ucas-webvpn/`: separate optional UCAS utility, unrelated to WeChat runs.

## Read by task

| Task | Start with | Then inspect only |
|---|---|---|
| Windows setup / launch | `WINDOWS_ONE_CLICK_CDP.md` | `scripts/windows_launcher.py`, the selected BAT and its PowerShell launcher |
| Run identity / resume / recovery | `PIPELINE_RECOVERY.md` | `scripts/run_autonomous.py`, `scripts/pipeline_resume.py` |
| Main draft workflow | `README.md` | `scripts/run_daily.py`, `scripts/run_daily_draft.py` |
| Model selection / cost / Worker dispatch | `MODEL_GOVERNANCE.md`; `model_success_preference.md` for the advisory last-success ordering | `scripts/opencode_model_catalog.py`, `scripts/opencode_model_router.py`, `scripts/opencode_cli_runner.py` |
| Translation / numeric checks | `MODEL_GOVERNANCE.md` | `scripts/worker_orchestrator.py`, `scripts/translation_validator.py`, corresponding tests |
| PDF / figures / source provenance | — | `scripts/prepare_full_articles.py`, `scripts/literature_harvester.py`, `scripts/literature_pdf_extractor.py`, `scripts/pdf_vision_fallback.py`, `scripts/provenance_gate.py` |
| Browser / editor / collection | `WINDOWS_ONE_CLICK_CDP.md` | `scripts/edge_cdp.py`, `scripts/browser_control.py`, `scripts/native_collection_assigner.py` |
| Draft delivery correctness | `PIPELINE_RECOVERY.md` | `scripts/delivery_safety.py`, `scripts/wechat_api.py`, `scripts/save_draft_auto.py` |
| Optional parallel accounts | `PARALLEL_RUNTIME.md` | `scripts/parallel_launcher.py`, `scripts/parallel_runtime.py`, `scripts/global_worker_coordinator.py` |

## Existing current documents

- `WINDOWS_ONE_CLICK_CDP.md`
- `PIPELINE_RECOVERY.md`
- `MODEL_GOVERNANCE.md`
- `PARALLEL_RUNTIME.md)

Do not invent links to documents that are not present in this list.

## Large-module reading rule

Some mature controllers and orchestration modules are large. Never fetch them in full by default.

1. Search for the exact function/class, error string or call site (for example, `rg -n "target_symbol" scripts tests`).
2. Read the definition and immediate callers in bounded line ranges.
3. Read only the corresponding test(s).
4. Expand the scope only when the call graph or failing test demonstrates a dependency.

## Historical material

Historical reports are not current instructions and should be opened only when a task explicitly needs their evidence. Do not load archived manifests or prior task reports as general project context.
