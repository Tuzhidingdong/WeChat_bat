# WeChat_control

A source-backed research and editorial system for preparing and verifying WeChat Official Account drafts. The repository contains a deterministic Python pipeline, OpenCode Worker orchestration, research/PDF processing, and guarded WeChat draft-delivery tooling.

## Start here

- **Agent navigation and context-efficient file selection:** [docs/REPO_MAP.md](docs/REPO_MAP.md)
- **System architecture:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Windows entrypoints and recovery:** [docs/WINDOWS_ONE_CLICK_CDP.md](docs/WINDOWS_ONE_CLICK_CDP.md)
- **Explicit isolated dual-account runtime:** [docs/PARALLEL_RUNTIME.md](docs/PARALLEL_RUNTIME.md)
- **Run state, checkpoints, and recovery rules:** [docs/PIPELINE_RECOVERY.md](docs/PIPELINE_RECOVERY.md)
- **Research and full-text translation:** [docs/RESEARCH_ENGINE.md](docs/RESEARCH_ENGINE.md)
- **Model catalogue and Worker governance:** [docs/MODEL_GOVERNANCE.md](docs/MODEL_GOVERNANCE.md)
- **Browser automation:** [docs/BROWSER_AUTOMATION.md](docs/BROWSER_AUTOMATION.md)
- **Draft delivery correctness:** [docs/DELIVERY_SAFETY.md](docs/DELIVERY_SAFETY.md)
- **Editorial strategy:** [docs/EDITORIAL_GROWTH_STRATEGY.md](docs/EDITORIAL_GROWTH_STRATEGY.md)

## Operating boundary

The supported automated workflow prepares drafts and verifies saved draft state. Public publication, scheduled publication, and fan mass-send are outside the automated workflow. A saved draft is not evidence of publication or public collection membership.

For Windows operation, use the account-specific BAT entrypoint only after reading its current instructions. Run_WeChat_Drafts_Parallel.bat is explicit opt-in and uses isolated per-account runtime instances plus a shared resource coordinator; it does not change the default single-account BAT behavior. Read docs/PARALLEL_RUNTIME.md before using it. For recovery, identify the exact run/controller ID first; never resume by date or "latest", and never create a replacement run to hide an ambiguous outcome.

## Repository layout

- scripts/ — active runtime implementation.
- tests/ — active tests; select only the tests relevant to the change.
- config/ — checked-in configuration and examples. Keep real account secrets and local runtime state out of Git.
- docs/ — current architecture, governance, workflow and operational references.
- .agents/skills/wechat-control/ — portable Skill bundle snapshot. Its copied scripts/tests/config/docs are not the active implementation source for this repository and may lag root files.
- docs/archive/ and docs/reports/ — historical snapshots and task reports.

## Development checks

The CI workflow is the canonical source for the current dependency set and test matrix. For a focused change, run the narrowest relevant tests first; use the repository workflow for broader regression validation. Do not report an unexecuted test as passed.
