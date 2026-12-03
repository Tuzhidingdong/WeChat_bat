# Agent instructions

## First read

1. Read this file.
2. Read [docs/REPO_MAP.md](docs/REPO_MAP.md).
3. Open only the task-specific source files and tests identified there.

Do not recursively read the repository, all documentation, all tests, or entire large Python modules. Search for the target symbol and inspect a narrow line range with its immediate callers.

## Source of truth

- Active runtime: root `scripts/`.
- Automated tests: root `tests/`.
- Checked-in configuration examples: root `config/`.
- Current operating contracts: root `docs/`.
- `tools/ucas-webvpn/` is a separate optional utility. Ignore it for WeChat pipeline work.

There is no mirrored Skill implementation or second runtime tree in this repository. Do not look for or recreate one.

## Work boundaries

- Default role for local Agent work is tester/acceptance. Do not redesign algorithms unless explicitly authorized.
- Prefer minimal changes. Preserve BAT entrypoints, run identities, checkpoints, model routing, Worker safety and draft-delivery gates.
- Use an independent delivery branch. Do not rewrite `main`, an existing PR branch, or another agent's worktree; do not merge unless authorized.
- Report actual artifacts and evidence. A BAT launch, Controller discovery, CI result or test count alone does not prove a real draft was saved.

## Operational safety

- Default operation is draft-only. Do not publish, mass-send, schedule publication, initiate a real login/session, run a BAT, or resume a live run unless the user explicitly authorizes that exact operation.
- Resume only by the exact run/controller identity. Never substitute a date, “latest”, or a fresh-run fallback.
- Never commit credentials, cookies, access tokens, browser profiles, real account configuration, private article content or local runtime data.
