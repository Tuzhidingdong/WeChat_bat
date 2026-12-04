"""OpenCode Go Free Dual-Worker Orchestrator
Dynamically discovers free models from the OpenCode catalog/bridge to generate and audit multi-article bundles.
File-Drop pattern: drafts are written directly to disk to eliminate Supervisor output tax.
Upgraded with Stage 2 -> Stage 3 Grounded Figure & Verbatim Caption Injection for Slot 1.
"""
from __future__ import annotations
import contextlib
import sys
import os
import json
import shutil
import subprocess
import time
import re
from pathlib import Path
from datetime import datetime
from urllib.parse import urlencode

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def count_chinese_chars(text: str) -> int:
    """Counts Chinese characters (CJK Unified Ideographs)."""
    return len(re.findall(r"[\u4e00-\u9fff]", text))


DEFAULT_OPENCODE_BRIDGE_DIR = r"E:\AI_Confinguration\opencode-go-bridge"
OPENCODE_BRIDGE_DIR = Path(
    os.getenv("OPENCODE_BRIDGE_DIR") or DEFAULT_OPENCODE_BRIDGE_DIR
)
if OPENCODE_BRIDGE_DIR.exists():
    sys.path.insert(0, str(OPENCODE_BRIDGE_DIR))

try:
    import opencode_go_worker_core as core
    HAS_OPENCODE = True
except ImportError:
    HAS_OPENCODE = False

BRIDGE_LOCK_PATH = Path("data/locks/opencode_bridge.lock")


@contextlib.contextmanager
def opencode_bridge_lock(
    timeout_seconds: float = 900.0,
    poll_interval: float = 2.0,
    lock_path: Path | None = None,
):
    """Cross-process Windows/POSIX file lock to serialize opencode-go-bridge calls."""
    target = lock_path or BRIDGE_LOCK_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o666)
    acquired = False
    deadline = time.monotonic() + timeout_seconds
    try:
        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"0")
                except OSError:
                    pass
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {timeout_seconds:.1f}s waiting for opencode-go-bridge lock ({target})"
                        )
                    time.sleep(poll_interval)
        else:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {timeout_seconds:.1f}s waiting for opencode-go-bridge lock ({target})"
                        )
                    time.sleep(poll_interval)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)

def _extract_free_model_ids_from_catalog(models: list[dict]) -> list[str]:
    """Return provider-qualified IDs for available zero-cost free models."""
    free_ids: list[str] = []
    seen: set[str] = set()
    for item in models:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status in {"disabled", "inactive", "deprecated", "unavailable"}:
            continue
        if item.get("enabled") is False or item.get("available") is False:
            continue

        local_id = item.get("id") or item.get("modelID")
        provider_id = item.get("providerID") or item.get("provider_id")
        if not isinstance(local_id, str) or not local_id.strip():
            continue
        model_id = f"{provider_id.strip()}/{local_id.strip()}" if isinstance(provider_id, str) and provider_id.strip() else local_id.strip()

        cost = item.get("cost")
        if not isinstance(cost, dict):
            continue
        cache = cost.get("cache") if isinstance(cost.get("cache"), dict) else {}
        prices = (
            cost.get("input"),
            cost.get("output"),
            cost.get("cache_read", cache.get("read")),
            cost.get("cache_write", cache.get("write")),
        )
        if any(p is None or isinstance(p, bool) or not isinstance(p, (int, float)) or p != 0 for p in prices):
            continue

        if model_id not in seen:
            seen.add(model_id)
            free_ids.append(model_id)
    return free_ids


