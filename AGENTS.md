# Agent instructions

This file is intentionally short. Use docs/REPO_MAP.md to select the smallest relevant set of project references.

## Context loading
- First pass: read only this file and docs/REPO_MAP.md. Read the Skill entrypoint only for a Skill-specific task.
- Do not recursively load the repository, every document, all tests, or entire large Python modules. Search for the target symbol and inspect a narrow range.
- Active runtime source of truth: root scripts/, tests/, config/, and docs/.
- .agents/skills/wechat-control/{scripts,tests,config,docs} is a portable Skill bundle snapshot. It may lag the active repository. Do not use its copied implementation as evidence of current runtime behavior; update it only for an explicit Skill packaging/release task.
- docs/archive/ and docs/reports/ are historical records, not current instructions.

## Work boundaries
- Default role for local Agent work is tester/acceptance. Do not redesign or implement algorithms unless the task explicitly authorizes development.
- Prefer minimal, targeted changes. Preserve mature BAT entrypoints, run identities, checkpoints, and unrelated work.
- Use an independent branch for delivery. Do not rewrite main, an existing PR branch, or another agent's worktree; do not merge unless explicitly authorized.
- Report actual artifacts and evidence. A BAT launch, Controller discovery, CI result, or test count alone is not proof that a real draft was saved.

## Operational safety
- Default operation is draft-only. Do not publish, mass-send, schedule publication, initiate a real WeChat login/session, run a BAT, or resume a live run unless the user explicitly authorizes that exact operation.
- A resume must use the exact run/controller identity. Never substitute a date, "latest", or a fresh-run fallback. Ambiguous remote side effects require reconciliation before retry.
- Never commit credentials, cookies, access tokens, browser profiles, private account configuration, or private article/draft content. Do not include them in diagnostics or artifacts.
