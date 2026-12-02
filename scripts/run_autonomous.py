"""Single-entry autonomous runner for both WeChat draft accounts.

This controller owns run identity, per-account isolation, restart recovery,
event logging, and bounded reconciliation of Worker Jobs. Draft publication
and mass-send are deliberately outside this workflow.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.pipeline_resume import PipelineRunStore, _process_is_alive
from scripts.common import read_json
from scripts.opencode_usage import append_usage_record


ACCOUNTS = (
    ("guoke_lowcarbon", "国科低碳视界"),
    ("research_subscription", "成核生长"),
)
ACTIVE_STATES = {
    "CREATED", "PREFLIGHT", "RUNNING", "RECOVERING", "FAILED_PREFLIGHT",
    "NEEDS_RECOVERY", "COLLECTION_PENDING", "WAITING_FOR_WORKERS",
}


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _redact_text(value: str) -> str:
    value = re.sub(
        r"(?i)(access_token|appsecret|app_secret|cookie|authorization|token)(\s*[=:]\s*)[^&\s,;]+",
        r"\1\2[REDACTED]",
        value,
    )
    return value


def _safe_payload(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            low = str(key).lower()
            is_secret_key = (
                low != "worker_authorization"
                and (
                    any(word in low for word in ("secret", "cookie", "authorization"))
                    or bool(re.search(r"(?:^|_)(?:access|refresh|api|bearer|wx)?_?token$", low))
                )
            )
            if not is_secret_key:
                result[str(key)] = _safe_payload(item)
        return result
    if isinstance(value, list):
        return [_safe_payload(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(_safe_payload(payload), ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


class _Tee:
    def __init__(self, console, file_handle):
        self.console = console
        self.file_handle = file_handle

    def write(self, value):
        safe = _redact_text(str(value))
        self.console.write(safe)
        self.file_handle.write(safe)
        self.file_handle.flush()
        return len(value)

    def flush(self):
        self.console.flush()
        self.file_handle.flush()

    def isatty(self):
        return False


def _controller_root() -> Path:
    return ROOT / "data" / "autonomous_runs"


def _resolve_resume_run_arg(value: str | None, root: Path | None = None) -> Path | None:
    """Resolve an explicit controller directory or its unique date-scoped run ID."""
    if value is None or not str(value).strip():
        return None
    requested = Path(str(value)).expanduser()
    if requested.is_dir():
        return requested.resolve()

    raw = str(value).strip()
    if Path(raw).name != raw or raw in {".", ".."}:
        raise RuntimeError(f"Controller run directory does not exist: {value}")

    search_root = (root or _controller_root()).resolve()
    matches: list[Path] = []
    if search_root.is_dir():
        for candidate in search_root.glob("*/*"):
            if not candidate.is_dir():
                continue
            manifest_path = candidate / "controller_manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(manifest, dict):
                controller_id_matches = manifest.get("controller_run_id") == raw
                accounts = manifest.get("accounts")
                pipeline_id_matches = (
                    isinstance(accounts, dict)
                    and any(
                        isinstance(account, dict) and account.get("pipeline_run_id") == raw
                        for account in accounts.values()
                    )
                )
                if controller_id_matches or pipeline_id_matches:
                    matches.append(candidate.resolve())

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RuntimeError(f"Controller run ID is ambiguous across date folders: {raw}")
    raise RuntimeError(f"Controller run ID was not found under {search_root}: {raw}")



def _new_run_id() -> str:
    return datetime.now().astimezone().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]


def _find_incomplete_runs(root: Path) -> list[Path]:
    matches = []
    if not root.exists():
        return matches
    for path in root.glob("**/controller_manifest.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("status") in ACTIVE_STATES:
            matches.append(path.parent.resolve())
    return sorted(matches)


def _acquire_lock(run_dir: Path, lock_name: str = ".controller-lease.json"):
    lock_path = run_dir / lock_name
    lease = {"pid": os.getpid(), "hostname": socket.gethostname(), "created_at": _now()}
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(lease, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            return lock_path
        except FileExistsError:
            try:
                old = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise RuntimeError(f"Unreadable controller lease; refusing concurrent execution: {lock_path}")
            if old.get("hostname") != socket.gethostname():
                raise RuntimeError("Controller lease belongs to another host; refusing to steal it.")
            if _process_is_alive(int(old.get("pid", 0))):
                raise RuntimeError(f"Another controller process is still active (PID {old.get('pid')}).")
            lock_path.unlink(missing_ok=True)
    raise RuntimeError("Unable to acquire the controller process lease.")


def _resolve_account_scope(target_accounts: list[str] | None) -> tuple[list[str], str]:
    valid_keys = [k for k, _ in ACCOUNTS]
    if not target_accounts:
        return valid_keys, "all"
    requested = {str(a).strip() for a in target_accounts if str(a).strip()}
    ordered = [k for k in valid_keys if k in requested]
    unknown = sorted(requested - set(valid_keys))
    if unknown:
        raise ValueError(f"Unknown account key(s): {', '.join(unknown)}")
    if not ordered:
        return valid_keys, "all"
    if len(ordered) == len(valid_keys):
        return ordered, "all"
    return ordered, ",".join(ordered)


def _acquire_account_locks(root: Path, target_accounts: list[str] | None) -> list[Path]:
    """Acquire per-account controller leases in canonical order, rolling back on failure."""
    ordered, _ = _resolve_account_scope(target_accounts)
    legacy_lock = root / ".controller-lease.json"
    if legacy_lock.is_file():
        try:
            old = json.loads(legacy_lock.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError(f"Unreadable legacy controller lease; refusing concurrent execution: {legacy_lock}")
        if old.get("hostname") != socket.gethostname():
            raise RuntimeError("Legacy controller lease belongs to another host; refusing to steal it.")
        if _process_is_alive(int(old.get("pid", 0))):
            raise RuntimeError(f"Another legacy controller process is still active (PID {old.get('pid')}).")
        legacy_lock.unlink(missing_ok=True)

    acquired: list[Path] = []
    try:
        for account_key in ordered:
            acquired.append(_acquire_lock(root, lock_name=f".controller-lease.{account_key}.json"))
    except Exception:
        for path in reversed(acquired):
            path.unlink(missing_ok=True)
        raise
    return acquired


def _release_locks(lock_paths: list[Path]) -> None:
    for path in reversed(lock_paths):
        path.unlink(missing_ok=True)


def _preflight_browser_runtime() -> dict[str, Any]:
    """Verify Playwright can launch the configured Microsoft Edge channel in Headless mode."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Install the browser extra with: "
            "python -m pip install -e \".[browser]\""
        ) from exc
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                channel="msedge",
                headless=True,
                args=["--no-first-run", "--disable-background-networking"],
            )
            browser_version = str(getattr(browser, "version", "") or "")
            browser.close()
            return {
                "channel": "msedge",
                "version": browser_version or None,
                "headless": True,
                "available": True,
                "connection_mode": "headless_persistent_profile",
            }
    except Exception as exc:
        raise RuntimeError(
            f"Microsoft Edge/Playwright preflight failed before Worker dispatch: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _session_preflight_failure_state(auth_state: str, auth_reason: str) -> str:
    if auth_state == "login_required":
        return "SESSION_EXPIRED"
    if auth_reason == "account_identity_mismatch":
        return "ACCOUNT_IDENTITY_MISMATCH"
    return "SESSION_AUTH_UNVERIFIED"


def _preflight_wechat_sessions(account_report: dict[str, Any]) -> dict[str, str]:
    """Verify both persistent Edge profiles are already authenticated in Headless mode."""
    try:
        from playwright.sync_api import sync_playwright
        from scripts.browser_control import _start_context, page_probe, classify_auth_state, _read_configured_account_identity
    except ImportError as exc:
        raise RuntimeError(
            "Playwright/browser-control runtime is unavailable; cannot verify both WeChat sessions."
        ) from exc

    browser_config_path = ROOT / "config" / "browser.json"
    if not browser_config_path.is_file():
        raise RuntimeError(f"Required local browser config is missing: {browser_config_path}")
    browser_config = read_json(browser_config_path)
    account_selector = browser_config.get("selectors", {}).get("account_name", "")
    if not isinstance(account_selector, str) or not account_selector.strip():
        raise RuntimeError("config/browser.json must define selectors.account_name for account preflight.")

    statuses: dict[str, str] = {}
    failures: list[str] = []
    with sync_playwright() as playwright:
        for account_key, details in account_report.items():
            context = None
            try:
                profile = Path(details["profile_dir"])
                context = _start_context(playwright, profile, headless=True)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1500)
                token_present = bool(re.search(r"token=\d+", str(getattr(page, "url", "") or "")))
                snapshot = page_probe(page)
                from scripts.browser_control import read_account_identity_with_fallback
                observed_name, identity_error, matched_selector = read_account_identity_with_fallback(
                    page, account_selector
                )
                auth_state, auth_reason = classify_auth_state(
                    snapshot,
                    expected_account=str(details.get("label") or ""),
                    observed_account=observed_name,
                )
                details["profile_check"] = {
                    "profile_available": profile.is_dir(),
                    "authenticated": bool(auth_state == "authenticated" and token_present),
                    "account_identity": "matched" if auth_reason == "configured_account_identity_match" else "mismatched",
                    "token_present": token_present,
                    "account_selector_matched": matched_selector,
                }
                if auth_state != "authenticated" or not token_present:
                    detail = identity_error or auth_reason
                    if not token_present and auth_state == "authenticated":
                        detail = "authenticated_token_missing"
                    failure_state = _session_preflight_failure_state(auth_state, auth_reason)
                    statuses[account_key] = failure_state
                    raise RuntimeError(
                        f"{failure_state}: WeChat session cannot be used for the configured account "
                        f"(reason={detail}, token_present={token_present}). No QR code was captured, no headed login window was opened, "
                        "and the controller did not clear, recreate, or replace the persistent Profile or deliberately alter its authentication data."
                    )
                statuses[account_key] = "SESSION_READY_ACCOUNT_VERIFIED"
                details["preflight_ok"] = True
                details["preflight_status"] = "SESSION_READY_ACCOUNT_VERIFIED"
                details["preflight_error"] = None
            except Exception as exc:
                error = _redact_text(f"{type(exc).__name__}: {exc}")
                statuses.setdefault(account_key, "SESSION_PREFLIGHT_FAILED")
                details["preflight_ok"] = False
                details["preflight_status"] = statuses[account_key]
                details["preflight_error"] = error
                failures.append(f"{account_key} [{statuses[account_key]}]: {error}")
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
    return statuses


COLLECTION_PILLAR_IDS = (
    "scientific_agents",
    "computational_chemistry",
    "multiscale_simulation",
    "scientific_ml",
    "research_data",
    "literature_manuscript",
    "industrial_rd",
)


