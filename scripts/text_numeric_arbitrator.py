"""Text-model numeric mismatch arbitrator (replaces PDF vision fallback).

When deterministic numeric validation flags a discrepancy between English source
text and Chinese candidate translation, this module invokes an authorized free
text model (no PDF rendering, no image attachment, no vision model) to arbitrate
each mismatched value (choose original source value vs. translated value) and
produce the final Chinese replacement sentence directly for insertion into the
translation.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent

_DECISION_BLOCK_RE = re.compile(
    r"<<<ARBITRATION_DECISION>>>\s*(.*?)\s*<<<END_ARBITRATION_DECISION>>>",
    re.DOTALL | re.IGNORECASE,
)
_SENTENCE_BLOCK_RE = re.compile(
    r"<<<ARBITRATED_SENTENCE_ZH>>>\s*(.*?)\s*<<<END_ARBITRATED_SENTENCE_ZH>>>",
    re.DOTALL | re.IGNORECASE,
)
_MARKER_CLEAN_RE = re.compile(
    r"<<<(?:ARBITRATION_DECISION|END_ARBITRATION_DECISION|ARBITRATED_SENTENCE_ZH|END_ARBITRATED_SENTENCE_ZH)>>>",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def select_text_arbitration_candidates(
    project_root: Path = ROOT,
    *,
    max_candidates: int = 4,
) -> list[dict[str, Any]]:
    """Select authorized free text models from runtime model routes (reviewer -> translator)."""
    from scripts.opencode_model_router import load_runtime_model_routes

    _snapshot, _policy, role_routes = load_runtime_model_routes(project_root)
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for role_key in ("reviewer", "translator"):
        for item in role_routes.get(role_key, []) or []:
            mid = str(item.get("model_id") or "").strip()
            if not mid or "/" not in mid or mid in seen:
                continue
            seen.add(mid)
            ordered.append(dict(item))
            if len(ordered) >= max_candidates:
                return ordered
    return ordered


def build_numeric_arbitration_prompt(
    *,
    source_target_text: str,
    translation_target_text: str,
    validation_failure: dict[str, Any] | None = None,
    source_context_text: str = "",
    context_brief: str = "",
) -> str:
    """Build a concise, deterministic prompt asking a text model to arbitrate numeric mismatches."""
    val_summary = ""
    if isinstance(validation_failure, dict) and validation_failure:
        val_summary = json.dumps(validation_failure, ensure_ascii=False, indent=2)
    else:
        val_summary = "(无结构化校验详情，请对照英文原文与中文译文中的所有数字与单位)"

    parts = [
        "你是严谨的科技文献翻译数字仲裁专家。",
        "程序对英文原文和当前中文译文执行数字校验时发现了不一致项。",
        "请你直接对比【英文原文目标句】、【当前中文译文目标句】和【数字校验结果】，对每一个差异数字做出仲裁：",
        "1. 判断该数字应采用【英文原值（source）】（例如译文漏译、错改、小数点/符号/数量级错误）还是采用【中文翻译值（translation）】（例如合理的等价单位换算、中文语序合并、或英文原文提取噪声）。",
        "2. 基于仲裁结果，直接给出最终修正后的完整中文句子，确保语义忠实、科研表达自然、可直接替换进入译文正文。",
        "3. 严禁省略原句内容，严禁在最终中文句子中夹带注释、解释、括号说明、代码块或省略号。",
        "",
    ]
    if context_brief.strip():
        parts.extend(["【文献背景摘要】", context_brief.strip()[:600], ""])
    if source_context_text.strip() and source_context_text.strip() != source_target_text.strip():
        parts.extend(["【英文原文上下文】", source_context_text.strip(), ""])
    parts.extend([
        "【英文原文目标句】",
        source_target_text.strip(),
        "",
        "【当前中文译文目标句】",
        translation_target_text.strip(),
        "",
        "【数字校验结果】",
        val_summary,
        "",
        "请严格按以下格式输出（不要在定界符之外添加多余说明）：",
        "<<<ARBITRATION_DECISION>>>",
        '{"decisions": [{"item": "差异项描述", "choice": "source 或 translation", "final_value": "最终采用的数值", "reason": "简短理由"}]}',
        "<<<END_ARBITRATION_DECISION>>>",
        "<<<ARBITRATED_SENTENCE_ZH>>>",
        "在此仅输出可直接替换入译文的最终完整中文句子",
        "<<<END_ARBITRATED_SENTENCE_ZH>>>",
    ])
    return "\n".join(parts)


def parse_arbitration_response(assistant_text: str) -> tuple[str, list[dict[str, Any]], str]:
    """Parse text-model arbitration output into (final_sentence_zh, decisions, raw_decision_text)."""
    text = (assistant_text or "").strip()
    if not text:
        return "", [], ""

    decisions: list[dict[str, Any]] = []
    raw_decision = ""
    dec_m = _DECISION_BLOCK_RE.search(text)
    if dec_m:
        raw_decision = dec_m.group(1).strip()
        try:
            parsed = json.loads(raw_decision)
            if isinstance(parsed, dict) and isinstance(parsed.get("decisions"), list):
                decisions = [d for d in parsed["decisions"] if isinstance(d, dict)]
            elif isinstance(parsed, list):
                decisions = [d for d in parsed if isinstance(d, dict)]
        except json.JSONDecodeError:
            pass

    sentence = ""
    sent_m = _SENTENCE_BLOCK_RE.search(text)
    if sent_m:
        sentence = sent_m.group(1).strip()
    else:
        open_idx = text.upper().find("<<<ARBITRATED_SENTENCE_ZH>>>")
        if open_idx >= 0:
            sentence = text[open_idx + len("<<<ARBITRATED_SENTENCE_ZH>>>"):].strip()
        else:
            cleaned = _DECISION_BLOCK_RE.sub("", text).strip()
            sentence = cleaned

    sentence = _MARKER_CLEAN_RE.sub("", sentence).strip()
    if sentence.startswith("```") and sentence.endswith("```"):
        lines = sentence.splitlines()
        if len(lines) >= 3:
            sentence = "\n".join(lines[1:-1]).strip()
    return sentence, decisions, raw_decision


def invoke_text_arbitration_model(
    *,
    model_id: str,
    project_root: Path,
    out_dir: Path,
    sub_id: str,
    prompt: str,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    """Invoke `opencode.exe` in pure text mode (no `--file`, no PDF/image attachment)."""
    from scripts.opencode_cli_runner import (
        TRANSLATOR_AGENT_ID,
        _validate_worker_agent,
        cli_model_id,
    )
    from scripts.opencode_model_router import load_runtime_model_routes
    from scripts.pdf_vision_fallback import resolve_opencode_exe

    exe = resolve_opencode_exe()
    qualified = str(model_id or "").strip()
    if "/" not in qualified:
        raise ValueError(f"Text arbitration model ID must be provider-qualified: {qualified!r}")
    provider_id = qualified.split("/", 1)[0]

    _snapshot, _policy, role_routes = load_runtime_model_routes(project_root)
    authorized_ids = [
        item["model_id"]
        for role_k in ("reviewer", "translator")
        for item in (role_routes.get(role_k) or [])
        if item.get("model_id")
    ]
    qualified = cli_model_id(qualified, authorized_ids)

    agent_path = Path(project_root) / ".opencode" / "agents" / f"{TRANSLATOR_AGENT_ID}.md"
    use_agent = agent_path.is_file()
    if use_agent:
        _validate_worker_agent(agent_path, agent_id=TRANSLATOR_AGENT_ID)

    cmd = [exe, "run", "--standalone", "--format", "json"]
    if use_agent:
        cmd.extend(["--agent", TRANSLATOR_AGENT_ID])
    cmd.extend(["--model", qualified, prompt])

    env = os.environ.copy()
    env["NO_COLOR"] = "1"
    env.pop("OPENCODE_PERMISSION", None)
    env["PWD"] = str(project_root)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
        {
            "$schema": "https://opencode.ai/config.json",
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "external_directory", "resource": "*", "effect": "deny"},
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_model_id = re.sub(r"[^A-Za-z0-9._-]+", "_", qualified)
    stdout_path = out_dir / f"{sub_id}.{safe_model_id}.text_arbitration.events.jsonl"
    stderr_path = out_dir / f"{sub_id}.{safe_model_id}.text_arbitration.stderr.txt"
    t0 = time.monotonic()
    returncode = None
    timeout_hit = False

    with (
        open(stdout_path, "w", encoding="utf-8") as fo,
        open(stderr_path, "w", encoding="utf-8") as fe,
    ):
        proc = subprocess.Popen(
            cmd,
            cwd=str(project_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=fo,
            stderr=fe,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        try:
            returncode = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timeout_hit = True
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.kill()
            proc.wait(timeout=5)

    elapsed = round(time.monotonic() - t0, 2)
    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""

    texts: list[str] = []
    errors: list[Any] = []
    usage: dict[str, Any] = {}
    session_id = None
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not session_id and ev.get("sessionID"):
            session_id = ev.get("sessionID")
        etype = ev.get("type")
        part = ev.get("part") or {}
        if etype == "text" and isinstance(part, dict) and part.get("text"):
            texts.append(part["text"])
        elif etype == "step_finish" and isinstance(part, dict) and part.get("tokens"):
            usage = part["tokens"]
        elif etype == "error":
            errors.append(ev.get("error") or ev)

    return {
        "model_id": model_id,
        "qualified_model": qualified,
        "provider": provider_id,
        "elapsed_s": elapsed,
        "returncode": returncode,
        "timeout_hit": timeout_hit,
        "session_id": session_id,
        "usage": usage,
        "errors": errors,
        "assistant_text": "\n".join(texts).strip(),
        "stderr_tail": stderr_text[-1200:],
        "called_at": _now_iso(),
    }


def arbitrate_numeric_mismatch_via_text_model(
    *,
    target_id: str,
    source_text: str,
    candidate_translation: str,
    out_dir: Path,
    project_root: Path = ROOT,
    validation_failure: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
    context_brief: str = "",
    max_candidates: int = 4,
    timeout_seconds: int = 90,
    failure_out: dict[str, Any] | None = None,
    model_invoker: Callable[..., dict[str, Any]] | None = None,
    candidate_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Arbitrate numeric validation mismatches using a free text model (no vision model)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    candidates = (
        list(candidate_models)
        if candidate_models is not None
        else select_text_arbitration_candidates(project_root, max_candidates=max_candidates)
    )
    if not candidates:
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "NO_TEXT_ARBITRATION_MODELS",
                "attempts": [],
            })
        return None

    source_target = str((scope or {}).get("source_target_text") or source_text or "").strip()
    source_context = str((scope or {}).get("source_context_text") or "").strip()
    translation_target = str((scope or {}).get("translation_target_text") or candidate_translation or "").strip()

    prompt = build_numeric_arbitration_prompt(
        source_target_text=source_target,
        translation_target_text=translation_target,
        validation_failure=validation_failure,
        source_context_text=source_context,
        context_brief=context_brief,
    )
    invoker = model_invoker or invoke_text_arbitration_model
    attempts: list[dict[str, Any]] = []

    for cand in candidates[:max_candidates]:
        mid = str(cand.get("model_id") or "").strip()
        if not mid:
            continue
        try:
            res = invoker(
                model_id=mid,
                project_root=project_root,
                out_dir=out_dir,
                sub_id=target_id,
                prompt=prompt,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            attempts.append({
                "model_id": mid,
                "status": f"EXCEPTION:{type(exc).__name__}",
                "error": str(exc),
            })
            continue

        if res.get("timeout_hit"):
            attempts.append({
                "model_id": mid,
                "status": "TIMEOUT",
                "elapsed_s": res.get("elapsed_s"),
            })
            continue

        assistant_text = str(res.get("assistant_text") or "").strip()
        if not assistant_text:
            attempts.append({
                "model_id": mid,
                "status": "EMPTY_OUTPUT",
                "returncode": res.get("returncode"),
                "errors": res.get("errors"),
                "elapsed_s": res.get("elapsed_s"),
            })
            continue

        arbitrated_zh, decisions, raw_decision = parse_arbitration_response(assistant_text)
        if not arbitrated_zh:
            attempts.append({
                "model_id": mid,
                "status": "UNPARSEABLE_OUTPUT",
                "elapsed_s": res.get("elapsed_s"),
            })
            continue

        evidence = {
            "schema_version": 3,
            "sub_id": target_id,
            "recovery_mode": "TEXT_NUMERIC_ARBITRATION",
            "vision_disabled": True,
            "source_target_text": source_target,
            "source_target_sha256": _sha256_text(source_target),
            "translation_target_text": translation_target,
            "arbitrated_sentence_zh": arbitrated_zh,
            "arbitrated_sentence_sha256": _sha256_text(arbitrated_zh),
            "arbitration_decisions": decisions,
            "arbitration_decision_raw": raw_decision,
            "provider": res.get("provider"),
            "model_id": mid,
            "session_id": res.get("session_id"),
            "called_at": res.get("called_at") or _now_iso(),
            "elapsed_s": res.get("elapsed_s"),
            "usage": res.get("usage"),
            "validator_reason": "SKIPPED_BY_USER_REQUEST",
            "attempts": attempts + [{
                "model_id": mid,
                "status": "ARBITRATED_ACCEPTED",
                "elapsed_s": res.get("elapsed_s"),
            }],
        }
        ev_path = out_dir / f"{target_id}.text_arbitration.json"
        ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        return evidence

    if isinstance(failure_out, dict):
        failure_out.update({
            "reason": "TEXT_ARBITRATION_EXHAUSTED",
            "attempts": attempts,
        })
    return None