def discover_free_models(project_root: str | Path | None = None, timeout_seconds: int = 30) -> list[str]:
    """Dynamically discover zero-cost free models from the OpenCode CLI or bridge."""
    root = Path(project_root or Path.cwd()).resolve()

    if HAS_OPENCODE and hasattr(core, "CLIENT") and hasattr(core.CLIENT, "inspect"):
        try:
            info = core.CLIENT.inspect(raw_root=str(root))
            if isinstance(info, dict):
                raw_models = info.get("models") or info.get("available_models") or []
                if isinstance(raw_models, list):
                    found = _extract_free_model_ids_from_catalog(raw_models)
                    if found:
                        return found
        except Exception:
            pass

    configured = os.environ.get("OPENCODE_CLI_PATH", "").strip().strip('"')
    executable = configured if configured and Path(configured).is_file() else shutil.which("opencode")
    if not executable:
        return []

    query = urlencode({"location[directory]": str(root)})
    args = ["api", "--standalone", "GET", f"/api/model?{query}"]
    exe_path = Path(executable)
    if os.name == "nt" and exe_path.suffix.lower() in {".cmd", ".bat"}:
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", subprocess.list2cmdline([str(exe_path), *args])]
    else:
        cmd = [str(exe_path), *args]

    env = os.environ.copy()
    env["PWD"] = str(root)
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except Exception:
        return []

    if completed.returncode != 0:
        return []
    try:
        payload = json.loads(completed.stdout or "")
    except json.JSONDecodeError:
        return []
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        return []
    return _extract_free_model_ids_from_catalog(data)


def _build_free_cascade_chain(project_root: str | Path, preferred_model: str | None = None) -> list[str]:
    """Build cascade list from dynamically discovered free models without hardcoded defaults."""
    discovered = discover_free_models(project_root)
    if preferred_model and preferred_model.strip():
        pref = preferred_model.strip()
        if pref in discovered:
            return [pref] + [m for m in discovered if m != pref]
        return [pref] + discovered
    return discovered