def _validate_local_collection_assets(target_accounts: list[str] | None = None) -> dict[str, Any]:
    """Validate both accounts' seven album mappings and native profile-card assets."""
    from scripts.collections import load_native_profile_card, resolve_collection
    from scripts.native_collection_assigner import album_id_from_url

    report: dict[str, Any] = {}
    selected = set(_resolve_account_scope(target_accounts)[0])
    for account_key, label in ACCOUNTS:
        if account_key not in selected:
            continue
        validated = []
        for pillar_id in COLLECTION_PILLAR_IDS:
            _, account, collection = resolve_collection(account_key, pillar_id)
            collection_name = str(collection.get("name") or "").strip()
            if not collection_name:
                raise RuntimeError(
                    f"Collection name is empty for {account_key}/{pillar_id}."
                )
            album_id = album_id_from_url(collection.get("url", ""))
            if not account.get("biz_id"):
                raise RuntimeError(f"collections.json is missing biz_id for {account_key}.")
            validated.append({
                "pillar_id": pillar_id,
                "collection_name": collection_name,
                "album_id": album_id,
            })
        _, profile_card_path = load_native_profile_card(account_key)
        report[account_key] = {
            "display_name": label,
            "validated_collection_count": len(validated),
            "profile_card_path": str(profile_card_path),
            "collections": validated,
        }
    return report


def _preflight(
    *,
    skip_collections: bool = False,
    use_api_draft: bool = False,
    target_accounts: list[str] | None = None,
) -> dict[str, Any]:
    ordered_accounts, _ = _resolve_account_scope(target_accounts)
    selected_pairs = [(k, lbl) for k, lbl in ACCOUNTS if k in ordered_accounts]
    config_dir = ROOT / "config"
    accounts_path = config_dir / "accounts.json"
    browser_path = config_dir / "browser.json"
    collections_path = config_dir / "collections.json"
    required_paths = [accounts_path, browser_path]
    if not skip_collections:
        required_paths.append(collections_path)
    for path in required_paths:
        if not path.is_file():
            raise RuntimeError(f"Required local configuration is missing: {path}")

    accounts_cfg = read_json(accounts_path)
    accounts = accounts_cfg.get("accounts", accounts_cfg)
    browser_cfg = read_json(browser_path)
    selectors = browser_cfg.get("selectors", {})
    required_selectors = [
        "account_name", "title", "save_draft",
    ]
    missing = [key for key in required_selectors if not selectors.get(key)]
    if missing:
        raise RuntimeError("config/browser.json is missing live UI selectors: " + ", ".join(missing))
    markers = browser_cfg.get("save_success_markers")
    if not isinstance(markers, list) or not markers or not all(
        isinstance(marker, str) and marker.strip() for marker in markers
    ):
        raise RuntimeError("config/browser.json must define observed save_success_markers.")

    account_report = {}
    for key, label in selected_pairs:
        account = accounts.get(key)
        if not isinstance(account, dict):
            raise RuntimeError(f"config/accounts.json has no account entry: {key}")
        draft_transport = "api" if use_api_draft else str(account.get("draft_transport") or "authenticated_edge_session")
        if draft_transport == "api":
            if account.get("allow_api_draft") is not True:
                raise RuntimeError(
                    f"Account {key} does not explicitly allow API draft creation "
                    f"(allow_api_draft=false). Enable allow_api_draft for the target account(s) before API draft submission."
                )
        if any(account.get(flag) for flag in (
            "allow_api_publish", "allow_api_mass_send",
            "allow_scheduled_publish", "allow_scheduled_mass_send",
        )):
            raise RuntimeError(
                f"Account {key} must keep publish, scheduled-publish and mass-send permissions disabled."
            )
        profile_value = str(account.get("profile_dir", "")).strip()
        if not profile_value:
            raise RuntimeError(f"Browser profile_dir is empty for {key}.")
        profile = Path(profile_value)
        if not profile.is_absolute():
            profile = ROOT / profile
        if not use_api_draft and not profile.is_dir():
            raise RuntimeError(f"Browser profile directory is missing for {key}: {profile}")
        account_report[key] = {
            "label": label,
            "profile_dir": str(profile),
            "draft_transport": "authenticated_edge_session",
        }

    if skip_collections or use_api_draft:
        collection_assets = {"skipped": True, "reason": "skip_collections_enabled" if skip_collections else "api_draft_mode"}
    else:
        collection_assets = _validate_local_collection_assets(ordered_accounts)

    if use_api_draft:
        edge_runtime = {
            "available": False,
            "cdp_status": "NOT_REQUIRED_API_DRAFT_MODE",
            "endpoint": None,
            "connection_mode": "wechat_official_account_api",
            "approval_may_be_required": False,
        }
        session_statuses = {}
        from scripts.wechat_api import load_account, WeChatClient
        for key, label in selected_pairs:
            account = accounts.get(key)
            try:
                acct = load_account(key, accounts_path)
                client = WeChatClient(acct["app_id"], acct["app_secret"], acct["key"])
                client.token(force=False)
                session_statuses[key] = "API_TOKEN_OK"
                account_report[key]["draft_transport"] = "wechat_official_account_api"
                account_report[key]["app_id_env"] = account.get("app_id_env")
                account_report[key]["app_secret_env"] = account.get("app_secret_env")
            except Exception as exc:
                session_statuses[key] = "API_CREDENTIAL_OR_TOKEN_FAILED"
                account_report[key]["preflight_ok"] = False
                account_report[key]["preflight_status"] = "API_CREDENTIAL_OR_TOKEN_FAILED"
                account_report[key]["preflight_error"] = _redact_text(f"{type(exc).__name__}: {exc}")
            else:
                account_report[key]["preflight_ok"] = True
                account_report[key]["preflight_status"] = "API_TOKEN_OK"
                account_report[key]["preflight_error"] = None
    else:
        edge_runtime = _preflight_browser_runtime()
        session_statuses = _preflight_wechat_sessions(account_report)

    try:
        from scripts import worker_orchestrator
        if not worker_orchestrator.HAS_OPENCODE:
            raise RuntimeError("OpenCode CLI executable was not found.")
        cli_runtime = worker_orchestrator.core.preflight(ROOT)
        snapshot, policy, routes = worker_orchestrator._load_runtime_model_routes(str(ROOT))
    except Exception as exc:
        raise RuntimeError(f"OpenCode CLI/model preflight failed: {exc}") from exc
    if bool(policy.get("allow_over_limit", False)) or bool(policy.get("paid_fallback_enabled", False)):
        raise RuntimeError("Model policy allows over-limit or paid fallback; autonomous draft run is fail-closed.")
    roles_policy = policy.get("roles", {}) if isinstance(policy.get("roles"), dict) else {}
    if any(
        bool(role_policy.get("allow_paid_fallback", False))
        for role_policy in roles_policy.values() if isinstance(role_policy, dict)
    ):
        raise RuntimeError("At least one role allows paid fallback; autonomous draft run is fail-closed.")
    for role in ("translator", "writer", "reviewer"):
        if not routes.get(role):
            raise RuntimeError(f"No authorized {role} model is available under the current policy.")
        for candidate in routes.get(role, []):
            prices = candidate.get("prices_per_million_tokens") or {}
            if any(prices.get(k) is None for k in ("input", "output", "cache_read", "cache_write")):
                raise RuntimeError(
                    f"Unknown pricing for model {candidate.get('model_id')!r} in role {role!r}; "
                    "unknown-price models must be excluded and cannot authorize Worker dispatch."
                )

    import importlib.metadata
    import platform

    try:
        playwright_version = importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        playwright_version = None

    def _route_detail(role: str) -> dict[str, Any]:
        candidates = routes.get(role, []) or []
        role_policy = roles_policy.get(role, {}) if isinstance(roles_policy, dict) else {}
        estimates = role_policy.get("estimated_tokens", {}) if isinstance(role_policy, dict) else {}
        detail_candidates = []
        for idx, item in enumerate(candidates):
            prices = item.get("prices_per_million_tokens") or {}
            detail_candidates.append({
                "order": idx + 1,
                "is_primary": idx == 0,
                "model_id": item.get("model_id"),
                "model_name": item.get("name") or item.get("model_id"),
                "status": item.get("model_status") or item.get("availability") or "unknown",
                "availability": item.get("availability"),
                "pricing_class": item.get("pricing_class"),
                "prices_per_million_tokens_usd": {
                    "input": prices.get("input"),
                    "output": prices.get("output"),
                    "cache_read": prices.get("cache_read"),
                    "cache_write": prices.get("cache_write"),
                },
                "estimated_tokens": {
                    "input": (estimates or {}).get("input", 0),
                    "output": (estimates or {}).get("output", 0),
                    "cache_read": (estimates or {}).get("cache_read", 0),
                    "cache_write": (estimates or {}).get("cache_write", 0),
                },
                "estimated_cost_usd": item.get("estimated_cost_usd"),
            })
        return {
            "role": role,
            "primary_model": detail_candidates[0] if detail_candidates else None,
            "candidates": detail_candidates,
            "fallback_order": [c.get("model_id") for c in detail_candidates],
            "authorized_model_ids": [c.get("model_id") for c in detail_candidates],
            "paid_fallback_enabled_for_role": bool(role_policy.get("allow_paid_fallback", False)) if isinstance(role_policy, dict) else False,
            "estimated_tokens": estimates or {},
        }

    worker_authorization = {
        "catalog_fetched_at": snapshot.fetched_at,
        "catalog_source": snapshot.source,
        "catalog_sha256": snapshot.snapshot_sha256,
        "paid_fallback_enabled": bool(policy.get("paid_fallback_enabled", False)),
        "allow_over_limit": bool(policy.get("allow_over_limit", False)),
        "roles": {
            role: _route_detail(role)
            for role in ("translator", "writer", "reviewer")
        },
        "authorized_models": {
            role: [c.get("model_id") for c in (routes.get(role) or [])]
            for role in ("translator", "writer", "reviewer")
        },
        "dispatch_allowed_only_for": "authorized OpenCode CLI jobs under current project policy; draft-only",
    }

    return {
        "project_root": str(ROOT),
        "runtime": {
            "python_executable": str(Path(sys.executable).resolve()),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "playwright_version": playwright_version,
            "edge": edge_runtime,
            "worker_engine": "opencode_cli",
            "opencode_cli": cli_runtime,
        },
        "accounts": account_report,
        "collection_assets": collection_assets,
        "collections_skipped": bool(skip_collections),
        "use_api_draft": bool(use_api_draft),
        "wechat_sessions": session_statuses,
        "opencode_cli_available": True,
        "model_catalog_source": snapshot.source,
        "model_catalog_sha256": snapshot.snapshot_sha256,
        "model_catalog_fetched_at": snapshot.fetched_at,
        "model_order": {
            role: [item.get("model_id") for item in routes.get(role, [])]
            for role in ("translator", "writer", "reviewer")
        },
        "worker_authorization": worker_authorization,
        "paid_fallback_enabled": False,
        "publication_enabled": False,
    }


def _new_controller(root: Path, target_accounts: list[str] | None = None) -> tuple[Path, dict[str, Any]]:
    ordered_accounts, scope = _resolve_account_scope(target_accounts)
    selected_pairs = [(k, lbl) for k, lbl in ACCOUNTS if k in ordered_accounts]
    run_id = _new_run_id()
    date_dir = datetime.now().astimezone().strftime("%Y-%m-%d")
    run_dir = root / date_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    manifest = {
        "schema_version": 1,
        "controller_run_id": run_id,
        "controller_scope": scope,
        "target_accounts": ordered_accounts,
        "created_at": _now(),
        "updated_at": _now(),
        "status": "CREATED",
        "project_root": str(ROOT),
        "accounts": {
            key: {
                "label": label,
                "status": "PENDING",
                "pipeline_run_id": _new_run_id(),
                "started_at": None,
                "finished_at": None,
            }
            for key, label in selected_pairs
        },
    }
    if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
        from scripts.parallel_runtime import load_parallel_identity
        parallel_identity = load_parallel_identity(ROOT)
        if parallel_identity is None or len(ordered_accounts) != 1 or parallel_identity.account_key != ordered_accounts[0]:
            raise RuntimeError("New controller does not match a single-account parallel instance.")
        manifest["account_key"] = parallel_identity.account_key
        manifest["instance_id"] = parallel_identity.instance_id
        manifest["runtime_root"] = str(parallel_identity.instance_root)
    _atomic_json(run_dir / "controller_manifest.json", manifest)
    return run_dir, manifest


