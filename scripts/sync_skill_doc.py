from __future__ import annotations

from pathlib import Path
import shutil


REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SKILL = REPO_ROOT / ".agents" / "skills" / "wechat-control" / "SKILL.md"
COMPATIBILITY_SKILL = REPO_ROOT / "SKILL.md"
GLOBAL_SKILL_DIR = Path.home() / ".gemini" / "config" / "skills" / "wechat-control"
GLOBAL_SKILL = GLOBAL_SKILL_DIR / "SKILL.md"

# Install only the navigation and task-specific references needed by the compact
# Skill. Do not copy the entire repository or its large source/test trees.
SKILL_DOCS = (
    "REPO_MAP.md",
    "ARCHITECTURE.md",
    "BROWSER_AUTOMATION.md",
    "DELIVERY_SAFETY.md",
    "EDITORIAL_GROWTH_STRATEGY.md",
    "MODEL_GOVERNANCE.md",
    "PIPELINE_RECOVERY.md",
    "RESEARCH_ENGINE.md",
    "WECHAT_OPERATIONS.md",
    "WINDOWS_ONE_CLICK_CDP.md",
)

COMPATIBILITY_CONTENT = """# WeChat_control Skill — Compatibility Entry

The canonical Skill specification is maintained at:
.agents/skills/wechat-control/SKILL.md

For repository navigation, start with AGENTS.md and docs/REPO_MAP.md.
Do not maintain a second independent set of workflow or model rules here.
Load only task-specific docs and bounded source/test ranges.

Root scripts/, tests/, config/, and docs/ are authoritative for this
repository. The .agents/skills/wechat-control/ code/docs are a portable
distribution snapshot and may lag. Automated delivery remains draft-only.
"""


def main() -> None:
    if not CANONICAL_SKILL.is_file():
        raise FileNotFoundError(f"Canonical skill not found: {CANONICAL_SKILL}")

    GLOBAL_SKILL_DIR.mkdir(parents=True, exist_ok=True)
    content = CANONICAL_SKILL.read_text(encoding="utf-8").rstrip() + "\n"
    GLOBAL_SKILL.write_text(content, encoding="utf-8")
    print(f"Synced canonical Skill: {GLOBAL_SKILL}")

    docs_target = GLOBAL_SKILL_DIR / "docs"
    for relative_path in SKILL_DOCS:
        source = REPO_ROOT / "docs" / relative_path
        if not source.is_file():
            raise FileNotFoundError(f"Required Skill reference is missing: {source}")
        destination = docs_target / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        print(f"Synced reference: {destination}")

    COMPATIBILITY_SKILL.write_text(COMPATIBILITY_CONTENT, encoding="utf-8")
    print(f"Updated compatibility pointer: {COMPATIBILITY_SKILL}")

    render_source = REPO_ROOT / "scripts" / "render_wechat.py"
    render_target = GLOBAL_SKILL_DIR / "scripts" / "render_wechat.py"
    if render_source.is_file():
        render_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(render_source, render_target)
        print(f"Copied renderer: {render_target}")


if __name__ == "__main__":
    main()