def run_free_writer_worker(
    project_root: str,
    slot_info: dict,
    output_file: Path,
    preferred_model: str | None = None,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    timeout_seconds: int = 360,
) -> dict:
    """Dispatches Worker A (writer) with automatic 4-stage cascade fallback across all free models."""
    if not HAS_OPENCODE:
        return {"success": False, "error": "opencode-go-bridge not available"}

    slot_num = slot_info.get("slot", 1)
    slot_type = slot_info.get("slot_type", "header")
    topic = slot_info.get("topic_name", "")
    micro_tags = slot_info.get("micro_tags", {})
    min_chars = 1500 if slot_type == "header" else 1000

    stage2_grounding_block = ""
    if slot_num == 1 and paper_bundle_path and paper_bundle_path.exists():
        bundle = json.loads(paper_bundle_path.read_text(encoding="utf-8"))
        meta = bundle.get("meta", {})
        figs = sorted(bundle.get("figures", []), key=lambda x: int(x["fig_id"]))
        fig_lines = []
        for f in figs:
            fid = int(f["fig_id"])
            cdn_u = (figures_cdn_map or {}).get(fid, f"{{{{FIG{fid}_URL}}}}")
            subs = f.get("subpanels_detected", [])
            en_cap = " ".join(f.get("full_caption", "").split())
            fig_lines.append(
                f"  - 图 {fid} (Allowed subpanels ONLY: {subs})\n"
                f"    CDN URL: {cdn_u}\n"
                f"    Original English Caption (MUST translate 1:1 by subpanel letter without omission or invention):\n"
                f"    \"{en_cap}\""
            )
        full_md_file = paper_bundle_path.parent / "full_text_extracted.md"
        full_text_content = ""
        if full_md_file.exists():
            full_text_content = full_md_file.read_text(encoding="utf-8")[:32000]

        stage2_grounding_block = (
            f"\nMANDATORY STAGE 2 & STAGE 3 GROUND-TRUTH LITERATURE REQUIREMENTS (SLOT 1):\n"
            f"- Source Paper Title: {meta.get('title')}\n"
            f"- Journal & Year: {meta.get('journal')} ({meta.get('year')})\n"
            f"- DOI: {meta.get('doi')}\n"
            f"- Authors: {', '.join(meta.get('authors', []))}\n"
            f"- Institutions: {', '.join(meta.get('institutions', []))}\n"
            f"- STRICT NATIVE FIGURE ORDER & 1:1 CAPTION TRANSLATION INVARIANT:\n"
            f"  You MUST embed ALL {len(figs)} figures in strict ascending order (图 1 -> 图 {len(figs)}) using `![图 X ｜ 中文标题。a，...；b，...](CDN_URL)`.\n"
            f"  Every single subpanel letter in Allowed subpanels MUST be fully translated into professional, fluent Chinese without omission or invention. "
            f"Translate English prepositions and phrasing fully into natural Chinese (e.g. 'from ... simulations' -> '基于...模拟计算', '(top)/(middle)/(bottom)' -> '（上）/（中）/（下）'). "
            f"Do NOT stack untranslated English sentences in the caption. NEVER invent subpanel letters beyond the allowed list, NEVER swap chemical elements or characterization techniques between subpanels, and NEVER omit tail subpanels:\n"
            + "\n".join(fig_lines) + "\n\n"
            f"AUTHENTIC EXTRACTED PAPER FULL TEXT (READ DIRECTLY FROM BELOW, DO NOT RUN SHELL COMMANDS):\n"
            f"\"\"\"\n{full_text_content}\n\"\"\"\n"
        )

    avoid_titles = [str(t).strip() for t in (slot_info.get("avoid_titles") or []) if str(t).strip()]
    avoid_titles_block = ""
    if avoid_titles:
        avoid_lines = "\n".join(f"- {t}" for t in avoid_titles[-20:])
        avoid_titles_block = (
            "\nRECENT PUBLISHED/DRAFT TITLES TO AVOID (DO NOT REPEAT OR PARAPHRASE THESE ANGLES/TITLES):\n"
            f"{avoid_lines}\n"
        )

    prompt = f"""[ROLE: WRITER] [FILE-DROP MANDATE]
ZERO-SHELL INVARIANT:
You are strictly PROHIBITED from running any bash, shell, terminal, or system commands (such as cat, ls, python, etc.). All background information is provided above. You only need to author the article and save the deliverable using write_file.

You are an authoritative science & technology editor writing for the WeChat Official Account.
Topic: {topic} ({slot_type.upper()})
Planned collection pillar id: {slot_info.get("collection_pillar_id", "literature_manuscript" if slot_num == 1 else "scientific_agents")}
Use this exact collection pillar id in the generated metadata; do not invent or infer a different id.
Domain: {micro_tags.get('domain', '')}
Angle: {micro_tags.get('angle', '')}
Headline Syntax: {micro_tags.get('headline_syntax', '')}
Sentiment: {micro_tags.get('sentiment_archetype', '')}
{avoid_titles_block}{stage2_grounding_block}
Write a comprehensive, professional Chinese WeChat article in Markdown format.
CRITICAL WORD COUNT INVARIANT:
- This is a {slot_type.upper()} article.
- Absolute minimum boundary: strictly >= {min_chars} Chinese characters.
- Required target length: write at least {2200 if slot_type == 'header' else 1350} Chinese characters (主篇建议 2000-3000 字，次篇建议 1350-1800 字). Elaborate thoroughly on theoretical models, mathematical formulas, engineering implementation, and experimental details to ensure word count safely exceeds {min_chars}.
- Total Chinese character count MUST strictly exceed {min_chars} characters (严格字数红线：主篇 >= 1500字，次篇 >= 1000字，绝不得偷工减料或简写).

Collection routing metadata (mandatory, machine-readable, not reader-visible):
- Add exactly one HTML comment near the top: <!-- COLLECTION_PILLAR_ID: <id> -->
- Valid ids: scientific_agents, computational_chemistry, multiscale_simulation, scientific_ml, research_data, literature_manuscript, industrial_rd.

Formatting Requirements:
1. Top column tag: `🏷️ 专栏：【文献精读】` (for Slot 1) or `🏷️ 专栏：【科技要闻】`/`🏷️ 专栏：【基金指南】`/`🏷️ 专栏：【计算实战】`/`🏷️ 专栏：【前沿视野】` (for secondary slots).
2. Top-level # Title: Strictly use attractive scholar/journal syntax `[知名学者/团队] [最新/发表] [顶刊简称]：[纯中文核心机理与突破]`. Title must be 100% natural, complete, fluent Chinese (keep only standard chemical formulas, elements, or acronyms like DFT, XRD, CCSD(T)), and strictly between 28 and 54 characters in length so it fits WeChat's title limit naturally without any truncation.
3. An engaging blockquote `> ...` introduction / digest summarizing core insights in natural Chinese.
4. Structured sections with natural academic `## ` headers (e.g. `## 1. 科学背景与核心问题`, `## 2. 材料合成与微观形貌表征`, `## 3. 原位表征与反应机理揭示`, `## 4. 总结与展望`). Do NOT leak any internal workflow jargon such as '深度直译' or '原文摘录编译'. Write entirely in natural, authoritative Chinese prose without pasting raw English paragraphs into parentheses.
5. Use standard LaTeX formulas (`$$ ... $$` for centered equations, `$ ... $` for inline math).
6. Authentic Metadata Card (`文献信息：`, `项目信息：`, or `文件信息：`).
7. Clean human by-lines at the bottom: e.g. `撰文：林晨    审核：张斌    编辑：沈青`.

IMPORTANT: Write the entire markdown directly into the target file:
Target file path: {output_file.resolve()}
Do NOT execute bash or shell commands. Simply write the content to the target file.
Do NOT output large blocks of text in your reply message. Simply confirm the file is saved."""

    cascade_chain = _build_free_cascade_chain(project_root, preferred_model)
    if not cascade_chain:
        return {"success": False, "error": "No free models available from OpenCode catalog/CLI."}
    last_error = ""

    with opencode_bridge_lock():
        for attempt_idx, model_id in enumerate(cascade_chain, 1):
            job_id = None
            try:
                print(f"  [Worker Writer Attempt {attempt_idx}/{len(cascade_chain)}] Trying free model '{model_id}' for Slot {slot_num}...")
                start_res = core.CLIENT.start_worker(
                    raw_root=project_root,
                    role="writer",
                    task=prompt,
                    model_id=model_id,
                    worker_slot=f"writer_slot_{slot_num}",
                    session_strategy="new",
                    allow_over_limit=True,
                )
                job_id = start_res.get("job_id")
                if not job_id:
                    last_error = str(start_res)
                    continue

                deadline = time.monotonic() + timeout_seconds
                term_res = {}
                st = None
                while time.monotonic() < deadline:
                    remaining = max(1, int(deadline - time.monotonic()))
                    chunk_wait = min(remaining, 45)
                    wait_info = core.CLIENT.wait_result(job_id=job_id, raw_root=project_root, timeout_seconds=chunk_wait, poll_interval=3.0)
                    st = wait_info.get("state") or wait_info.get("terminal_state")
                    file_text = output_file.read_text(encoding="utf-8", errors="ignore") if output_file.exists() else ""
                    cn_count = count_chinese_chars(file_text)
                    file_ok = output_file.exists() and cn_count >= min_chars and ("# " in file_text)
                    if st in ("completed", "failed", "interrupted") or file_ok:
                        term_res = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                        st = term_res.get("state") or term_res.get("terminal_state") or st
                        break

                file_text = output_file.read_text(encoding="utf-8", errors="ignore") if output_file.exists() else ""
                cn_count = count_chinese_chars(file_text)
                file_ok = output_file.exists() and cn_count >= min_chars and ("# " in file_text)
                if (st == "completed" or file_ok) and file_ok:
                    print(f"  [Worker Writer SUCCESS] Article authored by {model_id} ({output_file.stat().st_size} bytes, {cn_count} Chinese chars)!")
                    return {
                        "success": True,
                        "job_id": job_id,
                        "model": model_id,
                        "terminal_state": "completed",
                        "output_file": str(output_file),
                        "usage": term_res.get("usage_so_far", term_res.get("usage", {}))
                    }
                else:
                    last_error = f"State: {st}, file_exists: {output_file.exists()}, size: {output_file.stat().st_size if output_file.exists() else 0}"
                    print(f"    [Worker Writer Non-Terminal with {model_id}]: {last_error}")
                    if job_id:
                        try:
                            core.CLIENT.cancel_worker(job_id=job_id, raw_root=project_root)
                        except Exception:
                            pass
            except Exception as e:
                last_error = str(e)
                print(f"    [Worker Writer Exception with {model_id}]: {e}")
                if job_id:
                    try:
                        core.CLIENT.cancel_worker(job_id=job_id, raw_root=project_root)
                    except Exception:
                        pass

    return {"success": False, "error": f"All free models exhausted. Last error: {last_error}"}