def _event(run_dir: Path, manifest: dict[str, Any], name: str, details: dict[str, Any] | None = None):
    payload = {"timestamp": _now(), "event": name, "details": _safe_payload(details or {})}
    _append_jsonl(run_dir / "events.jsonl", payload)
    manifest["updated_at"] = _now()
    _atomic_json(run_dir / "controller_manifest.json", manifest)


def _pipeline_run_dir(account_key: str, pipeline_run_id: str) -> Path:
    date_part = pipeline_run_id[:8]
    date = f"{date_part[:4]}-{date_part[4:6]}-{date_part[6:8]}"
    return ROOT / "data" / "daily_runs" / date / account_key / pipeline_run_id


def _collect_worker_receipts(
    pipeline_run_dirs: Iterable[Path],
    pending_ledger_path: Path | None = None,
    project_root: Path = ROOT,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    """Find unconfirmed receipts in Pipeline folders and the global Worker ledger.

    Translator artifacts are stored beside the paper translation package, which
    may be outside data/daily_runs. The append-only pending ledger is therefore
    the authoritative cross-directory index.
    """
    root = project_root.resolve()
    receipts: dict[str, tuple[Path, dict[str, Any]]] = {}

    def add_receipt(receipt_path: Path, expected_job_id: str | None = None) -> None:
        try:
            resolved = receipt_path.expanduser().resolve()
            if not resolved.is_relative_to(root):
                return
            receipt = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        job_id = str(receipt.get("job_id") or "")
        if not job_id or (expected_job_id and job_id != str(expected_job_id)):
            return
        if receipt.get("artifact_state") == "ARTIFACT_READY_UNCONFIRMED":
            receipts[job_id] = (resolved, receipt)

    for pipeline_dir in pipeline_run_dirs:
        if not pipeline_dir.is_dir():
            continue
        for receipt_path in pipeline_dir.rglob("*.worker_result.json"):
            add_receipt(receipt_path)

        # Translator chunks are stored beside the source paper, not necessarily
        # inside the daily run. Resolve that exact folder from its saved context.
        source_context = pipeline_dir / "source_context.json"
        if source_context.is_file():
            try:
                context = json.loads(source_context.read_text(encoding="utf-8"))
                paper_dir_value = context.get("paper_dir")
                paper_dir = Path(paper_dir_value) if paper_dir_value else None
                if paper_dir is not None and not paper_dir.is_absolute():
                    paper_dir = root / paper_dir
                if paper_dir is not None and paper_dir.is_dir():
                    translation_dir = paper_dir / "translation"
                    if translation_dir.is_dir():
                        for receipt_path in translation_dir.rglob("*.worker_result.json"):
                            add_receipt(receipt_path)
            except (OSError, ValueError, json.JSONDecodeError):
                pass

    ledger = pending_ledger_path or (root / "data" / "runtime" / "opencode" / "pending_worker_jobs.jsonl")
    if ledger.is_file():
        try:
            lines = ledger.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            receipt_value = record.get("receipt_path")
            job_id = record.get("job_id")
            if receipt_value and job_id:
                receipt_path = Path(receipt_value)
                if not receipt_path.is_absolute():
                    receipt_path = root / receipt_path
                add_receipt(receipt_path, str(job_id))

    return receipts


def _collect_worker_jobs(
    pipeline_run_dirs: Iterable[Path],
    pending_ledger_path: Path | None = None,
    project_root: Path = ROOT,
) -> dict[str, dict[str, Any]]:
    """Collect resumable jobs from artifact receipts and durable state records."""
    root = project_root.resolve()
    pipelines = list(pipeline_run_dirs)
    jobs: dict[str, dict[str, Any]] = {}

    def add_record(
        record: dict[str, Any],
        *,
        role: str,
        record_path: Path,
        record_kind: str,
        output_path: Path | None = None,
        receipt_path: Path | None = None,
    ) -> None:
        job_id = str(record.get("job_id") or "")
        state = str(record.get("state") or "")
        if not job_id:
            return
        try:
            resolved_record = record_path.resolve()
            if not resolved_record.is_relative_to(root):
                return
        except OSError:
            return
        resolved_output = None
        if output_path is not None:
            try:
                resolved_output = output_path.resolve()
                if not resolved_output.is_relative_to(root):
                    return
            except OSError:
                return
        active = state in {"starting", "running", "outcome_unknown", "artifact_ready_unconfirmed"}
        if not active and job_id not in jobs:
            return
        existing = jobs.get(job_id, {})
        is_receipt = record_kind == "artifact_receipt"
        retained_record_path = existing.get("record_path") if is_receipt else None
        retained_record_kind = existing.get("record_kind") if is_receipt else None
        item = {
            **existing,
            "job_id": job_id,
            "role": record.get("role") or existing.get("role") or role,
            "model_id": record.get("model_id") or existing.get("model_id"),
            "session_id": record.get("session_id") or existing.get("session_id"),
            "chunk_id": record.get("chunk_id") or existing.get("chunk_id"),
            "input_signature": record.get("input_signature") or existing.get("input_signature"),
            "output_sha256": record.get("output_sha256") or existing.get("output_sha256"),
            "final_text_sha256": record.get("final_text_sha256") or existing.get("final_text_sha256"),
            "artifact_path": record.get("artifact_path") or existing.get("artifact_path"),
            "result_path": record.get("result_path") or existing.get("result_path"),
            "artifact_state": record.get("artifact_state") or existing.get("artifact_state"),
            "remote_job_state": record.get("remote_job_state") or existing.get("remote_job_state") or state or "UNKNOWN",
            "record_path": retained_record_path or str(resolved_record),
            "record_kind": retained_record_kind or record_kind,
        }
        if resolved_output is not None:
            item["output_path"] = str(resolved_output)
        if receipt_path is not None:
            try:
                resolved_receipt = receipt_path.resolve()
                if resolved_receipt.is_relative_to(root) and resolved_receipt.is_file():
                    item["receipt_path"] = str(resolved_receipt)
            except OSError:
                pass
        jobs[job_id] = item

    for pipeline_dir in pipelines:
        if not pipeline_dir.is_dir():
            continue
        # Writer and final Reviewer durable sidecars.
        for sidecar in pipeline_dir.rglob("*.job.json"):
            try:
                record = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            output_path = sidecar.with_name(sidecar.name[:-len(".job.json")])
            role = "writer" if record.get("slot") is not None else "reviewer"
            receipt = output_path.with_name(output_path.name + ".worker_result.json")
            add_record(
                record, role=role, record_path=sidecar,
                record_kind="job_sidecar", output_path=output_path,
                receipt_path=receipt,
            )

        source_context = pipeline_dir / "source_context.json"
        if not source_context.is_file():
            continue
        try:
            context = json.loads(source_context.read_text(encoding="utf-8"))
            paper_dir_value = context.get("paper_dir")
            paper_dir = Path(paper_dir_value) if paper_dir_value else None
            if paper_dir is not None and not paper_dir.is_absolute():
                paper_dir = root / paper_dir
            if paper_dir is None or not paper_dir.is_dir():
                continue
            translation_dir = (paper_dir / "translation").resolve()
            if not translation_dir.is_relative_to(root) or not translation_dir.is_dir():
                continue

            for progress_path in translation_dir.rglob("chunks_manifest.json"):
                try:
                    payload = json.loads(progress_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                for chunk in payload.get("chunks", []):
                    if not isinstance(chunk, dict):
                        continue
                    chunk_id = str(chunk.get("chunk_id") or "")
                    output_path = progress_path.parent / f"{chunk_id}.zh.md" if chunk_id else None
                    receipt = output_path.with_name(output_path.name + ".worker_result.json") if output_path else None
                    add_record(
                        chunk, role="translator", record_path=progress_path,
                        record_kind="translation_chunk_manifest",
                        output_path=output_path, receipt_path=receipt,
                    )

            for review_sidecar in translation_dir.rglob("translation_review_job.json"):
                try:
                    record = json.loads(review_sidecar.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict):
                    add_record(
                        record, role="reviewer", record_path=review_sidecar,
                        record_kind="translation_review_sidecar",
                    )
        except (OSError, ValueError, json.JSONDecodeError):
            continue

    # The append-only global index also covers translations not referenced by a
    # still-present daily pipeline folder.
    receipts = _collect_worker_receipts(
        pipelines, pending_ledger_path=pending_ledger_path, project_root=root
    )
    for job_id, (receipt_file, receipt) in receipts.items():
        add_record(
            receipt, role=str(receipt.get("role") or "worker"),
            record_path=receipt_file, record_kind="artifact_receipt",
            output_path=Path(receipt.get("output_path", "")) if receipt.get("output_path") else None,
            receipt_path=receipt_file,
        )

    # A crash can occur after Popen succeeds but before the role-specific
    # Translator/Writer/Reviewer sidecar records the returned Job ID. Include
    # such unresolved CLI jobs in final reconciliation, even without a receipt.
    cli_jobs_root = root / "data" / "runtime" / "opencode" / "cli_jobs"
    if cli_jobs_root.is_dir():
        for job_record_path in cli_jobs_root.glob("*/job.json"):
            try:
                cli_record = json.loads(job_record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(cli_record, dict):
                continue
            if cli_record.get("state") not in {
                "starting", "running", "outcome_unknown"
            }:
                continue
            job_id = str(cli_record.get("job_id") or job_record_path.parent.name)
            if job_id in jobs:
                continue
            artifact_value = cli_record.get("artifact_path")
            result_value = cli_record.get("result_path")
            output_value = artifact_value or result_value
            output_path = Path(output_value) if output_value else None
            receipt_path = None
            if artifact_value:
                try:
                    from scripts.worker_artifacts import worker_artifact_paths
                    receipt_path = worker_artifact_paths(artifact_value)["receipt"]
                except (OSError, ValueError):
                    receipt_path = None
            add_record(
                cli_record,
                role=str(cli_record.get("role") or "worker"),
                record_path=job_record_path,
                record_kind="cli_job_record",
                output_path=output_path,
                receipt_path=receipt_path,
            )
    return jobs



def _merge_reconciled_job_record(
    saved: dict[str, Any],
    *,
    job_id: str,
    remote_state: str,
    usage: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Merge a confirmed remote terminal state without losing artifact cache identity."""
    if str(saved.get("job_id") or "") != str(job_id):
        return saved
    saved["state"] = remote_state
    saved["remote_job_state"] = remote_state
    saved["reconciled_at"] = _now()
    if usage:
        saved["usage"] = usage
    if remote_state == "completed":
        # A terminal remote state alone is not proof of a usable file artifact.
        # Require a protocol receipt (or a previously persisted sidecar hash) and
        # verify the exact output bytes before marking this job reusable.
        expected_hash = (
            (receipt or {}).get("output_sha256")
            or saved.get("output_sha256")
            or saved.get("final_text_sha256")
        )
        candidate_path = Path(output_path) if output_path else None
        if not expected_hash or not candidate_path or not candidate_path.is_file():
            raise RuntimeError(
                f"Reconciled artifact for job {job_id} is missing its output hash or file."
            )
        actual_hash = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"Reconciled artifact hash mismatch for job {job_id}: "
                f"receipt={expected_hash}, file={actual_hash}"
            )
        saved["artifact_state"] = (
            "RESULT_PATH_CONFIRMED"
            if receipt and receipt.get("verification_source") == "cli_final_text_sha256"
            else "ARTIFACT_READY_CONFIRMED"
        )
        saved["output_sha256"] = actual_hash
    elif receipt and remote_state in {"failed", "interrupted"}:
        saved["artifact_state"] = "ARTIFACT_READY_REMOTE_TERMINAL_FAILURE"
    return saved

def _monitor_worker_jobs(pipeline_run_dirs: Iterable[Path], run_dir: Path, timeout_seconds: int) -> list[dict[str, Any]]:
    from scripts import worker_orchestrator

    jobs = _collect_worker_jobs(pipeline_run_dirs)
    results = []
    terminal_states = {"completed", "failed", "interrupted"}

    for job_id, record in jobs.items():
        receipt_path = Path(record["receipt_path"]) if record.get("receipt_path") else None
        receipt = {}
        if receipt_path and receipt_path.is_file():
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                receipt = {}

        remote_state = str(
            receipt.get("remote_job_state")
            or record.get("remote_job_state")
            or "UNKNOWN"
        )
        terminal_payload = {}
        deadline = time.monotonic() + max(0, timeout_seconds)
        retry_delay = 1.0

        if remote_state not in terminal_states:
            while time.monotonic() < deadline:
                try:
                    remaining = max(0.0, deadline - time.monotonic())
                    info = worker_orchestrator.core.CLIENT.wait_result(
                        job_id=job_id, raw_root=str(ROOT),
                        timeout_seconds=min(5, max(1, int(remaining))),
                        poll_interval=2.0,
                    )
                    remote_state = info.get("state") or info.get("terminal_state") or remote_state
                    if remote_state in terminal_states:
                        for result_attempt in range(3):
                            try:
                                terminal_payload = worker_orchestrator.core.CLIENT.job_result(
                                    job_id=job_id, raw_root=str(ROOT)
                                )
                                break
                            except Exception:
                                if result_attempt == 2:
                                    terminal_payload = {}
                                else:
                                    time.sleep(float(result_attempt + 1))
                        remote_state = (
                            terminal_payload.get("state")
                            or terminal_payload.get("terminal_state")
                            or remote_state
                        )
                        break
                    if remote_state == "outcome_unknown":
                        break
                    retry_delay = 1.0
                    time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                except Exception as exc:
                    remote_state = f"OUTCOME_UNKNOWN: {_redact_text(str(exc))[:300]}"
                    remaining = max(0.0, deadline - time.monotonic())
                    if remaining:
                        time.sleep(min(retry_delay, remaining))
                    retry_delay = min(10.0, retry_delay * 2.0)

        if remote_state in terminal_states and not terminal_payload:
            for result_attempt in range(3):
                try:
                    terminal_payload = worker_orchestrator.core.CLIENT.job_result(
                        job_id=job_id, raw_root=str(ROOT)
                    )
                    break
                except Exception:
                    if result_attempt == 2:
                        terminal_payload = {}
                    else:
                        time.sleep(float(result_attempt + 1))

        usage = terminal_payload.get("usage_so_far", terminal_payload.get("usage", {}))
        if isinstance(usage, dict) and usage:
            append_usage_record(ROOT, {
                "role": record.get("role") or receipt.get("role"),
                "model_id": record.get("model_id") or receipt.get("model_id"),
                "job_id": job_id,
                "session_id": record.get("session_id") or receipt.get("session_id"),
                "state": "remote_job_reconciled",
                "remote_job_state": remote_state,
                "telemetry_source": "autonomous_controller",
                "usage": usage,
            })

        try:
            if remote_state == "completed" and record.get("record_kind") == "cli_job_record":
                # The Controller may have crashed before the role-specific
                # sidecar consumed a completed CLI Job. Recreate the missing
                # artifact receipt from Python's ready marker, or verify a
                # Reviewer result_path directly against the CLI final-text hash.
                if record.get("artifact_path"):
                    from scripts.worker_artifacts import consume_worker_artifact, worker_artifact_paths

                    recovered_receipt = consume_worker_artifact(
                        record["artifact_path"],
                        role=str(record.get("role") or "worker"),
                        model_id=str(record.get("model_id") or ""),
                        input_signature=str(record.get("input_signature") or ""),
                        job_id=job_id,
                        remote_job_state="completed",
                        session_id=record.get("session_id"),
                    )
                    if not recovered_receipt:
                        raise RuntimeError(
                            f"Completed orphan CLI Job {job_id} has no valid staging/ready artifact pair."
                        )
                    receipt = recovered_receipt
                    receipt_path = worker_artifact_paths(record["artifact_path"])["receipt"]
                    record["output_path"] = receipt.get("output_path")
                    record["output_sha256"] = receipt.get("output_sha256")
                elif record.get("result_path"):
                    result_file = Path(record["result_path"])
                    expected_text_hash = record.get("final_text_sha256")
                    if not expected_text_hash or not result_file.is_file():
                        raise RuntimeError(
                            f"Completed orphan Reviewer Job {job_id} has no result file/final-text hash."
                        )
                    actual_text_hash = hashlib.sha256(result_file.read_bytes()).hexdigest()
                    if actual_text_hash != expected_text_hash:
                        raise RuntimeError(
                            f"Orphan Reviewer result hash mismatch for {job_id}: "
                            f"job={expected_text_hash}, file={actual_text_hash}"
                        )
                    receipt = {
                        "artifact_state": "RESULT_PATH_CONFIRMED",
                        "verification_source": "cli_final_text_sha256",
                        "output_path": str(result_file.resolve()),
                        "output_sha256": actual_text_hash,
                    }
                    record["output_path"] = str(result_file.resolve())
                    record["output_sha256"] = actual_text_hash

            if remote_state == "completed":
                expected_hash = (
                    (receipt or {}).get("output_sha256")
                    or record.get("output_sha256")
                    or record.get("final_text_sha256")
                )
                output_value = record.get("output_path") or (receipt or {}).get("output_path")
                output_file = Path(output_value) if output_value else None
                if not expected_hash or not output_file or not output_file.is_file():
                    if record.get("record_kind") == "translation_chunk_manifest":
                        remote_state = "completed_no_artifact"
                    else:
                        raise RuntimeError(
                            f"Completed Worker Job {job_id} has no verifiable artifact file/hash."
                        )
                else:
                    actual_hash = hashlib.sha256(output_file.read_bytes()).hexdigest()
                    if actual_hash != expected_hash:
                        raise RuntimeError(
                            f"Worker artifact hash mismatch for job {job_id}: "
                            f"receipt={expected_hash}, file={actual_hash}"
                        )
            if receipt and receipt_path:
                receipt["remote_job_state"] = remote_state
                receipt["reconciled_at"] = _now()
                if remote_state == "completed":
                    receipt["artifact_state"] = "ARTIFACT_READY_CONFIRMED"
                elif remote_state in {"failed", "interrupted"}:
                    receipt["artifact_state"] = "ARTIFACT_READY_REMOTE_TERMINAL_FAILURE"
                _atomic_json(receipt_path, receipt)

            record_path_value = record.get("record_path")
            if record_path_value and remote_state in (terminal_states | {"completed_no_artifact"}):
                record_path = Path(record_path_value)
                if record.get("record_kind") == "translation_chunk_manifest":
                    payload = json.loads(record_path.read_text(encoding="utf-8"))
                    for chunk in payload.get("chunks", []):
                        if str(chunk.get("job_id") or "") != job_id:
                            continue
                        chunk["remote_job_state"] = remote_state
                        chunk["remote_job_reconciled_at"] = _now()
                        if remote_state in {"failed", "interrupted"}:
                            chunk["state"] = "failed"
                        elif remote_state == "completed_no_artifact":
                            chunk["state"] = "RECOVERY_REQUIRED"
                        elif remote_state == "completed":
                            output_path = Path(record.get("output_path", ""))
                            expected_hash = chunk.get("output_sha256")
                            valid_output = (
                                output_path.is_file() and expected_hash
                                and hashlib.sha256(output_path.read_bytes()).hexdigest() == expected_hash
                            )
                            if valid_output:
                                chunk["state"] = "complete"
                                chunk["artifact_state"] = "ARTIFACT_READY_CONFIRMED"
                        if usage:
                            chunk["usage"] = usage
                    _atomic_json(record_path, payload)
                else:
                    saved = json.loads(record_path.read_text(encoding="utf-8"))
                    saved = _merge_reconciled_job_record(
                        saved, job_id=job_id, remote_state=remote_state,
                        usage=usage if isinstance(usage, dict) else None,
                        receipt=receipt,
                        output_path=record.get("output_path"),
                    )
                    _atomic_json(record_path, saved)
        except Exception as exc:
            remote_state = f"RECONCILE_WRITE_FAILED: {_redact_text(str(exc))[:300]}"

        item = {
            "job_id": job_id,
            "role": record.get("role") or receipt.get("role"),
            "model_id": record.get("model_id") or receipt.get("model_id"),
            "session_id": record.get("session_id") or receipt.get("session_id"),
            "remote_job_state": remote_state,
            "artifact_state": (
                receipt.get("artifact_state") if receipt
                else record.get("artifact_state")
            ),
            "receipt_path": str(receipt_path) if receipt_path else None,
            "record_path": record.get("record_path"),
            "usage": usage,
        }
        results.append(item)
        _append_jsonl(run_dir / "worker_jobs.jsonl", {"timestamp": _now(), **item})
    return results


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def _summarize_worker_usage_and_recovery(
    pipeline_dirs: Iterable[Path],
    jobs: list[dict[str, Any]],
    *,
    created_at: str | None = None,
    finished_at: str | None = None,
    project_root: Path = ROOT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Aggregate Worker model/token usage and auto-recovery telemetry for one controller run."""
    start_ep = _parse_iso_epoch(created_at)
    end_ep = _parse_iso_epoch(finished_at)
    cli_jobs_dir = project_root / "data" / "runtime" / "opencode" / "cli_jobs"
    run_job_ids: set[str] = set()
    for j in jobs:
        if not isinstance(j, dict) or not j.get("job_id"):
            continue
        jid = str(j["job_id"])
        # Filter out stale pending/orphan jobs from other dates/runs when a run window is known.
        if start_ep is not None:
            jf = cli_jobs_dir / jid / "job.json"
            if jf.is_file():
                try:
                    jd = json.loads(jf.read_text(encoding="utf-8"))
                    jep = _parse_iso_epoch(jd.get("started_at") or jd.get("created_at"))
                    if jep is not None and (jep < (start_ep - 2.0) or (end_ep is not None and jep > (end_ep + 5.0))):
                        continue
                except (OSError, json.JSONDecodeError):
                    pass
        run_job_ids.add(jid)
    translation_recoveries = 0
    writer_recoveries = 0
    reviewer_recoveries = 0
    chunk_events: list[dict[str, Any]] = []
    seen_chunks: set[tuple[str, str]] = set()
    seen_translation_dirs: set[Path] = set()

    for p_dir in pipeline_dirs:
        if not p_dir.is_dir():
            continue
        worker_summary_file = p_dir / "worker_summary.json"
        if worker_summary_file.is_file():
            try:
                ws = json.loads(worker_summary_file.read_text(encoding="utf-8"))
                if isinstance(ws, dict):
                    tr = ws.get("translation") or {}
                    if isinstance(tr, dict) and tr.get("job_id"):
                        run_job_ids.add(str(tr["job_id"]))
                    for slot in ws.get("slots") or []:
                        if isinstance(slot, dict):
                            if slot.get("job_id"):
                                run_job_ids.add(str(slot["job_id"]))
                            writer_recoveries += int(slot.get("recovery_count") or 0)
                    rev = ws.get("reviewer") or {}
                    if isinstance(rev, dict):
                        if rev.get("job_id"):
                            run_job_ids.add(str(rev["job_id"]))
                        reviewer_recoveries += int(rev.get("recovery_count") or 0)
            except (OSError, json.JSONDecodeError):
                pass

        for job_sidecar in p_dir.rglob("*.job.json"):
            try:
                rec = json.loads(job_sidecar.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and rec.get("job_id"):
                    run_job_ids.add(str(rec["job_id"]))
            except (OSError, json.JSONDecodeError):
                pass
        for wr_file in p_dir.rglob("*.worker_result.json"):
            try:
                rec = json.loads(wr_file.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and rec.get("job_id"):
                    run_job_ids.add(str(rec["job_id"]))
            except (OSError, json.JSONDecodeError):
                pass
        for manifest_file in p_dir.rglob("*.manifest.json"):
            try:
                rec = json.loads(manifest_file.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and rec.get("job_id"):
                    run_job_ids.add(str(rec["job_id"]))
            except (OSError, json.JSONDecodeError):
                pass

        source_context = p_dir / "source_context.json"
        if source_context.is_file():
            try:
                ctx = json.loads(source_context.read_text(encoding="utf-8"))
                paper_dir_val = ctx.get("paper_dir")
                paper_dir = Path(paper_dir_val) if paper_dir_val else None
                if paper_dir is not None and not paper_dir.is_absolute():
                    paper_dir = project_root / paper_dir
                if paper_dir is not None:
                    t_dir = (paper_dir / "translation").resolve()
                    if t_dir.is_dir() and t_dir not in seen_translation_dirs:
                        seen_translation_dirs.add(t_dir)
                        rev_job_file = t_dir / "translation_review_job.json"
                        if rev_job_file.is_file():
                            try:
                                rj = json.loads(rev_job_file.read_text(encoding="utf-8"))
                                if isinstance(rj, dict) and rj.get("job_id"):
                                    run_job_ids.add(str(rj["job_id"]))
                            except (OSError, json.JSONDecodeError):
                                pass
                        for tr_extra in list(t_dir.rglob("*.worker_result.json")) + list(t_dir.rglob("*.job.json")):
                            try:
                                tr_rec = json.loads(tr_extra.read_text(encoding="utf-8"))
                                if isinstance(tr_rec, dict) and tr_rec.get("job_id"):
                                    run_job_ids.add(str(tr_rec["job_id"]))
                            except (OSError, json.JSONDecodeError):
                                pass
                        for sp_path in list(t_dir.rglob("subchunks_progress.json")) + list(t_dir.rglob("*.progress.json")):
                            try:
                                sp_data = json.loads(sp_path.read_text(encoding="utf-8"))
                            except (OSError, json.JSONDecodeError):
                                continue
                            if not isinstance(sp_data, dict):
                                continue
                            items = sp_data.get("subchunks") if isinstance(sp_data.get("subchunks"), list) else [sp_data]
                            for sc in items:
                                if not isinstance(sc, dict):
                                    continue
                                if sc.get("job_id"):
                                    run_job_ids.add(str(sc["job_id"]))
                                for att in sc.get("attempts_history") or []:
                                    if isinstance(att, dict) and att.get("job_id"):
                                        run_job_ids.add(str(att["job_id"]))
                        for cm_path in t_dir.rglob("chunks_manifest.json"):
                            try:
                                cm = json.loads(cm_path.read_text(encoding="utf-8"))
                            except (OSError, json.JSONDecodeError):
                                continue
                            asset_name = str(cm.get("asset_name") or cm_path.parent.name)
                            for ch in cm.get("chunks", []):
                                if not isinstance(ch, dict):
                                    continue
                                if ch.get("job_id"):
                                    run_job_ids.add(str(ch["job_id"]))
                                attempts_hist = ch.get("attempts_history") or []
                                for att in attempts_hist:
                                    if isinstance(att, dict) and att.get("job_id"):
                                        run_job_ids.add(str(att["job_id"]))
                                ch_id = str(ch.get("chunk_id") or "")
                                key = (asset_name, ch_id)
                                rec_cnt = int(ch.get("recovery_count") or 0)
                                if ch_id and key not in seen_chunks:
                                    seen_chunks.add(key)
                                    translation_recoveries += rec_cnt
                                    if rec_cnt > 0 or ch.get("state") == "failed":
                                        chunk_events.append({
                                            "asset_name": asset_name,
                                            "chunk_id": ch_id,
                                            "state": ch.get("state"),
                                            "model_id": ch.get("model_id"),
                                            "recovery_count": rec_cnt,
                                            "repair_count": int(ch.get("repair_count") or 0),
                                            "diagnostic_dir": ch.get("diagnostic_dir"),
                                            "attempts": [
                                                {
                                                    "model_id": a.get("model_id"),
                                                    "attempt_kind": a.get("attempt_kind"),
                                                    "remote_state": a.get("remote_state"),
                                                    "reason_code": a.get("reason_code"),
                                                    "next_action": a.get("next_action"),
                                                }
                                                for a in attempts_hist if isinstance(a, dict)
                                            ],
                                        })
            except (OSError, json.JSONDecodeError):
                pass

    usage_ledger = project_root / "data" / "runtime" / "opencode" / "model_usage.jsonl"
    resolved_scope_dirs = [p.resolve() for p in list(pipeline_dirs) + list(seen_translation_dirs) if p.is_dir()]
    if cli_jobs_dir.is_dir():
        for jdir in cli_jobs_dir.iterdir():
            jfile = jdir / "job.json"
            if not jfile.is_file():
                continue
            try:
                jrec = json.loads(jfile.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(jrec, dict) or not jrec.get("job_id"):
                continue
            jid = str(jrec["job_id"])
            if jid in run_job_ids:
                continue
            jep = _parse_iso_epoch(jrec.get("started_at") or jrec.get("created_at"))
            in_win = (
                start_ep is not None
                and jep is not None
                and jep >= (start_ep - 2.0)
                and (end_ep is None or jep <= (end_ep + 5.0))
            )
            owned_by_scope = False
            for path_key in ("artifact_path", "result_path"):
                pv = jrec.get(path_key)
                if pv:
                    try:
                        rp = Path(pv).resolve()
                        if any(rp.is_relative_to(sd) for sd in resolved_scope_dirs):
                            owned_by_scope = True
                            break
                    except OSError:
                        pass
            if in_win or owned_by_scope:
                run_job_ids.add(jid)
    by_role_model: dict[tuple[str, str], dict[str, Any]] = {}
    total_calls = 0
    completed_calls = 0
    failed_or_recovered_calls = 0
    known_usage_calls = 0
    unknown_usage_calls = 0
    total_input = 0
    total_output = 0
    total_reasoning = 0
    total_cache_read = 0
    total_cache_write = 0
    total_cost = 0.0
    completed_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    unconfirmed_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }

    def _is_completed_rec(rec: dict[str, Any]) -> bool:
        st = str(rec.get("state") or "")
        rst = str(rec.get("remote_job_state") or "")
        return st in {"completed", "translation_pass"} or (
            st == "remote_job_reconciled" and rst == "completed"
        )

    def _has_known_usage(usage_obj: Any) -> bool:
        if not isinstance(usage_obj, dict) or not usage_obj:
            return False
        return any(
            k in usage_obj
            for k in (
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
            )
        )

    matched_records: list[dict[str, Any]] = []
    if usage_ledger.is_file():
        try:
            lines = usage_ledger.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            jid = str(rec.get("job_id") or "")
            ts_ep = _parse_iso_epoch(rec.get("timestamp"))
            in_window = (
                start_ep is not None
                and ts_ep is not None
                and ts_ep >= (start_ep - 2.0)
                and (end_ep is None or ts_ep <= (end_ep + 5.0))
            )
            matched = (jid and jid in run_job_ids) or (not jid and in_window) or (not run_job_ids and in_window)
            if matched:
                matched_records.append(rec)

    for jid in sorted(run_job_ids):
        job_file = cli_jobs_dir / jid / "job.json"
        if job_file.is_file():
            try:
                jrec = json.loads(job_file.read_text(encoding="utf-8"))
                if isinstance(jrec, dict):
                    matched_records.append(jrec)
            except (OSError, json.JSONDecodeError):
                pass

    for t_dir in sorted(seen_translation_dirs):
        for vr_path in t_dir.rglob("*.vision_recovery.json"):
            try:
                vr = json.loads(vr_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(vr, dict) or not isinstance(vr.get("usage"), dict):
                continue
            called_ep = _parse_iso_epoch(vr.get("called_at"))
            if start_ep is not None and called_ep is not None:
                if called_ep < (start_ep - 2.0) or (end_ep is not None and called_ep > (end_ep + 5.0)):
                    continue
            raw_u = vr["usage"]
            cache_u = raw_u.get("cache") if isinstance(raw_u.get("cache"), dict) else {}
            norm_usage: dict[str, Any] = {}
            if "input" in raw_u:
                norm_usage["input_tokens"] = int(raw_u.get("input") or 0)
            if "output" in raw_u:
                norm_usage["output_tokens"] = int(raw_u.get("output") or 0)
            if "reasoning" in raw_u:
                norm_usage["reasoning_tokens"] = int(raw_u.get("reasoning") or 0)
            if "read" in cache_u:
                norm_usage["cache_read_tokens"] = int(cache_u.get("read") or 0)
            if "write" in cache_u:
                norm_usage["cache_write_tokens"] = int(cache_u.get("write") or 0)
            synth_jid = f"vision:{vr.get('sub_id') or vr_path.stem}:{vr.get('called_at') or ''}"
            matched_records.append({
                "job_id": synth_jid,
                "role": "translator",
                "model_id": vr.get("model_id") or "unknown",
                "state": "completed",
                "duration_seconds": float(vr.get("elapsed_s") or 0.0),
                "usage": norm_usage,
            })

    if matched_records:
        deduped_by_jid: dict[str, dict[str, Any]] = {}
        no_jid_records: list[dict[str, Any]] = []
        for rec in matched_records:
            jid = str(rec.get("job_id") or "")
            if not jid:
                no_jid_records.append(rec)
                continue
            existing = deduped_by_jid.get(jid)
            if existing is None:
                deduped_by_jid[jid] = dict(rec)
                continue
            merged = dict(existing)
            # Prefer completed state if either record is completed
            if _is_completed_rec(rec) and not _is_completed_rec(existing):
                merged["state"] = rec.get("state")
                if rec.get("remote_job_state"):
                    merged["remote_job_state"] = rec.get("remote_job_state")
            # Prefer reliable non-empty usage (session_export > any non-empty > empty)
            ex_usage = existing.get("usage")
            new_usage = rec.get("usage")
            if _has_known_usage(new_usage):
                if not _has_known_usage(ex_usage) or (
                    isinstance(new_usage, dict)
                    and new_usage.get("usage_source") == "session_export"
                    and (not isinstance(ex_usage, dict) or ex_usage.get("usage_source") != "session_export")
                ):
                    merged["usage"] = new_usage
            for k in ("role", "model_id", "duration_seconds", "estimated_cost_usd"):
                if not merged.get(k) and rec.get(k):
                    merged[k] = rec.get(k)
            deduped_by_jid[jid] = merged
        matched_records = list(deduped_by_jid.values()) + no_jid_records

        for rec in matched_records:
            total_calls += 1
            role = str(rec.get("role") or "unknown")
            model_id = str(rec.get("model_id") or "unknown")
            is_comp = _is_completed_rec(rec)
            if is_comp:
                completed_calls += 1
            else:
                failed_or_recovered_calls += 1
            usage_obj = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
            known = _has_known_usage(usage_obj)
            if known:
                known_usage_calls += 1
            else:
                unknown_usage_calls += 1
            in_tok = int(usage_obj.get("input_tokens") or 0) if known else 0
            out_tok = int(usage_obj.get("output_tokens") or 0) if known else 0
            reas_tok = int(usage_obj.get("reasoning_tokens") or 0) if known else 0
            cache_tok = int(usage_obj.get("cache_read_tokens") or 0) if known else 0
            cache_write_tok = int(usage_obj.get("cache_write_tokens") or 0) if known else 0
            cost_val = float(usage_obj.get("cost_usd") or rec.get("estimated_cost_usd") or 0.0) if known else 0.0
            dur_val = float(rec.get("duration_seconds") or 0.0)

            total_input += in_tok
            total_output += out_tok
            total_reasoning += reas_tok
            total_cache_read += cache_tok
            total_cache_write += cache_write_tok
            total_cost += cost_val

            if known:
                target_bucket = completed_usage if is_comp else unconfirmed_usage
                target_bucket["input_tokens"] += in_tok
                target_bucket["output_tokens"] += out_tok
                target_bucket["reasoning_tokens"] += reas_tok
                target_bucket["cache_read_tokens"] += cache_tok
                target_bucket["cache_write_tokens"] += cache_write_tok

            bucket = by_role_model.setdefault((role, model_id), {
                "role": role,
                "model_id": model_id,
                "calls": 0,
                "completed": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "duration_seconds": 0.0,
                "estimated_cost_usd": 0.0,
            })
            bucket["calls"] += 1
            if is_comp:
                bucket["completed"] += 1
            bucket["input_tokens"] += in_tok
            bucket["output_tokens"] += out_tok
            bucket["reasoning_tokens"] += reas_tok
            bucket["cache_read_tokens"] += cache_tok
            bucket["cache_write_tokens"] += cache_write_tok
            bucket["duration_seconds"] = round(bucket["duration_seconds"] + dur_val, 3)
            bucket["estimated_cost_usd"] = round(bucket["estimated_cost_usd"] + cost_val, 6)

    usage_summary = {
        "total_calls": total_calls,
        "completed_calls": completed_calls,
        "failed_or_recovered_calls": failed_or_recovered_calls,
        "known_usage_calls": known_usage_calls,
        "unknown_usage_calls": unknown_usage_calls,
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_reasoning_tokens": total_reasoning,
        "total_cache_read_tokens": total_cache_read,
        "total_cache_write_tokens": total_cache_write,
        "completed_usage": completed_usage,
        "unconfirmed_usage": unconfirmed_usage,
        "total_estimated_cost_usd": round(total_cost, 6),
        "by_role_model": sorted(by_role_model.values(), key=lambda x: (x["role"], x["model_id"])),
    }
    recovery_summary = {
        "total_recoveries": translation_recoveries + writer_recoveries + reviewer_recoveries,
        "translation_recoveries": translation_recoveries,
        "writer_recoveries": writer_recoveries,
        "reviewer_recoveries": reviewer_recoveries,
        "chunk_events": chunk_events,
    }
    return usage_summary, recovery_summary


STAGE_DISPLAY_NAMES = {
    "SOURCE_ACQUISITION": "阶段 3/8：文章任务生成",
    "PDF_EXTRACTION": "阶段 4/8：PDF 和图片素材处理",
    "ASSET_GENERATION_UPLOAD": "阶段 5/8：素材上传",
    "WRITER_AND_REVIEW": "阶段 6/8：文章审核与排版",
    "ARTICLE_ASSEMBLY": "阶段 6/8：文章审核与排版",
    "DEDUPE_AND_PREFLIGHT": "阶段 6/8：文章审核与排版",
    "DRAFT_DELIVERY": "阶段 7/8：微信草稿创建 / 阶段 8/8：草稿箱回读验证",
}


def _infer_preflight_failed_stage(exc: Exception) -> str:
    msg = str(exc)
    if any(marker in msg for marker in ("WeChat session preflight failed", "SESSION_", "ACCOUNT_IDENTITY_", "API preflight failed")):
        return "阶段 2/8：账号会话检查"
    return "阶段 1/8：环境检查"


def _resolve_failed_stage(pipeline_dir: Path) -> str:
    state_path = pipeline_dir / "run_state.json"
    if not state_path.is_file():
        return "阶段 3/8：文章任务生成"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "未知阶段"
    stages = state.get("stages", {}) if isinstance(state.get("stages"), dict) else {}
    current = state.get("current_stage")
    if current and current in STAGE_DISPLAY_NAMES:
        return STAGE_DISPLAY_NAMES[current]
    for stage_key, info in reversed(list(stages.items())):
        if isinstance(info, dict) and info.get("status") in {"FAILED", "INTERRUPTED", "RUNNING"}:
            return STAGE_DISPLAY_NAMES.get(stage_key, stage_key)
    return "未知阶段"


def _account_result_status(result: dict[str, Any]) -> str:
    """Distinguish a saved draft awaiting collection from an unknown create outcome."""
    if result.get("appmsgid") and result.get("collection_state") == "DRAFT_SELECTION_VERIFIED":
        return "COMPLETED"
    if result.get("appmsgid") and (
        result.get("collection_state") == "COLLECTION_SKIPPED"
        or result.get("delivery_state") == "DRAFT_CREATED_COLLECTION_SKIPPED"
    ):
        return "COMPLETED"
    if (
        result.get("appmsgid")
        and result.get("delivery_state") == "DRAFT_CREATED_COLLECTION_PENDING"
    ):
        return "COLLECTION_PENDING"
    return "RECOVERY_REQUIRED"


def _resolve_authoritative_appmsgid(
    account_key: str,
    account_state: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Resolve appmsgid from manifest account_state and DraftDeliveryLedger, blocking on conflict."""
    manifest_appmsgid = str((account_state.get("result") or {}).get("appmsgid") or "").strip() or None
    ledger_record: dict[str, Any] | None = None
    ledger_appmsgid: str | None = None
    try:
        from scripts.multi_draft_builder import DraftDeliveryLedger
        ledger = DraftDeliveryLedger()
        data = read_json(ledger.path) if ledger.path.is_file() else {}
        deliveries = data.get("deliveries") if isinstance(data, dict) else {}
        if isinstance(deliveries, dict):
            for key, rec in deliveries.items():
                if not isinstance(rec, dict):
                    continue
                if str(key).startswith(f"{account_key}:") and rec.get("appmsgid"):
                    ledger_record = rec
                    ledger_appmsgid = str(rec.get("appmsgid")).strip()
    except Exception:
        pass

    if manifest_appmsgid and ledger_appmsgid and manifest_appmsgid != ledger_appmsgid:
        return None, ledger_record, (
            f"APPMSGID_CONFLICT: manifest has {manifest_appmsgid} but delivery_ledger has {ledger_appmsgid}"
        )
    resolved = manifest_appmsgid or ledger_appmsgid
    return resolved, ledger_record, None


def _recover_existing_draft_collections(
    *,
    account_key: str,
    label: str,
    appmsgid: str,
    ledger_record: dict[str, Any] | None,
) -> dict[str, Any]:
    """Narrow collection-recovery-only path: never runs upstream stages or creates new drafts."""
    from playwright.sync_api import sync_playwright
    from scripts.multi_draft_builder import DraftDeliveryLedger, _open_authenticated_context
    from scripts.native_collection_assigner import assign_native_collections_on_page

    accounts_cfg = read_json(ROOT / "config" / "accounts.json")
    accounts = accounts_cfg.get("accounts", accounts_cfg)
    account = accounts[account_key]
    profile = Path(str(account.get("profile_dir") or ""))
    if not profile.is_absolute():
        profile = ROOT / profile

    targets = (ledger_record or {}).get("collection_targets") or []
    with sync_playwright() as pw:
        context, page, token = _open_authenticated_context(pw, profile, account_key, label)
        try:
            res = assign_native_collections_on_page(
                page,
                account_key=account_key,
                account_display_name=label,
                appmsgid=str(appmsgid),
                token=token,
                targets=targets,
            )
        finally:
            try:
                context.close()
            except Exception:
                pass

    verified = bool(res.get("verified"))
    collection_state = "DRAFT_SELECTION_VERIFIED" if verified else "NATIVE_ASSIGNMENT_PENDING"
    if ledger_record and ledger_record.get("key"):
        DraftDeliveryLedger().transition(
            str(ledger_record["key"]),
            "COLLECTION_VERIFIED" if verified else "COLLECTION_PENDING",
            delivery_state="DRAFT_CREATED" if verified else "DRAFT_CREATED_COLLECTION_PENDING",
            collection_state=collection_state,
            collection_error=res.get("error"),
        )
    return {
        "success": verified,
        "appmsgid": str(appmsgid),
        "articles_count": int((ledger_record or {}).get("articles_count") or 4),
        "titles": (ledger_record or {}).get("titles") or [],
        "delivery_state": "DRAFT_CREATED" if verified else "DRAFT_CREATED_COLLECTION_PENDING",
        "collection_state": collection_state,
        "collection_targets": targets,
        "collection_error": res.get("error"),
        "draft_readback_verification": {"verified": verified},
        "recovery_required": not verified,
    }


def run_controller(
    resume_dir: Path | None = None,
    reconcile_seconds: int = 45,
    skip_collections: bool = False,
    use_api_draft: bool = False,
    collection_recovery_only: bool = False,
    target_accounts: list[str] | None = None,
) -> int:
    root = _controller_root()
    root.mkdir(parents=True, exist_ok=True)
    created_new_run = False
    if resume_dir:
        run_dir = resume_dir.resolve()
        manifest_path = run_dir / "controller_manifest.json"
        if not manifest_path.is_file():
            raise RuntimeError(f"Controller manifest not found: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
            from scripts.parallel_runtime import load_parallel_identity
            parallel_identity = load_parallel_identity(ROOT)
            if parallel_identity is None:
                raise RuntimeError("Parallel instance identity is unavailable during resume.")
            if (
                manifest.get("account_key") != parallel_identity.account_key
                or manifest.get("instance_id") != parallel_identity.instance_id
                or manifest.get("runtime_root") != str(parallel_identity.instance_root)
                or manifest.get("target_accounts") != [parallel_identity.account_key]
            ):
                raise RuntimeError("Resume target account/instance/controller identity does not match this runtime.")
        manifest.pop("failed_stage", None)
        manifest.pop("preflight_error", None)
        manifest["status"] = "RECOVERING"
        _atomic_json(manifest_path, manifest)
        effective_targets = target_accounts if target_accounts is not None else manifest.get("target_accounts")
        ordered_accounts, _ = _resolve_account_scope(effective_targets)
    else:
        ordered_accounts, _ = _resolve_account_scope(target_accounts)
        run_dir, manifest = _new_controller(root, target_accounts=ordered_accounts)
        manifest["skip_collections"] = bool(skip_collections)
        manifest["use_api_draft"] = bool(use_api_draft)
        if collection_recovery_only:
            manifest["collection_recovery_only"] = True
        _atomic_json(run_dir / "controller_manifest.json", manifest)
        created_new_run = True

    global_lease = None
    lock_paths: list[Path] = []
    try:
        # Keep the existing local guard and add a cross-instance account lease.
        lock_paths = _acquire_account_locks(root, ordered_accounts)
        if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
            if len(ordered_accounts) != 1:
                raise RuntimeError("Parallel runtime instances must execute exactly one account.")
            from scripts.parallel_runtime import acquire_controller_lease
            global_lease = acquire_controller_lease(
                ROOT,
                ordered_accounts[0],
                controller_run_id=str(manifest.get("controller_run_id") or ""),
                pipeline_run_id=str(
                    (manifest.get("accounts") or {}).get(ordered_accounts[0], {}).get("pipeline_run_id") or ""
                ),
            )
    except Exception:
        if global_lease is not None:
            from scripts.parallel_runtime import release_controller_lease
            release_controller_lease(global_lease)
        if lock_paths:
            _release_locks(lock_paths)
        if created_new_run:
            manifest["status"] = "ABORTED_CONCURRENT_START"
            manifest["finished_at"] = _now()
            _atomic_json(run_dir / "controller_manifest.json", manifest)
        raise
    try:
        _event(run_dir, manifest, "CONTROLLER_STARTED", {
            "controller_run_id": manifest.get("controller_run_id"),
            "controller_scope": manifest.get("controller_scope", "all"),
            "target_accounts": ordered_accounts,
            "recovery": manifest.get("status") == "RECOVERING",
        })
        try:
            print("[阶段 1/8] 环境检查 & [阶段 2/8] 账号会话检查：正在执行...")
            preflight = _preflight(
                skip_collections=bool(manifest.get("skip_collections", False)),
                use_api_draft=bool(manifest.get("use_api_draft", False)),
                target_accounts=ordered_accounts,
            )
            print("[阶段 1/8] 环境检查 -> 成功")
            print(f"[阶段 2/8] 账号会话检查 -> 成功 | 会话状态: {preflight.get('wechat_sessions')}")
            model_order = preflight.get("model_order") or {}
            if isinstance(model_order, dict) and model_order:
                print(
                    "[模型路由] 已授权免费模型: "
                    + " | ".join(
                        f"{role}={','.join(model_order.get(role) or []) or 'none'}"
                        for role in ("translator", "writer", "reviewer")
                    )
                )
        except Exception as exc:
            failed_stage = _infer_preflight_failed_stage(exc)
            manifest["status"] = "FAILED_PREFLIGHT"
            manifest["failed_stage"] = failed_stage
            manifest["preflight_error"] = _redact_text(f"{type(exc).__name__}: {exc}")
            manifest["finished_at"] = _now()
            _atomic_json(run_dir / "controller_manifest.json", manifest)
            _event(run_dir, manifest, "PREFLIGHT_FAILED", {"failed_stage": failed_stage, "error": manifest["preflight_error"]})
            print(f"[{failed_stage}] -> 失败: {manifest['preflight_error']}", file=sys.stderr)
            raise
        _atomic_json(run_dir / "preflight.json", _safe_payload(preflight))
        manifest["preflight"] = _safe_payload(preflight)
        manifest["status"] = "RUNNING"
        _event(run_dir, manifest, "PREFLIGHT_PASSED", preflight)

        pipeline_dirs = []
        failures = []
        selected_accounts = [
            (k, lbl) for k, lbl in ACCOUNTS
            if k in ordered_accounts
        ]
        succeeded_accounts = sum(
            1 for k, _ in selected_accounts if manifest["accounts"].get(k, {}).get("status") == "COMPLETED"
        )
        failed_accounts = 0
        for acc_index, (account_key, label) in enumerate(selected_accounts, start=1):
            account_state = manifest["accounts"][account_key]
            existing_collection_state = (account_state.get("result") or {}).get("collection_state")
            if account_state.get("status") == "COMPLETED" or existing_collection_state == "DRAFT_SELECTION_VERIFIED":
                print(f"[进度] 账号 {acc_index}/{len(ACCOUNTS)}: {account_key} ({label}) 已完成，跳过重复执行 | 当前成功={succeeded_accounts}, 失败={failed_accounts}")
                pipeline_dirs.append(_pipeline_run_dir(account_key, account_state["pipeline_run_id"]))
                continue

            acct_preflight = (preflight.get("accounts") or {}).get(account_key) or {}
            preflight_ok = bool(acct_preflight.get("preflight_ok", False))
            preflight_status = str(acct_preflight.get("preflight_status") or "SESSION_PREFLIGHT_FAILED")
            preflight_error = acct_preflight.get("preflight_error")
            account_state["preflight_ok"] = preflight_ok
            account_state["preflight_status"] = preflight_status
            if not preflight_ok:
                reason = str(preflight_error or f"Account preflight failed: {preflight_status}")
                account_state["status"] = "PREFLIGHT_FAILED"
                account_state["skip_reason"] = reason
                account_state["error"] = reason
                account_state["finished_at"] = _now()
                failures.append(account_key)
                failed_accounts += 1
                account_dir = run_dir / account_key
                account_dir.mkdir(parents=True, exist_ok=True)
                _atomic_json(account_dir / "account_state.json", account_state)
                _atomic_json(run_dir / "controller_manifest.json", manifest)
                _event(run_dir, manifest, "ACCOUNT_PREFLIGHT_FAILED", {
                    "account": account_key,
                    "preflight_status": preflight_status,
                    "skip_reason": reason,
                })
                print(f"[进度] 账号 {acc_index}/{len(ACCOUNTS)}: {account_key} ({label}) Preflight 失败，隔离跳过: {preflight_status}")
                continue

            if collection_recovery_only or manifest.get("collection_recovery_only"):
                existing_appmsgid, ledger_record, conflict_err = _resolve_authoritative_appmsgid(account_key, account_state)
                if conflict_err or not existing_appmsgid:
                    skip_code = "APPMSGID_CONFLICT" if conflict_err else "NO_EXISTING_APPMSGID_FOR_RECOVERY"
                    reason = conflict_err or "Collection-recovery-only mode requires an existing appmsgid; refusing to create a new draft."
                    account_state["status"] = "RECOVERY_REQUIRED"
                    account_state["skip_reason"] = skip_code
                    account_state["error"] = reason
                    account_state["finished_at"] = _now()
                    failures.append(account_key)
                    failed_accounts += 1
                    account_dir = run_dir / account_key
                    account_dir.mkdir(parents=True, exist_ok=True)
                    _atomic_json(account_dir / "account_state.json", account_state)
                    _atomic_json(run_dir / "controller_manifest.json", manifest)
                    _event(run_dir, manifest, "ACCOUNT_RECOVERY_BLOCKED", {
                        "account": account_key,
                        "skip_reason": skip_code,
                        "error": reason,
                    })
                    print(f"[进度] 账号 {acc_index}/{len(selected_accounts)}: {account_key} ({label}) 恢复边界阻断: {skip_code}")
                    continue
            if acc_index > 1:
                try:
                    account_pace = float(os.environ.get("WECHAT_ACCOUNT_PACE_SECONDS", "5.0"))
                except ValueError:
                    account_pace = 5.0
                if account_pace > 0:
                    print(f"[节流控制] 账号切换冷却 {account_pace:.1f}s，避免连续高吞吐请求...")
                    time.sleep(account_pace)
            print(f"\n[进度] 开始处理账号 {acc_index}/{len(ACCOUNTS)}: {account_key} ({label}) | 预计文章数: 4 篇 | 当前成功={succeeded_accounts}, 失败={failed_accounts}")
            pipeline_id = account_state["pipeline_run_id"]
            if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
                os.environ["WECHAT_PARALLEL_CONTROLLER_RUN_ID"] = str(manifest.get("controller_run_id") or "")
                os.environ["WECHAT_PARALLEL_PIPELINE_RUN_ID"] = str(pipeline_id)
            pipeline_dir = _pipeline_run_dir(account_key, pipeline_id)
            pipeline_dirs.append(pipeline_dir)
            account_dir = run_dir / account_key
            (account_dir / "checkpoints").mkdir(parents=True, exist_ok=True)
            account_state["status"] = "RUNNING"
            account_state["started_at"] = account_state.get("started_at") or _now()
            _atomic_json(account_dir / "account_state.json", account_state)
            _atomic_json(run_dir / "controller_manifest.json", manifest)
            _event(run_dir, manifest, "ACCOUNT_STARTED", {
                "account": account_key, "pipeline_run_id": pipeline_id,
                "pipeline_run_dir": str(pipeline_dir),
            })

            if not (pipeline_dir / "run_manifest.json").is_file():
                pipeline_dir.parent.mkdir(parents=True, exist_ok=True)
                PipelineRunStore(
                    pipeline_dir, account_key, create=True,
                    metadata={
                        "controller_run_id": manifest["controller_run_id"],
                        # Preserve the original pipeline date across midnight/restart recovery.
                        "run_date": (
                            f"{pipeline_id[:4]}-{pipeline_id[4:6]}-{pipeline_id[6:8]}"
                        ),
                        "date_compact": pipeline_id[:8],
                        "use_workers": True,
                        "force_fresh_harvest": False,
                        "update_appmsgid": None,
                    },
                )

            stdout_path = account_dir / "stdout.log"
            stderr_path = account_dir / "stderr.log"
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if collection_recovery_only or manifest.get("collection_recovery_only"):
                    result = _recover_existing_draft_collections(
                        account_key=account_key,
                        label=label,
                        appmsgid=existing_appmsgid,
                        ledger_record=ledger_record,
                    )
                else:
                    from scripts.run_daily_draft import run_daily_pipeline
                    with stdout_path.open("a", encoding="utf-8", newline="\n") as out_file, \
                         stderr_path.open("a", encoding="utf-8", newline="\n") as err_file:
                        with contextlib.redirect_stdout(_Tee(sys.__stdout__, out_file)), \
                             contextlib.redirect_stderr(_Tee(sys.__stderr__, err_file)):
                            result = run_daily_pipeline(
                                account_name=account_key,
                                use_workers=True,
                                update_appmsgid=None,
                                resume_run=pipeline_id,
                                skip_collections=bool(manifest.get("skip_collections", False)),
                                use_api_draft=bool(manifest.get("use_api_draft", False)),
                                allow_draft_update=False,
                            )
                if not isinstance(result, dict):
                    raise RuntimeError("Daily pipeline returned no structured result.")
                _atomic_json(account_dir / "delivery_result.json", _safe_payload(result))
                _atomic_json(account_dir / "collection_result.json", _safe_payload({
                    "collection_state": result.get("collection_state"),
                    "collection_targets": result.get("collection_targets"),
                    "collection_error": result.get("collection_error"),
                }))
                readback_obj = result.get("draft_readback_verification") or result.get("api_readback_verification") or {}
                titles_list = result.get("titles") or readback_obj.get("expected_titles") or []
                account_state["result"] = _safe_payload({
                    "success": result.get("success"),
                    "appmsgid": result.get("appmsgid"),
                    "articles_count": result.get("articles_count", len(titles_list) or 4),
                    "titles": titles_list,
                    "delivery_state": result.get("delivery_state"),
                    "collection_state": result.get("collection_state"),
                    "draft_readback_verified": bool(readback_obj.get("verified")),
                    "matched_title_count": readback_obj.get("matched_title_count"),
                    "screenshot": result.get("screenshot"),
                    "recovery_required": result.get("recovery_required", False),
                })
                result_status = _account_result_status(result)
                if result_status == "COMPLETED":
                    account_state["status"] = "COMPLETED"
                    account_state.pop("failed_stage", None)
                    account_state["error"] = None
                    account_state.pop("collection_error", None)
                    account_state["recovery_required"] = False
                    succeeded_accounts += 1
                    _event(run_dir, manifest, "ACCOUNT_COMPLETED", {
                        "account": account_key, "result": account_state["result"],
                    })
                elif result_status == "COLLECTION_PENDING":
                    # Resume only this known saved draft; never create a replacement draft.
                    account_state["status"] = "COLLECTION_PENDING"
                    account_state["failed_stage"] = "阶段 7/8：微信草稿创建（原生合集待配置）"
                    account_state["error"] = None
                    account_state["recovery_required"] = False
                    account_state["collection_error"] = _redact_text(
                        str(result.get("collection_error") or "Collection selection not verified.")
                    )
                    failures.append(account_key)
                    failed_accounts += 1
                    _event(run_dir, manifest, "ACCOUNT_COLLECTION_PENDING", {
                        "account": account_key,
                        "collection_state": result.get("collection_state"),
                        "appmsgid": result.get("appmsgid"),
                    })
                else:
                    # Unknown/rejected outcomes require reconciliation, not a collection retry.
                    account_state["status"] = "RECOVERY_REQUIRED"
                    account_state["failed_stage"] = _resolve_failed_stage(pipeline_dir)
                    account_state["error"] = _redact_text(
                        str(result.get("error") or (
                            "Draft creation outcome is not confirmed; inspect the delivery ledger "
                            "and draft box before any retry."
                        ))
                    )
                    failures.append(account_key)
                    failed_accounts += 1
                    _event(run_dir, manifest, "ACCOUNT_RECOVERY_REQUIRED", {
                        "account": account_key,
                        "delivery_state": result.get("delivery_state"),
                        "collection_state": result.get("collection_state"),
                        "appmsgid": result.get("appmsgid"),
                    })
                account_state["finished_at"] = _now()
            except Exception as exc:
                error = _redact_text(f"{type(exc).__name__}: {exc}")
                failed_stage = _resolve_failed_stage(pipeline_dir)
                account_state["status"] = "RECOVERY_REQUIRED"
                account_state["failed_stage"] = failed_stage
                account_state["error"] = error
                account_state["finished_at"] = _now()
                failures.append(account_key)
                failed_accounts += 1
                _event(run_dir, manifest, "ACCOUNT_FAILED", {"account": account_key, "failed_stage": failed_stage, "error": error})
            print(
                f"[进度] 账号 {account_key} ({label}) 处理结束: 状态={account_state['status']} | "
                f"AppMsgId={(account_state.get('result') or {}).get('appmsgid') or '无'} | "
                f"当前累计: 成功={succeeded_accounts}, 失败={failed_accounts}"
            )
            _atomic_json(account_dir / "account_state.json", account_state)
            _atomic_json(run_dir / "controller_manifest.json", manifest)

        jobs = _monitor_worker_jobs(pipeline_dirs, run_dir, reconcile_seconds)
        manifest["worker_jobs"] = jobs
        unresolved = [job for job in jobs if job.get("remote_job_state") not in {"completed", "failed", "interrupted"}]
        pending_accounts = [
            key for key, value in manifest["accounts"].items()
            if key in ordered_accounts and value.get("status") != "COMPLETED"
        ]
        active_nonterminal_states = {"running", "queued", "starting", "pending"}
        blocking_unresolved = [
            job for job in unresolved
            if failures or pending_accounts or str(job.get("remote_job_state") or "").strip().lower() in active_nonterminal_states
        ]
        manifest["status"] = (
            "NEEDS_RECOVERY" if failures or pending_accounts or blocking_unresolved
            else "COMPLETED"
        )
        manifest["finished_at"] = _now()
        manifest["final_report_path"] = str(run_dir / "final_report.json")
        worker_usage_summary, recovery_summary = _summarize_worker_usage_and_recovery(
            pipeline_dirs,
            jobs,
            created_at=manifest.get("created_at"),
            finished_at=manifest.get("finished_at"),
            project_root=ROOT,
        )
        manifest["worker_usage_summary"] = worker_usage_summary
        manifest["recovery_summary"] = recovery_summary
        report = {
            "controller_run_id": manifest["controller_run_id"],
            "status": manifest["status"],
            "skip_collections": bool(manifest.get("skip_collections", False)),
            "succeeded_account_count": succeeded_accounts,
            "failed_account_count": failed_accounts,
            "accounts": {
                key: {
                    "label": value.get("label"),
                    "status": value.get("status"),
                    "pipeline_run_id": value.get("pipeline_run_id"),
                    "failed_stage": value.get("failed_stage"),
                    "result": value.get("result"),
                    "error": value.get("error"),
                }
                for key, value in manifest["accounts"].items()
            },
            "worker_jobs": jobs,
            "unresolved_worker_job_count": len(unresolved),
            "worker_usage_summary": worker_usage_summary,
            "recovery_summary": recovery_summary,
            "publication_performed": False,
            "finished_at": manifest["finished_at"],
        }
        _atomic_json(run_dir / "final_report.json", _safe_payload(report))
        _atomic_json(run_dir / "controller_manifest.json", manifest)
        _event(run_dir, manifest, "CONTROLLER_FINISHED", {
            "status": manifest["status"],
            "unresolved_worker_job_count": len(unresolved),
        })
        print(json.dumps(_safe_payload(report), ensure_ascii=False, indent=2))
        return 0 if manifest["status"] == "COMPLETED" else 2
    finally:
        try:
            if global_lease is not None:
                from scripts.parallel_runtime import release_controller_lease
                release_controller_lease(global_lease)
        finally:
            _release_locks(lock_paths)


def _run_preflight_only(
    *,
    skip_collections: bool = False,
    use_api_draft: bool = False,
    target_accounts: list[str] | None = None,
) -> int:
    """Verify local runtime, accounts, collections (unless skipped) and OpenCode CLI without dispatching Workers."""
    root = _controller_root()
    root.mkdir(parents=True, exist_ok=True)
    ordered_accounts, scope = _resolve_account_scope(target_accounts)
    lock_paths = _acquire_account_locks(root, ordered_accounts)
    global_lease = None
    try:
        if os.environ.get("WECHAT_PARALLEL_RUNTIME") == "1":
            if len(ordered_accounts) != 1:
                raise RuntimeError("Parallel runtime instances must preflight exactly one account.")
            from scripts.parallel_runtime import acquire_controller_lease
            global_lease = acquire_controller_lease(ROOT, ordered_accounts[0])
        report_path = root / ("preflight_last.json" if scope == "all" else f"preflight_last.{scope}.json")
        try:
            report = _preflight(
                skip_collections=skip_collections,
                use_api_draft=use_api_draft,
                target_accounts=ordered_accounts,
            )
            payload = _safe_payload({
                "status": "PREFLIGHT_PASSED",
                "account_scope": scope,
                "target_accounts": ordered_accounts,
                "checked_at": _now(),
                "worker_dispatch_performed": False,
                "draft_creation_performed": False,
                "skip_collections": bool(skip_collections),
                "use_api_draft": bool(use_api_draft),
                **report,
            })
            exit_code = 0
        except Exception as exc:
            payload = _safe_payload({
                "status": "PREFLIGHT_FAILED",
                "account_scope": scope,
                "target_accounts": ordered_accounts,
                "failed_stage": _infer_preflight_failed_stage(exc),
                "checked_at": _now(),
                "worker_dispatch_performed": False,
                "draft_creation_performed": False,
                "skip_collections": bool(skip_collections),
                "use_api_draft": bool(use_api_draft),
                "error": _redact_text(f"{type(exc).__name__}: {exc}"),
            })
            exit_code = 2
        payload["report_path"] = str(report_path)
        _atomic_json(report_path, payload)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code
    finally:
        try:
            if global_lease is not None:
                from scripts.parallel_runtime import release_controller_lease
                release_controller_lease(global_lease)
        finally:
            _release_locks(lock_paths)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(
        description="Run and recover the complete two-account WeChat draft workflow."
    )
    parser.add_argument("--resume-run", default=None, help="Exact autonomous controller run directory.")
    parser.add_argument("--reconcile-seconds", type=int, default=45,
                        help="Maximum bounded reconciliation window per pending Worker Job.")
    parser.add_argument(
        "--preflight-only", action="store_true",
        help="Verify Python, Edge, both account sessions, collections and OpenCode CLI without dispatching Workers.",
    )
    parser.add_argument(
        "--skip-collections", action="store_true",
        help="Explicit mode: create/save/verify draft without native collection assignment. Collection selectors/assets checks are not required.",
    )
    parser.add_argument(
        "--use-api-draft", action="store_true",
        help="Create drafts via WeChat Official Account API (explicit opt-in only; default uses Headless Edge persistent profiles).",
    )
    parser.add_argument(
        "--collection-recovery-only", action="store_true",
        help="Strict recovery boundary: only recover native collection assignment for existing appmsgid drafts; never create new drafts.",
    )
    parser.add_argument(
        "--accounts", default="all",
        help="Comma-separated account keys to process (e.g. research_subscription) or 'all'.",
    )
    args = parser.parse_args()
    if args.reconcile_seconds < 0 or args.reconcile_seconds > 900:
        parser.error("--reconcile-seconds must be between 0 and 900.")
    if args.preflight_only and args.resume_run:
        parser.error("--preflight-only cannot be combined with --resume-run.")
    effective_use_api_draft = bool(getattr(args, "use_api_draft", False))
    try:
        resume = _resolve_resume_run_arg(args.resume_run)
    except Exception as exc:
        print(f"[Autonomous Controller] Resume resolution failed: {type(exc).__name__}: {_redact_text(str(exc))}", file=sys.stderr)
        return 2
    os.chdir(ROOT)
    try:
        raw_accounts = str(getattr(args, "accounts", "all") or "all").strip()
        target_accounts = None if raw_accounts.lower() == "all" else [a.strip() for a in raw_accounts.split(",") if a.strip()]
        if args.preflight_only:
            if target_accounts is None:
                return _run_preflight_only(
                    skip_collections=bool(args.skip_collections),
                    use_api_draft=effective_use_api_draft,
                )
            return _run_preflight_only(
                skip_collections=bool(args.skip_collections),
                use_api_draft=effective_use_api_draft,
                target_accounts=target_accounts,
            )
        return run_controller(
            resume,
            args.reconcile_seconds,
            skip_collections=bool(args.skip_collections),
            use_api_draft=effective_use_api_draft,
            collection_recovery_only=bool(getattr(args, "collection_recovery_only", False)),
            target_accounts=target_accounts,
        )
    except Exception as exc:
        print(f"[Autonomous Controller] {type(exc).__name__}: {_redact_text(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
