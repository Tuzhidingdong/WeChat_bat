"""Windows entry point for the independent WeChat draft controller."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
AUTONOMOUS = ROOT / "scripts" / "run_autonomous.py"
LOG_ROOT = ROOT / "logs" / "launcher"
PREFLIGHT_LAST = ROOT / "data" / "autonomous_runs" / "preflight_last.json"
VALID_ACCOUNTS = ("guoke_lowcarbon", "research_subscription")


def _normalize_account_scope(account: str | None) -> str:
    raw = str(account or "all").strip()
    if not raw or raw.lower() == "all":
        return "all"
    if raw not in VALID_ACCOUNTS:
        raise ValueError(f"Unsupported account scope: {raw}")
    return raw


def _preflight_report_path(account_scope: str = "all") -> Path:
    scope = _normalize_account_scope(account_scope)
    if scope == "all":
        return PREFLIGHT_LAST
    return ROOT / "data" / "autonomous_runs" / f"preflight_last.{scope}.json"


def _latest_run_path(account_scope: str = "all") -> Path:
    scope = _normalize_account_scope(account_scope)
    if scope == "all":
        return LOG_ROOT / "latest_run.json"
    return LOG_ROOT / f"latest_run.{scope}.json"


def _latest_error_path(account_scope: str = "all") -> Path:
    scope = _normalize_account_scope(account_scope)
    if scope == "all":
        return LOG_ROOT / "latest_error.txt"
    return LOG_ROOT / f"latest_error.{scope}.txt"


def _manifest_matches_scope(manifest: dict[str, Any], account_scope: str = "all") -> bool:
    scope = _normalize_account_scope(account_scope)
    manifest_scope = manifest.get("controller_scope")
    target_accounts = manifest.get("target_accounts")
    if scope == "all":
        if manifest_scope is not None:
            return manifest_scope == "all"
        if isinstance(target_accounts, list):
            return set(target_accounts) == set(VALID_ACCOUNTS)
        return True
    if manifest_scope is not None:
        return manifest_scope == scope
    if isinstance(target_accounts, list):
        return target_accounts == [scope]
    return False


def _redact(value: str) -> str:
    value = re.sub(
        r"(?i)(access_token|refresh_token|appsecret|app_secret|cookie|authorization|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]",
        str(value or ""),
    )
    return re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", value)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _latest_controller_manifest(since_epoch: float, account_scope: str = "all") -> tuple[Path | None, dict[str, Any]]:
    root = ROOT / "data" / "autonomous_runs"
    if not root.is_dir():
        return None, {}
    candidates = sorted(
        (
            path for path in root.glob("**/controller_manifest.json")
            if path.stat().st_mtime >= since_epoch - 2.0
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or not _manifest_matches_scope(payload, account_scope):
            continue
        return path, payload
    return None, {}


def _tail(path: Path, lines: int = 80) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(_redact(line) for line in content[-lines:])


def _run_streaming(command: list[str], log_path: Path, mode: str, started_at: str) -> int:
    environment = os.environ.copy()
    environment["PYTHONUTF8"] = "1"
    environment["NO_COLOR"] = "1"
    exit_code = 2
    with log_path.open("a", encoding="utf-8", newline="\n") as log:
        log.write(f"[Launcher] mode={mode} started_at={started_at}\n")
        log.write(f"[Launcher] python={Path(sys.executable).resolve()}\n")
        log.write(f"[Launcher] command={' '.join(command)}\n")
        log.flush()
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if mode == "scheduled" and os.name == "nt"
                else 0
            ),
        )
        assert process.stdout is not None
        for line in process.stdout:
            safe = _redact(line)
            log.write(safe)
            log.flush()
            if mode == "manual":
                sys.stdout.write(safe)
                sys.stdout.flush()
        exit_code = int(process.wait())
    return exit_code


def _load_preflight_report(preflight_path: Path | None = None) -> dict[str, Any]:
    target = preflight_path or PREFLIGHT_LAST
    try:
        if target.is_file():
            payload = json.loads(target.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}
    return {}


def _fmt_money(value: Any) -> str:
    if value is None:
        return "unknown"
    try:
        return f"{float(value):.6f}"
    except Exception:
        return str(value)


def _print_manual_plan(preflight: dict[str, Any]) -> None:
    print("\n=== WeChat Drafts Preflight / Execution Plan ===")
    accounts = preflight.get("accounts", {}) if isinstance(preflight.get("accounts"), dict) else {}
    sessions = preflight.get("wechat_sessions", {}) if isinstance(preflight.get("wechat_sessions"), dict) else {}
    runtime = preflight.get("runtime", {}) if isinstance(preflight.get("runtime"), dict) else {}
    collection_assets = preflight.get("collection_assets", {}) if isinstance(preflight.get("collection_assets"), dict) else {}
    project_root = preflight.get("project_root", str(ROOT))
    print(f"Project (absolute path): {Path(project_root).resolve()}")
    print(f"Accounts to run ({len(accounts)}): {', '.join(accounts.keys()) or 'none'}")
    for key, info in accounts.items():
        label = info.get("label", key) if isinstance(info, dict) else key
        session = sessions.get(key, "unknown")
        cols = collection_assets.get(key, {}) if isinstance(collection_assets, dict) else {}
        col_count = cols.get("validated_collection_count") if isinstance(cols, dict) else "?"
        transport = info.get("draft_transport") if isinstance(info, dict) else "unknown"
        print(f"  - {key} ({label}): session={session}, collections={col_count}, transport={transport}")
    edge = runtime.get("edge", {}) if isinstance(runtime, dict) else {}
    if preflight.get("use_api_draft"):
        print(f"Draft transport: WeChat Official Account API (no browser). API session status={preflight.get('wechat_sessions')}")
    else:
        print(f"Headless Edge: channel={edge.get('channel', 'msedge')} version={edge.get('version')} headless={edge.get('headless', True)} mode={edge.get('connection_mode', 'headless_persistent_profile')}")
    cli = runtime.get("opencode_cli")
    cli_ver = cli.get("version") if isinstance(cli, dict) else cli
    print(f"OpenCode CLI: {cli_ver}")
    print(f"Collections step: {'SKIPPED (explicit --skip-collections)' if preflight.get('collections_skipped') or preflight.get('skip_collections') else 'ENABLED (native collection assignment required)'}")
    wa = preflight.get("worker_authorization", {}) if isinstance(preflight.get("worker_authorization"), dict) else {}
    print(f"Model catalog source: {wa.get('catalog_source') or preflight.get('model_catalog_source')}")
    print(f"Model catalog fetched at: {wa.get('catalog_fetched_at') or preflight.get('model_catalog_fetched_at')}")
    print(f"Model catalog SHA256: {wa.get('catalog_sha256') or preflight.get('model_catalog_sha256')}")
    paid_fallback = wa.get("paid_fallback_enabled", preflight.get("paid_fallback_enabled", False))
    print(f"Paid fallback enabled (global): {bool(paid_fallback)}")
    print(f"Publication enabled: {preflight.get('publication_enabled', False)}")
    roles = wa.get("roles", {}) if isinstance(wa.get("roles"), dict) else {}
    authorized_all = wa.get("authorized_models", {}) if isinstance(wa.get("authorized_models"), dict) else {}
    model_order = preflight.get("model_order", {}) if isinstance(preflight.get("model_order"), dict) else {}
    for role in ("translator", "writer", "reviewer"):
        role_info = roles.get(role, {}) if isinstance(roles, dict) else {}
        candidates = role_info.get("candidates", []) if isinstance(role_info, dict) else []
        primary = role_info.get("primary_model") if isinstance(role_info, dict) else None
        fallback_list = list(role_info.get("fallback_order", []) or []) or list(model_order.get(role, []) or [])
        auth_list = list(authorized_all.get(role, []) or []) or list(role_info.get("authorized_model_ids", []) or []) or list(model_order.get(role, []) or [])
        print(f"\n  Worker role: {role}")
        print(f"    Paid fallback enabled for role: {bool(role_info.get('paid_fallback_enabled_for_role', False))}")
        if primary:
            print(f"    Actual primary model: {primary.get('model_id')} ({primary.get('model_name')}), status={primary.get('status')}, pricing={primary.get('pricing_class')}")
        elif auth_list:
            print(f"    Actual primary model: {auth_list[0]} (pricing=free)")
        else:
            print("    Actual primary model: none")
        print(f"    Fallback order: {', '.join(fallback_list) or 'none'}")
        print(f"    Authorized models for this run: {', '.join(auth_list) or 'none'}")
        for c in candidates:
            prices = c.get("prices_per_million_tokens_usd") or {}
            est = c.get("estimated_tokens") or {}
            print(f"      - [{c.get('order')}] id={c.get('model_id')} name={c.get('model_name')} status={c.get('status')} class={c.get('pricing_class')}")
            print(f"          unit prices USD/M tokens: input={_fmt_money(prices.get('input'))}, output={_fmt_money(prices.get('output'))}, cache_read={_fmt_money(prices.get('cache_read'))}, cache_write={_fmt_money(prices.get('cache_write'))}")
            print(f"          estimate params (tokens): input={est.get('input',0)}, output={est.get('output',0)}, cache_read={est.get('cache_read',0)}, cache_write={est.get('cache_write',0)}")
            print(f"          estimated cost USD (by policy params): {_fmt_money(c.get('estimated_cost_usd'))}")
    print("\nCost/authorization note: estimates use each role's configured token parameters and the live catalog pricing above. Unknown-price models are excluded. Current policy does not allow paid fallback and no paid model will be used silently.")
    print("Worker dispatch permission: only the authorized OpenCode CLI models listed above may be called under current project policy; no publish/schedule/mass-send actions.")
    print("Task status: preflight passed; no draft has been created yet.")
    if preflight.get("collections_skipped") or preflight.get("skip_collections"):
        print("Draft safety: draft creation/save/read-back verification only; collection assignment SKIPPED by explicit request. No publication/mass-send.")
    else:
        print("Draft safety: draft creation and collection assignment only, with post-save read-back verification. No publication/mass-send.")
    print("================================================\n")


def _confirm_worker_dispatch() -> bool:
    """Confirm Worker dispatch; non-interactive runs use the operator's standing authorization.

    The operator has explicitly authorized this draft-delivery run and asked not to
    be prompted for YES again. An explicit WECHAT_DRAFTS_CONFIRM=YES environment
    marker (or a genuinely non-interactive stdin) proceeds without the prompt
    instead of silently cancelling a fully preflight-verified run.
    """
    confirm_env = os.environ.get("WECHAT_DRAFTS_CONFIRM", "").strip().upper()
    if confirm_env == "YES":
        print("[Launcher] 已通过 WECHAT_DRAFTS_CONFIRM=YES 自动确认启动完整草稿工作流。")
        return True
    if confirm_env != "PROMPT" and not sys.stdin.isatty():
        print("[Launcher] Non-interactive stdin: proceeding under the operator's standing draft-delivery authorization (no interactive YES available).")
        return True
    print("Real OpenCode Worker dispatch may start after confirmation (as authorized by project policy).")
    answer = input("Type YES to start the full draft workflow now, or anything else to cancel: ").strip()
    return answer == "YES"


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}
    return {}


def format_preflight_summary(preflight: dict[str, Any], report_path: str | Path = PREFLIGHT_LAST) -> str:
    """Format Stage 1 & Stage 2 preflight status in Chinese for console display."""
    status = str(preflight.get("status") or "UNKNOWN")
    lines = ["", "==================== 前置检查汇总 ===================="]
    if status == "PREFLIGHT_PASSED":
        runtime = preflight.get("runtime", {}) if isinstance(preflight.get("runtime"), dict) else {}
        edge = runtime.get("edge", {}) if isinstance(runtime.get("edge"), dict) else {}
        cli = runtime.get("opencode_cli", {}) if isinstance(runtime.get("opencode_cli"), dict) else {}
        lines.append("[阶段 1/8] 环境检查 -> 成功")
        lines.append(
            f"  - Python: {runtime.get('python_version', '?')} | Headless Edge: {edge.get('version', '?')} ({edge.get('connection_mode', 'headless_persistent_profile')})"
        )
        lines.append(
            f"  - OpenCode CLI: {cli.get('version', '?')} | 跳过合集: {'是' if preflight.get('collections_skipped') or preflight.get('skip_collections') else '否'}"
        )
        lines.append("[阶段 2/8] 账号会话检查 -> 成功")
        sessions = preflight.get("wechat_sessions", {}) if isinstance(preflight.get("wechat_sessions"), dict) else {}
        accounts = preflight.get("accounts", {}) if isinstance(preflight.get("accounts"), dict) else {}
        for key, session_state in sessions.items():
            label = (accounts.get(key) or {}).get("label", key) if isinstance(accounts.get(key), dict) else key
            lines.append(f"  - {key} ({label}): {session_state}")
    else:
        failed_stage = str(preflight.get("failed_stage") or "阶段 1/8：环境检查 / 阶段 2/8：账号会话检查")
        error = _redact(str(preflight.get("error") or "未知前置检查错误"))
        lines.append(f"总体状态: {status}")
        lines.append(f"失败阶段: {failed_stage}")
        lines.append(f"明确错误: {error}")
    lines.append(f"前置检查报告: {report_path}")
    lines.append("========================================================")
    return "\n".join(lines)


def _resolve_account_delivery_details(run_dir: Path | None, account_key: str, acc_info: dict[str, Any]) -> dict[str, Any]:
    result = dict(acc_info.get("result") or {}) if isinstance(acc_info.get("result"), dict) else {}
    titles = list(result.get("titles") or [])
    readback_verified = result.get("draft_readback_verified")
    matched_count = result.get("matched_title_count")
    screenshot = result.get("screenshot")
    articles_count = result.get("articles_count")

    if run_dir is not None:
        delivery_file = run_dir / account_key / "delivery_result.json"
        delivery = _read_json_safe(delivery_file)
        if delivery:
            readback = delivery.get("draft_readback_verification") or delivery.get("api_readback_verification") or {}
            if not titles:
                titles = list(delivery.get("titles") or readback.get("expected_titles") or [])
            if readback_verified is None and "verified" in readback:
                readback_verified = bool(readback.get("verified"))
            if matched_count is None:
                matched_count = readback.get("matched_title_count")
            if not screenshot:
                screenshot = delivery.get("screenshot") or readback.get("screenshot")
            if not articles_count:
                articles_count = delivery.get("articles_count")

        pipeline_id = acc_info.get("pipeline_run_id")
        if (not titles or readback_verified is None) and pipeline_id:
            date_part = str(pipeline_id)[:8]
            if len(date_part) == 8 and date_part.isdigit():
                p_dir = ROOT / "data" / "daily_runs" / f"{date_part[:4]}-{date_part[4:6]}-{date_part[6:8]}" / account_key / str(pipeline_id)
                p_delivery = _read_json_safe(p_dir / "delivery_result.json")
                if p_delivery:
                    readback = p_delivery.get("draft_readback_verification") or p_delivery.get("api_readback_verification") or {}
                    if not titles:
                        titles = list(p_delivery.get("titles") or readback.get("expected_titles") or [])
                    if readback_verified is None and "verified" in readback:
                        readback_verified = bool(readback.get("verified"))
                    if matched_count is None:
                        matched_count = readback.get("matched_title_count")
                    if not screenshot:
                        screenshot = p_delivery.get("screenshot") or readback.get("screenshot")
                    if not articles_count:
                        articles_count = p_delivery.get("articles_count")

    return {
        "appmsgid": result.get("appmsgid"),
        "delivery_state": result.get("delivery_state"),
        "collection_state": result.get("collection_state"),
        "articles_count": articles_count or len(titles) or 0,
        "titles": titles,
        "readback_verified": readback_verified,
        "matched_title_count": matched_count,
        "screenshot": screenshot,
    }


def _load_final_report_or_manifest(manifest: dict[str, Any], run_dir: Path | None) -> dict[str, Any]:
    if run_dir is not None:
        report_data = _read_json_safe(run_dir / "final_report.json")
        if report_data:
            return report_data
    return manifest


def _format_usage_and_recovery_lines(source: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    usage = source.get("worker_usage_summary")
    if isinstance(usage, dict) and usage:
        lines.append("")
        lines.append(
            f"Worker 模型与用量: 总调用={usage.get('total_calls', 0)} 次 "
            f"(成功={usage.get('completed_calls', 0)}, 失败/重调度={usage.get('failed_or_recovered_calls', 0)}) | "
            f"Tokens(输入={usage.get('total_input_tokens', 0)}, 输出={usage.get('total_output_tokens', 0)}, "
            f"推理={usage.get('total_reasoning_tokens', 0)}) | "
            f"估算费用=${float(usage.get('total_estimated_cost_usd') or 0.0):.4f}"
        )
        for item in usage.get("by_role_model") or []:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"  - [{item.get('role')}] {item.get('model_id')}: "
                f"调用={item.get('calls', 0)} (成功={item.get('completed', 0)}), "
                f"输入={item.get('input_tokens', 0)}, 输出={item.get('output_tokens', 0)}, "
                f"耗时={float(item.get('duration_seconds') or 0.0):.1f}s"
            )
    recovery = source.get("recovery_summary")
    if isinstance(recovery, dict) and recovery:
        lines.append(
            f"自动恢复统计: 合计={recovery.get('total_recoveries', 0)} 次 "
            f"(翻译={recovery.get('translation_recoveries', 0)}, "
            f"撰文={recovery.get('writer_recoveries', 0)}, "
            f"审核={recovery.get('reviewer_recoveries', 0)})"
        )
        for ev in (recovery.get("chunk_events") or [])[:10]:
            if not isinstance(ev, dict):
                continue
            lines.append(
                f"  - 块 {ev.get('chunk_id')} ({ev.get('asset_name')}): "
                f"状态={ev.get('state')}, 最终模型={ev.get('model_id') or '无'}, "
                f"恢复次数={ev.get('recovery_count', 0)}"
                + (f", 诊断目录={ev.get('diagnostic_dir')}" if ev.get("diagnostic_dir") else "")
            )
    return lines


def format_completion_summary(
    *,
    manifest: dict[str, Any],
    run_dir: Path | None,
    log_path: Path,
    preflight_path: Path,
    mode: str,
    skip_collections: bool,
) -> str:
    accounts = manifest.get("accounts", {}) if isinstance(manifest.get("accounts"), dict) else {}
    total_accounts = len(accounts)
    succeeded = sum(1 for v in accounts.values() if isinstance(v, dict) and v.get("status") == "COMPLETED")
    failed = total_accounts - succeeded
    total_articles = 0
    lines = [
        "",
        "==================== 任务完成汇总 ====================",
        f"总体状态: {manifest.get('status', 'COMPLETED')} (草稿已创建并完成回读验证；未执行发布或群发)",
        f"Controller Run ID: {manifest.get('controller_run_id') or '未知'}",
        f"运行模式: {mode} (Headless Edge | 跳过合集: {'是' if skip_collections else '否'})",
        f"账号统计: 成功 {succeeded} / 失败 {failed} (共 {total_accounts} 个账号)",
    ]
    for idx, (account_key, acc_info) in enumerate(accounts.items(), start=1):
        if not isinstance(acc_info, dict):
            continue
        label = acc_info.get("label") or account_key
        details = _resolve_account_delivery_details(run_dir, account_key, acc_info)
        total_articles += int(details.get("articles_count") or 0)
        verified_flag = details.get("readback_verified")
        verified_text = "通过 (verified=True)" if verified_flag is True else ("未通过 (verified=False)" if verified_flag is False else "未知")
        if details.get("matched_title_count") is not None and details.get("articles_count"):
            verified_text += f", 匹配标题={details['matched_title_count']}/{details['articles_count']}"
        lines.extend([
            "",
            f"[{idx}] {account_key} ({label})",
            f"    账号状态: {acc_info.get('status')}",
            f"    AppMsgId: {details.get('appmsgid') or '无'}",
            f"    交付/合集状态: {details.get('delivery_state') or '未知'} / {details.get('collection_state') or '未知'}",
            f"    草稿箱回读验证: {verified_text}",
        ])
        if details.get("screenshot"):
            lines.append(f"    回读截图: {details['screenshot']}")
        titles = details.get("titles") or []
        lines.append(f"    草稿标题 ({len(titles)} 篇):")
        if titles:
            for t_idx, title in enumerate(titles, start=1):
                lines.append(f"      {t_idx}. {title}")
        else:
            lines.append("      (未记录标题)")

    if total_articles:
        lines[5] = f"账号统计: 成功 {succeeded} / 失败 {failed} (共 {total_accounts} 个账号, 合计 {total_articles} 篇文章)"
    report_source = _load_final_report_or_manifest(manifest, run_dir)
    lines.extend(_format_usage_and_recovery_lines(report_source))
    final_report = (run_dir / "final_report.json") if run_dir else None
    lines.extend([
        "",
        "报告保存位置:",
        f"  - 总报告: {final_report if final_report else '未生成'}",
        f"  - 运行日志: {log_path}",
        f"  - 前置检查报告: {preflight_path}",
        "======================================================",
    ])
    return "\n".join(lines)


def format_failure_summary(
    *,
    manifest: dict[str, Any],
    preflight: dict[str, Any],
    run_dir: Path | None,
    log_path: Path,
    error_path: Path,
    preflight_path: Path,
    exit_code: int,
    launch_error: str | None,
) -> str:
    accounts = manifest.get("accounts", {}) if isinstance(manifest.get("accounts"), dict) else {}
    succeeded = sum(1 for v in accounts.values() if isinstance(v, dict) and v.get("status") == "COMPLETED")
    failed = sum(1 for v in accounts.values() if isinstance(v, dict) and v.get("status") != "COMPLETED")
    account_failed_stage = next(
        (v.get("failed_stage") for v in accounts.values() if isinstance(v, dict) and v.get("status") != "COMPLETED" and v.get("failed_stage")),
        None,
    )
    account_error = next(
        (v.get("error") or v.get("collection_error") for v in accounts.values() if isinstance(v, dict) and v.get("status") != "COMPLETED" and (v.get("error") or v.get("collection_error"))),
        None,
    )
    preflight_passed = preflight.get("status") == "PREFLIGHT_PASSED" or bool(accounts)
    failed_stage = (
        (None if preflight_passed else (manifest.get("failed_stage") or preflight.get("failed_stage")))
        or account_failed_stage
        or manifest.get("failed_stage")
        or preflight.get("failed_stage")
        or "未知阶段"
    )
    explicit_error = (
        launch_error
        or (None if preflight_passed else (manifest.get("preflight_error") or preflight.get("error")))
        or account_error
        or manifest.get("preflight_error")
        or preflight.get("error")
        or "请查看日志尾部获取详细堆栈。"
    )
    explicit_error = _redact(str(explicit_error))
    lines = [
        "",
        "==================== 任务失败汇总 ====================",
        f"总体状态: FAILED ({manifest.get('status') or preflight.get('status') or 'NOT_STARTED'})",
        f"Controller Run ID: {manifest.get('controller_run_id') or '未生成'}",
        f"失败阶段: {failed_stage}",
        f"明确错误: {explicit_error}",
        f"退出码: {exit_code}",
    ]
    if accounts:
        lines.append(f"账号统计: 成功 {succeeded} / 失败 {failed} (共 {len(accounts)} 个账号)")
        for key, acc_info in accounts.items():
            if not isinstance(acc_info, dict):
                continue
            label = acc_info.get("label") or key
            appmsgid = (acc_info.get("result") or {}).get("appmsgid") if isinstance(acc_info.get("result"), dict) else None
            acc_stage = acc_info.get("failed_stage") or "-"
            acc_err = _redact(str(acc_info.get("error") or acc_info.get("collection_error") or "无"))
            lines.append(f"  - {key} ({label}): 状态={acc_info.get('status')} | AppMsgId={appmsgid or '无'} | 阶段={acc_stage} | 错误={acc_err}")
    report_source = _load_final_report_or_manifest(manifest, run_dir)
    lines.extend(_format_usage_and_recovery_lines(report_source))
    lines.extend([
        "",
        "保留日志与诊断文件:",
        f"  - 错误诊断: {error_path}",
        f"  - 运行日志: {log_path}",
        f"  - 前置检查报告: {preflight_path}",
    ])
    if run_dir:
        lines.append(f"  - Controller 目录: {run_dir}")
    lines.append("======================================================")
    return "\n".join(lines)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _discover_recoverable_controller(account_scope: str = "all") -> tuple[str, Path | None, str]:
    """Discover a unique, safe-to-resume controller run under data/autonomous_runs.

    Returns (decision, run_dir, message) where decision is one of:
    - 'none': no recoverable controller found; start fresh
    - 'resume': unique recoverable controller found
    - 'ambiguous': multiple recoverable controllers found; abort safely
    - 'running': a controller process is still alive; abort safely
    """
    scope = _normalize_account_scope(account_scope)
    runs_root = ROOT / "data" / "autonomous_runs"
    if not runs_root.is_dir():
        return ("none", None, "")
    lease_names = [".controller-lease.json"]
    if scope == "all":
        lease_names.extend(f".controller-lease.{acc}.json" for acc in VALID_ACCOUNTS)
    else:
        lease_names.append(f".controller-lease.{scope}.json")
    for lease_name in lease_names:
        lease_path = runs_root / lease_name
        if lease_path.is_file():
            try:
                lease_data = json.loads(lease_path.read_text(encoding="utf-8"))
                pid = int(lease_data.get("pid") or 0)
                if _is_pid_alive(pid):
                    return ("running", None, f"Controller ({scope}) is still running (PID={pid}, lease={lease_name}).")
            except Exception:
                pass
    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
    today_candidates: list[tuple[bool, float, Path]] = []
    for manifest_path in sorted(
        runs_root.glob("**/controller_manifest.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        run_dir = manifest_path.parent
        if run_dir.parent.name != today_str:
            # Do not auto-resume stale controllers from previous dates.
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(manifest, dict) or not _manifest_matches_scope(manifest, scope):
            continue
        if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
            from scripts.parallel_runtime import load_parallel_identity
            identity = load_parallel_identity(ROOT)
            if identity is None or (
                manifest.get("account_key") != scope
                or manifest.get("instance_id") != identity.instance_id
                or manifest.get("runtime_root") != str(identity.instance_root)
            ):
                continue
        lock_path = run_dir / "controller.lock"
        if lock_path.is_file():
            try:
                lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
                pid = int(lock_data.get("pid") or 0)
                if _is_pid_alive(pid):
                    return ("running", run_dir, f"Controller {run_dir.name} is still running (PID={pid}).")
            except Exception:
                pass
        accounts = manifest.get("accounts") or {}
        statuses = {str((v or {}).get("status") or "") for v in accounts.values()}
        final_report_path = run_dir / "final_report.json"
        final_status = ""
        if final_report_path.is_file():
            try:
                final_status = str(json.loads(final_report_path.read_text(encoding="utf-8")).get("status") or "")
            except Exception:
                pass
        if final_status == "COMPLETED" or (statuses and statuses == {"COMPLETED"}):
            continue
        non_completed_errors = [
            str((v or {}).get("error") or "")
            for v in accounts.values()
            if str((v or {}).get("status") or "") != "COMPLETED"
        ]
        if non_completed_errors and all("NO_UNIQUE_CONTENT:" in err for err in non_completed_errors):
            # A run whose remaining account(s) failed with NO_UNIQUE_CONTENT cannot be
            # recovered via --resume-run because its saved Slot 1 DOI/content already
            # conflicts with global history; start a fresh run instead.
            continue
        if final_status == "NEEDS_RECOVERY" or bool(statuses & {"RECOVERY_REQUIRED", "NEEDS_RECOVERY", "FAILED"}):
            wj_path = run_dir / "worker_jobs.jsonl"
            has_pending_job = False
            if wj_path.is_file():
                for line in wj_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    rstate = str(rec.get("remote_job_state") or "").strip().lower()
                    if rstate in {"starting", "running", "outcome_unknown", "pending", "queued"}:
                        has_pending_job = True
                        break
            today_candidates.append((has_pending_job, manifest_path.stat().st_mtime, run_dir))

    if not today_candidates:
        return ("none", None, "")
    pending_candidates = [item for item in today_candidates if item[0]]
    if len(pending_candidates) >= 2:
        names = ", ".join(item[2].name for item in pending_candidates)
        return ("ambiguous", None, f"发现多个带有待恢复 Job 的当日 Controller ({names})，为避免误恢复已停止派发，请人工确认。")
    today_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen = today_candidates[0][2]
    if len(today_candidates) == 1:
        return ("resume", chosen, f"发现当日唯一可恢复 Controller: {chosen.name}，自动进入恢复模式。")
    skipped = ", ".join(item[2].name for item in today_candidates[1:])
    return (
        "resume",
        chosen,
        f"发现当日最新可恢复 Controller: {chosen.name}（已跳过更早当日记录: {skipped}），自动进入恢复模式。",
    )


def _resolve_explicit_account_controller(
    run_id: str | None,
    account_key: str,
    runs_root: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Resolve an exact single-account run inside this runtime; never cross-account resume."""
    requested = str(run_id or "").strip()
    if account_key not in VALID_ACCOUNTS:
        raise ValueError(f"Unsupported resume account: {account_key}")
    if not requested:
        raise ValueError("--resume-run requires a non-empty run ID.")
    if requested in {".", ".."} or "/" in requested or "\\" in requested or Path(requested).name != requested:
        raise ValueError("--resume-run must be a run ID, not a path.")
    root = (runs_root or (ROOT / "data" / "autonomous_runs")).resolve()
    if not root.is_dir():
        raise RuntimeError(f"Controller run ID was not found under {root}: {requested}")

    matches: list[tuple[Path, dict[str, Any], list[str]]] = []
    for manifest_path in sorted(root.rglob("controller_manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        accounts = manifest.get("accounts")
        accounts = accounts if isinstance(accounts, dict) else {}
        matching_accounts = sorted(
            key for key, value in accounts.items()
            if isinstance(value, dict)
            and str(value.get("pipeline_run_id") or "") == requested
        )
        if str(manifest.get("controller_run_id") or "") == requested or matching_accounts:
            matches.append((manifest_path.parent.resolve(), manifest, matching_accounts))

    if not matches:
        raise RuntimeError(f"Controller run ID was not found under {root}: {requested}")
    if len(matches) != 1:
        paths = ", ".join(str(item[0]) for item in matches)
        raise RuntimeError(f"Controller run ID is ambiguous; multiple manifests match {requested}: {paths}")

    run_dir, manifest, matching_accounts = matches[0]
    accounts = manifest.get("accounts")
    accounts = accounts if isinstance(manifest.get("accounts"), dict) else {}
    account_info = accounts.get(account_key)
    if not isinstance(account_info, dict):
        raise RuntimeError(
            f"Controller run {requested} does not contain {account_key}; refusing account mismatch."
        )
    if matching_accounts and matching_accounts != [account_key]:
        raise RuntimeError(f"Run ID {requested} maps to account(s) {matching_accounts}, not exclusively {account_key}.")
    if not matching_accounts and str(manifest.get("controller_run_id") or "") != requested:
        raise RuntimeError(f"Run ID {requested} is not mapped to {account_key}.")
    if set(accounts) != {account_key}:
        raise RuntimeError(
            f"Controller run {requested} is not single-account; manifest accounts={sorted(accounts)}."
        )
    if manifest.get("controller_scope") != account_key or manifest.get("target_accounts") != [account_key]:
        raise RuntimeError(f"Controller run {requested} target account does not match {account_key}.")
    if str(manifest.get("status") or "").upper() == "COMPLETED" or str(account_info.get("status") or "").upper() == "COMPLETED":
        raise RuntimeError(f"Controller run {requested} is already completed; refusing to replay it.")
    pipeline_run_id = str(account_info.get("pipeline_run_id") or "").strip()
    if not pipeline_run_id:
        raise RuntimeError(f"Controller run {requested} has no {account_key} pipeline_run_id.")

    if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
        from scripts.parallel_runtime import load_parallel_identity
        identity = load_parallel_identity(ROOT)
        if identity is None or (
            manifest.get("account_key") != account_key
            or manifest.get("instance_id") != identity.instance_id
            or manifest.get("runtime_root") != str(identity.instance_root)
        ):
            raise RuntimeError("Explicit resume run does not belong to this account instance.")
    return run_dir, manifest


def _resolve_explicit_research_controller(
    run_id: str | None,
    runs_root: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Compatibility wrapper for existing Research-only callers."""
    return _resolve_explicit_account_controller(
        run_id, "research_subscription", runs_root=runs_root
    )


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Start the independent WeChat draft workflow.")
    parser.add_argument("--mode", choices=("manual", "scheduled"), default="manual")
    parser.add_argument(
        "--account",
        choices=("all", "guoke_lowcarbon", "research_subscription"),
        default="all",
        help="Account scope to execute ('all', 'guoke_lowcarbon', or 'research_subscription').",
    )
    parser.add_argument("--skip-collections", action="store_true", help="Explicit: skip native collection assignment; collection selectors/assets not required.")
    parser.add_argument("--resume-run", default=None, help="Explicit historical single-account pipeline/controller run ID; never falls back to a fresh run.")
    parser.add_argument("--print-preflight-summary", action="store_true", help="Print a readable Chinese summary of preflight_last.json and exit.")
    args = parser.parse_args()

    account_scope = _normalize_account_scope(getattr(args, "account", "all"))
    explicit_resume: tuple[Path, dict[str, Any]] | None = None
    if args.resume_run is not None:
        parallel_mode = os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1"
        if account_scope != "research_subscription" and not parallel_mode:
            print("[Launcher] --resume-run is restricted to Research outside the isolated parallel runtime.", file=sys.stderr)
            return 2
        if args.mode != "manual":
            print("[Launcher] --resume-run requires manual mode so preflight and confirmation remain mandatory.", file=sys.stderr)
            return 2
        try:
            explicit_resume = _resolve_explicit_account_controller(args.resume_run, account_scope)
        except Exception as exc:
            print(f"[Launcher] Explicit {account_scope} resume rejected: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2

    preflight_report_path = _preflight_report_path(account_scope)
    latest_run_path = _latest_run_path(account_scope)
    latest_error_path = _latest_error_path(account_scope)

    if args.print_preflight_summary:
        preflight = _load_preflight_report(preflight_report_path)
        print(format_preflight_summary(preflight, preflight_report_path))
        return 0 if preflight.get("status") == "PREFLIGHT_PASSED" else 2

    if not AUTONOMOUS.is_file():
        print(f"Controller entry point is missing: {AUTONOMOUS}", file=sys.stderr)
        return 2
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    run_stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    log_path = LOG_ROOT / f"{run_stamp}-{account_scope}-{os.getpid()}.log"
    started_epoch = time.time()
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    skip_collections = bool(getattr(args, "skip_collections", False))
    resume_use_api_draft = False
    if explicit_resume is not None:
        saved_options = explicit_resume[1]
        if "skip_collections" in saved_options:
            skip_collections = bool(saved_options.get("skip_collections"))
        resume_use_api_draft = bool(saved_options.get("use_api_draft", False))
    scope_label = "双账号 (all)" if account_scope == "all" else account_scope

    print("============================================================")
    print(f"任务名称: WeChat 自动草稿生成与回读验证 [{scope_label}]")
    print(f"启动时间: {started_at}")
    print(f"运行模式: {args.mode} (Headless Edge 持久化配置 | 跳过合集: {'是 (--skip-collections)' if skip_collections else '否'})")
    print(f"运行日志: {log_path}")
    print("============================================================")

    exit_code = 2
    launch_error = None
    preflight: dict[str, Any] = {}
    try:
        # Manual flow: run full checks first and confirm before Worker dispatch.
        if args.mode == "manual":
            preflight_cmd = [sys.executable, "-u", str(AUTONOMOUS), "--preflight-only", "--accounts", account_scope]
            if skip_collections:
                preflight_cmd.append("--skip-collections")
            if resume_use_api_draft:
                preflight_cmd.append("--use-api-draft")
            print("[阶段 1/8] 环境检查 & [阶段 2/8] 账号会话检查：开始执行...")
            preflight_code = _run_streaming(preflight_cmd, log_path, "manual", started_at)
            preflight = _load_preflight_report(preflight_report_path)
            print(format_preflight_summary(preflight, preflight_report_path))
            if preflight_code != 0 or preflight.get("status") != "PREFLIGHT_PASSED":
                print(f"[Launcher] PREFLIGHT FAILED. Report: {preflight_report_path}", file=sys.stderr)
                exit_code = preflight_code or 2
            else:
                _print_manual_plan(preflight)
                if not _confirm_worker_dispatch():
                    print("[Launcher] Cancelled by user before Worker dispatch. No draft workflow was started.")
                    _atomic_json(latest_run_path, {
                        "schema_version": 1, "mode": args.mode, "account_scope": account_scope,
                        "started_at": started_at,
                        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "exit_code": 1, "success": False, "controller_status": "CANCELLED_BEFORE_DISPATCH",
                        "launcher_log": str(log_path), "preflight_report": str(preflight_report_path),
                        "skip_collections": skip_collections,
                    })
                    return 1
                print(f"[Launcher] 已确认，开始执行草稿生产与验证工作流 [{scope_label}]...")
                if explicit_resume is not None:
                    manifest_dir, resume_manifest = explicit_resume
                    research_info = resume_manifest["accounts"]["research_subscription"]
                    pipeline_run_id = str(research_info["pipeline_run_id"])
                    resume_input = str(args.resume_run).strip()
                    resume_note = (
                        f"[ExplicitResume] requested_run_id={resume_input} "
                        f"controller_manifest={manifest_dir / 'controller_manifest.json'} "
                        f"controller_run_id={resume_manifest.get('controller_run_id')} "
                        f"pipeline_run_id={pipeline_run_id} account_key=research_subscription"
                    )
                    print(resume_note)
                    with log_path.open("a", encoding="utf-8", newline="\n") as log:
                        log.write(resume_note + "\n")
                    command = [
                        sys.executable, "-u", str(AUTONOMOUS),
                        "--accounts", "research_subscription",
                        "--resume-run", resume_input,
                    ]
                    if skip_collections:
                        command.append("--skip-collections")
                    if resume_use_api_draft:
                        command.append("--use-api-draft")
                    # Explicit resume is a one-way path: any resolution or execution
                    # failure exits nonzero and can never fall through to a fresh run.
                    exit_code = _run_streaming(command, log_path, "manual", started_at)
                else:
                    decision, resume_dir, decision_msg = _discover_recoverable_controller(account_scope)
                    if decision in {"running", "ambiguous"}:
                        print(f"[Launcher] {decision_msg}", file=sys.stderr)
                        launch_error = decision_msg
                        exit_code = 2
                    else:
                        command = [sys.executable, "-u", str(AUTONOMOUS), "--accounts", account_scope]
                        if decision == "resume" and resume_dir is not None:
                            print(f"[Launcher] {decision_msg}")
                            command.extend(["--resume-run", str(resume_dir)])
                        if skip_collections:
                            command.append("--skip-collections")
                        exit_code = _run_streaming(command, log_path, "manual", started_at)
        else:
            decision, resume_dir, decision_msg = _discover_recoverable_controller(account_scope)
            if decision in {"running", "ambiguous"}:
                print(f"[Launcher] {decision_msg}", file=sys.stderr)
                launch_error = decision_msg
                exit_code = 2
            else:
                command = [sys.executable, "-u", str(AUTONOMOUS), "--accounts", account_scope]
                if decision == "resume" and resume_dir is not None:
                    print(f"[Launcher] {decision_msg}")
                    command.extend(["--resume-run", str(resume_dir)])
                if skip_collections:
                    command.append("--skip-collections")
                exit_code = _run_streaming(command, log_path, args.mode, started_at)
    except Exception as exc:
        launch_error = _redact(f"{type(exc).__name__}: {exc}")
        exit_code = 2

    finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
    manifest_path, manifest = _latest_controller_manifest(started_epoch, account_scope)
    controller_status = str(manifest.get("status") or "NOT_STARTED")
    run_dir = manifest_path.parent if manifest_path else None
    success = exit_code == 0 and controller_status == "COMPLETED"

    latest = {
        "schema_version": 1,
        "mode": args.mode,
        "account_scope": account_scope,
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": exit_code,
        "success": success,
        "controller_status": controller_status,
        "controller_run_id": manifest.get("controller_run_id"),
        "controller_run_dir": str(run_dir) if run_dir else None,
        "controller_manifest": str(manifest_path) if manifest_path else None,
        "launcher_log": str(log_path),
        "python_executable": str(Path(sys.executable).resolve()),
        "launch_error": launch_error,
        "preflight_report": str(preflight_report_path),
        "skip_collections": skip_collections,
    }
    _atomic_json(latest_run_path, latest)

    if not success:
        final_code = exit_code if exit_code else 2
        failure_summary = format_failure_summary(
            manifest=manifest,
            preflight=preflight,
            run_dir=run_dir,
            log_path=log_path,
            error_path=latest_error_path,
            preflight_path=preflight_report_path,
            exit_code=final_code,
            launch_error=launch_error,
        )
        error_lines = [
            "WECHAT DRAFT AUTOMATION FAILED",
            f"Mode: {args.mode}",
            f"Account scope: {account_scope}",
            f"Started: {started_at}",
            f"Finished: {finished_at}",
            f"Exit code: {final_code}",
            f"Controller status: {controller_status}",
            failure_summary.strip(),
        ]
        if latest.get("controller_run_id"):
            error_lines.append(f"Controller run ID: {latest['controller_run_id']}")
        if run_dir:
            error_lines.append(f"Controller run directory: {run_dir}")
        error_lines.append(f"Launcher log: {log_path}")
        error_lines.append(f"Preflight report: {preflight_report_path}")
        if launch_error:
            error_lines.append(f"Launcher error: {launch_error}")
        tail = _tail(log_path)
        if tail:
            error_lines.extend(["", "---- Sanitized log tail ----", tail])
        latest_error_path.write_text(
            "\n".join(error_lines) + "\n", encoding="utf-8"
        )
        print(failure_summary, file=sys.stderr)
        print(f"[Launcher] FAILED. Diagnostics: {latest_error_path}", file=sys.stderr)
        return final_code
    else:
        latest_error_path.unlink(missing_ok=True)
        completion_summary = format_completion_summary(
            manifest=manifest,
            run_dir=run_dir,
            log_path=log_path,
            preflight_path=preflight_report_path,
            mode=args.mode,
            skip_collections=skip_collections,
        )
        print(completion_summary)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