def run_free_reviewer_worker(project_root: str, run_dir: Path, preferred_model: str | None = None, timeout_seconds: int = 240) -> dict:
    """Dispatches Worker B (reviewer) with automatic cascade fallback across free models."""
    if not HAS_OPENCODE:
        return {"success": False, "error": "opencode-go-bridge not available"}

    report_file = run_dir / "review_report.md"
    prompt = f"""[ROLE: REVIEWER] [THOROUGHNESS: VERY THOROUGH] [FILE-DROP MANDATE]
ZERO-SHELL INVARIANT:
Do NOT execute any bash, shell, terminal, or system commands. Use file tools (read_file / write_file) directly.

Inspect all slot markdown files in {run_dir.resolve()} (slot1.md, slot2.md, slot3.md, slot4.md).
Perform an exhaustive editorial, safety, and compliance audit across 4 mandatory dimensions:

1. 微信内容安全与合规词审查 (CONTENT SAFETY & COMPLIANCE)
2. 事实忠实度与严防虚构编造 (GROUNDING & ZERO-HALLUCINATION):
   - 核验 slot1.md 是否严格按 图 1 .. 图 N 顺序嵌入全部原图，且图注子图编号（a, b, c...）与原图注 100% 吻合，无任何虚构子图或元素错配。
3. 严格字数红线审查 (WORD COUNT COMPLIANCE):
   - slot1.md >= 1500 中文字符；slot2.md, slot3.md, slot4.md >= 1000 中文字符。
4. 微信排版与格式完整性审查 (TYPOGRAPHY & FORMATTING):
   - 图注必须遵循 `图 X ｜ 标题` 规范，严禁未替换占位符。

At the very top of your report, output:
AUDIT_STATUS: PASS
or
AUDIT_STATUS: FAIL

Drop your structured inspection report directly into:
{report_file.resolve()}
Do NOT execute shell commands."""

    cascade_chain = _build_free_cascade_chain(project_root, preferred_model)
    if not cascade_chain:
        return {"success": False, "error": "No free models available from OpenCode catalog/CLI."}
    last_error = ""

    with opencode_bridge_lock():
        for attempt_idx, model_id in enumerate(cascade_chain, 1):
            job_id = None
            try:
                start_res = core.CLIENT.start_worker(
                    raw_root=project_root,
                    role="reviewer",
                    task=prompt,
                    model_id=model_id,
                    worker_slot="lead_reviewer",
                    session_strategy="new",
                    allow_over_limit=True,
                )
                job_id = start_res.get("job_id")
                if not job_id:
                    last_error = str(start_res)
                    continue

                deadline = time.monotonic() + timeout_seconds
                term_res = {}
                st = None
                while time.monotonic() < deadline:
                    remaining = max(1, int(deadline - time.monotonic()))
                    chunk_wait = min(remaining, 45)
                    wait_info = core.CLIENT.wait_result(job_id=job_id, raw_root=project_root, timeout_seconds=chunk_wait, poll_interval=3.0)
                    st = wait_info.get("state") or wait_info.get("terminal_state")
                    rep_ok = report_file.exists() and report_file.stat().st_size > 30
                    if st in ("completed", "failed", "interrupted") or rep_ok:
                        term_res = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                        st = term_res.get("state") or term_res.get("terminal_state") or st
                        break

                rep_ok = report_file.exists() and report_file.stat().st_size > 30
                if (st == "completed" or rep_ok) and report_file.exists():
                    return {
                        "success": True,
                        "job_id": job_id,
                        "model": model_id,
                        "terminal_state": "completed",
                        "report_file": str(report_file),
                        "usage": term_res.get("usage_so_far", term_res.get("usage", {}))
                    }
                else:
                    last_error = f"State: {st}, report_exists: {report_file.exists()}"
                    if job_id:
                        try:
                            core.CLIENT.cancel_worker(job_id=job_id, raw_root=project_root)
                        except Exception:
                            pass
            except Exception as e:
                last_error = str(e)
                if job_id:
                    try:
                        core.CLIENT.cancel_worker(job_id=job_id, raw_root=project_root)
                    except Exception:
                        pass

    return {"success": False, "error": f"All free models exhausted for reviewer. Last error: {last_error}"}

