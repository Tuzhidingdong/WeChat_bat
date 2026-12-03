# WeChat_bat

A source-backed system for researching scientific literature and preparing verified WeChat Official Account drafts.

## Start here

- [Repository map](docs/REPO_MAP.md): canonical code locations and the smallest files to read for each task.
- [Windows operation](docs/WINDOWS_ONE_CLICK_CDP.md): setup, account-specific entrypoints and local browser connection.
- [Pipeline recovery](docs/PIPELINE_RECOVERY.md): run identity, checkpoints and safe recovery.
- [Model governance](docs/MODEL_GOVERNANCE.md): model discovery, routing, cost controls and Worker execution.
- [Parallel runtime](docs/PARALLEL_RUNTIME.md): optional isolated dual-account execution.

## Supported entrypoints

- `Run_WeChat_Drafts.bat`: legacy combined workflow; processes both accounts sequentially.
- `Run_WeChat_Drafts_Guoke.bat`: Guoke account only.
- `Run_WeChat_Drafts_Research.bat`: Research account only.
- `Run_WeChat_Drafts_Parallel.bat`: isolated concurrent execution of both accounts; use this for a true dual-account parallel run and read the parallel-runtime guide first.
- `scripts/run_autonomous.py`: controller and exact-run recovery implementation.

## Repository boundaries

- `scripts/`: active WeChat runtime and its reusable support modules.
- `tests/`: automated regression tests. Select the relevant files; do not run side-effecting manual scripts as tests.
- `config/`: checked-in examples only. Real account configuration and runtime state stay local and untracked.
- `docs/`: current operational and implementation references.
- `tools/ucas-webvpn/`: an optional, separate UCAS WebVPN utility; it is not part of the WeChat pipeline.

There is one authoritative runtime tree. Historical one-off article builders, upload experiments and screenshot scripts are not part of the supported workflow.

## Safety

The automated workflow prepares and verifies drafts. It does not publish, schedule publication, submit for review or mass-send. A successful process exit is not proof of a saved draft; require the verified draft state and its read-back evidence.
