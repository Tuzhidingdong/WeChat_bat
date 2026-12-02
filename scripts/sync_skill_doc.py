from __future__ import annotations

from pathlib import Path
import shutil


REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SKILL = REPO_ROOT / ".agents" / "skills" / "wechat-control" / "SKILL.md"
COMPATIBILITY_SKILL = REPO_ROOT / "SKILL.md"
GLOBAL_SKILL_DIR = Path.home() / ".gemini" / "config" / "skills" / "wechat-control"
GLOBAL_SKILL = GLOBAL_SKILL_DIR / "SKILL.md"

COMPATIBILITY_CONTENT = """# WeChat_control Skill — Compatibility Entry

The canonical Skill specification is maintained at:
.agents/skills/wechat-control/SKILL.md

This file is a discovery pointer only. Do not maintain a second independent set of workflow rules here.
Read the canonical Skill and its linked documents under docs/ for current project behavior.

Key contracts:
- All OpenCode Go calls use the shared project model catalogue and free-first router.
- Academic deep-read work keeps deterministic literature acquisition/PDF extraction and uses a separate full-text Translation Worker.
- Writer and Reviewer are separate roles. Exactly one explicit Reviewer PASS is required before draft assembly.
- Public publishing and fan mass-send remain separately authorized.
"""


def main() -> None:
    if not CANONICAL_SKILL.is_file():
        raise FileNotFoundError(f"Canonical skill not found: {CANONICAL_SKILL}")

    content = CANONICAL_SKILL.read_text(encoding="utf-8").rstrip() + "\n"
    GLOBAL_SKILL_DIR.mkdir(parents=True, exist_ok=True)
    GLOBAL_SKILL.write_text(content, encoding="utf-8")
    print(f"Synced canonical Skill: {GLOBAL_SKILL}")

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