def orchestrate_daily_bundle(
    project_root: str,
    bundle_plan: list[dict],
    target_dir: Path,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    writer_timeout: int = 360,
    reviewer_timeout: int = 240,
) -> dict:
    """Orchestrates dual-worker generation for 1 Header + 3 Sub articles.
    Under Option A, if worker generation fails for any slot, aborts and reports error
    rather than writing a cheap placeholder template.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    results = {"slots": [], "reviewer": None}
    
    print(f"\n[Orchestrator] Starting dual-worker generation in {target_dir}...")
    for idx, item in enumerate(bundle_plan, 1):
        slot_file = target_dir / f"slot{idx}.md"
        req = 1500 if idx == 1 else 1000
        if slot_file.exists():
            content = slot_file.read_text(encoding="utf-8", errors="ignore")
            cn_count = count_chinese_chars(content)
            if cn_count >= req and "# " in content:
                print(f"  [Orchestrator] Slot {idx} already authored ({cn_count} Chinese chars >= {req}). Reusing existing draft.")
                results["slots"].append({
                    "success": True,
                    "job_id": "cached_disk",
                    "model": "cached_disk",
                    "terminal_state": "completed",
                    "output_file": str(slot_file),
                    "usage": {}
                })
                continue

        print(f"\n[Orchestrator] Dispatching Writer for Slot {idx}: {item.get('topic_name')}...")
        writer_res = run_free_writer_worker(
            project_root,
            item,
            slot_file,
            preferred_model=None,
            paper_bundle_path=paper_bundle_path if idx == 1 else None,
            figures_cdn_map=figures_cdn_map if idx == 1 else None,
            timeout_seconds=writer_timeout,
        )
        results["slots"].append(writer_res)
        if not writer_res.get("success"):
            raise RuntimeError(f"[Option A Abort] Free Worker Writer failed for Slot {idx}: {writer_res.get('error')}")
        
    print(f"\n[Orchestrator] Dispatching Reviewer for quality assurance...")
    rev_res = run_free_reviewer_worker(project_root, target_dir, preferred_model=None, timeout_seconds=reviewer_timeout)
    results["reviewer"] = rev_res
    return results

if __name__ == "__main__":
    print(f"OpenCode Go Dual-Worker Orchestrator ready. Bridge loaded: {HAS_OPENCODE}")
