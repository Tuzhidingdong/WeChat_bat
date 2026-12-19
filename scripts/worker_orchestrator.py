"""OpenCode CLI Worker Orchestrator with shared Go model governance.

Python launches restricted OpenCode CLI processes directly. Worker results are
returned as final responses and persisted by the Python artifact protocol.
"""
from __future__ import annotations
import json
import os
import time
import re
import hashlib
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from collections import Counter, deque
from pathlib import Path
from datetime import datetime
from typing import Callable

from scripts.opencode_model_catalog import ModelCatalogError, load_model_catalog
from scripts.model_selection_state import apply_success_preference, record_model_success
from scripts.opencode_model_router import (
    _MODEL_ROUTE_CACHE,
    _MODEL_ROUTE_CACHE_TTL_SECONDS,
    load_runtime_model_routes as _shared_load_runtime_model_routes,
)
from scripts.opencode_usage import append_usage_record
from scripts.free_model_pool import FreeModelPool, PoolDispatchResult
from scripts.translation_context import (
    advance_prefix_context_in_memory,
    apply_reviewer_term_updates,
    build_initial_prefix_context,
    compute_context_sha256,
    compute_semantic_context_sha256,
    compute_session_chain_sha256,
    compute_translation_request_fingerprint,
    init_or_load_translation_context,
    load_pre_chunk_snapshot,
    mark_session_contaminated,
    render_context_brief,
    save_pre_chunk_snapshot,
    snapshots_dir_path,
    update_context_after_verified_chunk,
    verify_chunk_context_compatibility,
    verify_unchanged_chunk_for_localized_repair,
)
from scripts.worker_lifecycle import (
    ACTION_BLOCK_UNKNOWN,
    ACTION_RESUME_JOB,
    ACTION_RETRY_NEW_ATTEMPT,
    STAGE_PREPARED,
    STAGE_REJECTED_BEFORE_SUBMISSION,
    STAGE_SUBMITTED,
    STAGE_SUBMITTING,
    is_proven_pre_submission_error,
    new_attempt_id,
    reconcile_chunk_intent,
)


def _refresh_candidate_for_dispatch(
    project_root: str,
    role: str,
    candidate: dict,
) -> dict:
    """Explicitly refresh authorization immediately before dispatch, then pin that snapshot."""
    model_id = str((candidate or {}).get("model_id") or "")
    try:
        _snapshot, _policy, routes = _load_runtime_model_routes(project_root, force_refresh=True)
    except Exception as exc:
        raise _ModelNotAuthorizedError(
            role, model_id,
            "authorization_snapshot_refresh_failed:" + type(exc).__name__,
        ) from exc
    role_candidates = routes.get(str(role or "").strip().lower(), [])
    fresh = next((item for item in role_candidates if item.get("model_id") == model_id), None)
    if fresh is None:
        raise _ModelNotAuthorizedError(
            role,
            model_id,
            "candidate_removed_or_no_longer_authorized_after_explicit_catalogue_refresh",
        )
    selected = dict(fresh)
    selected["selection_reason"] = (candidate or {}).get("selection_reason") or selected.get("selection_reason")
    return selected



def _authorization_context_equivalent(left: Any, right: Any) -> bool:
    """Compare two authorization snapshots, ignoring only the catalog fetch timestamp.

    A CLI Job is submitted with the catalog snapshot refreshed at submission time
    while a saved translation checkpoint can still carry the pre-refresh snapshot
    timestamp. That timestamp is metadata, not an authorization decision; every
    other field (allowed ids, pricing class, policy fingerprint, hashes, etc.)
    must still match exactly before a job may be resumed.
    """
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    left_norm = {key: value for key, value in left.items() if key != "catalog_fetched_at"}
    right_norm = {key: value for key, value in right.items() if key != "catalog_fetched_at"}
    return left_norm == right_norm


def _load_existing_cli_worker_identity(
    project_root: str,
    job_id: str,
    *,
    role: str,
    worker_slot: str,
    model_id: str,
    input_signature: str | None,
    artifact_path: Path,
) -> dict:
    """Recover hashes from the authoritative local CLI Job record after a controller crash."""
    cli_client_type = getattr(core, "OpenCodeCLIClient", None)
    cli_client = getattr(core, "CLIENT", None)
    if cli_client_type is None or not isinstance(cli_client, cli_client_type):
        # Test doubles and alternate adapters own their own identity fixture.
        return {}

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(job_id or "")):
        raise RuntimeError("Cannot recover Worker identity from an invalid local CLI Job ID.")
    record_path = (
        Path(project_root)
        / "data" / "runtime" / "opencode" / "cli_jobs"
        / str(job_id) / "job.json"
    )
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot safely resume CLI Job {job_id}: its authoritative job.json is unavailable or unreadable."
        ) from exc
    if not isinstance(record, dict):
        raise RuntimeError(f"Cannot safely resume CLI Job {job_id}: job.json is not an object.")

    expected = {
        "job_id": str(job_id),
        "role": str(role),
        "worker_slot": str(worker_slot),
        "model_id": str(model_id),
        "input_signature": input_signature,
    }
    for key, value in expected.items():
        if record.get(key) != value:
            raise RuntimeError(
                f"Cannot safely resume CLI Job {job_id}: {key} does not match the saved Worker checkpoint."
            )

    recorded_artifact = record.get("artifact_path")
    if not recorded_artifact or os.path.normcase(str(Path(recorded_artifact).resolve())) != os.path.normcase(
        str(Path(artifact_path).resolve())
    ):
        raise RuntimeError(
            f"Cannot safely resume CLI Job {job_id}: its artifact target differs from the attempt checkpoint."
        )

    task_sha256 = record.get("task_sha256")
    agent_policy_sha256 = record.get("agent_policy_sha256")
    if not (
        isinstance(task_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", task_sha256)
        and isinstance(agent_policy_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", agent_policy_sha256)
    ):
        raise RuntimeError(
            f"Cannot safely resume CLI Job {job_id}: Task or restricted Agent policy SHA is missing."
        )

    return {
        "task_sha256": task_sha256,
        "agent_policy_sha256": agent_policy_sha256,
        "catalog_snapshot_sha256": record.get("catalog_snapshot_sha256"),
        "catalog_fetched_at": record.get("catalog_fetched_at"),
        "policy_fingerprint": record.get("policy_fingerprint"),
        "authorization_context": record.get("authorization_context"),
        "attempt_id": record.get("attempt_id"),
    }



def _prioritize_existing_job_for_resume(
    candidates: list[dict],
    active_job: dict | None,
) -> list[dict]:
    """Put an already-submitted Job's original model first without authorizing it for new dispatch."""
    current = list(candidates or [])
    if not isinstance(active_job, dict):
        return current
    model_id = str(active_job.get("model_id") or "").strip()
    if not model_id:
        return current

    existing = next(
        (item for item in current if str(item.get("model_id") or "") == model_id),
        None,
    )
    if existing is not None:
        return [existing] + [
            item for item in current
            if str(item.get("model_id") or "") != model_id
        ]

    resume_only = {
        "model_id": model_id,
        "resume_existing_job_only": True,
        "selection_reason": "resume_existing_job",
        "authorization_context": active_job.get("authorization_context"),
        "catalog_snapshot_sha256": active_job.get("catalog_snapshot_sha256"),
        "catalog_fetched_at": active_job.get("catalog_fetched_at"),
        "policy_fingerprint": active_job.get("policy_fingerprint"),
    }
    return [resume_only] + current



def dispatch_with_free_model_pool(
    dispatch_fn,
    project_root: str,
    role: str,
    *,
    min_wait_seconds: float = 900.0,
    poll_interval_seconds: float = 5.0,
    clock=time.monotonic,
    sleeper=time.sleep,
) -> PoolDispatchResult:
    """Schedule only free models admitted by the shared project/role route."""
    _snapshot, _policy, routes = _load_runtime_model_routes(project_root)
    role_key = str(role or "").strip().lower()
    model_ids = tuple(
        candidate["model_id"]
        for candidate in routes.get(role_key, [])
        if candidate.get("pricing_class") == "free"
    )
    if not model_ids:
        return PoolDispatchResult(
            status="MODEL_POOL_UNAVAILABLE",
            attempts=0,
            error=f"No free model is authorized for role '{role_key}' by the current project model catalogue.",
        )
    pool = FreeModelPool(
        models=model_ids,
        min_wait_seconds=min_wait_seconds,
        poll_interval_seconds=poll_interval_seconds,
        clock=clock,
        sleeper=sleeper,
    )
    return pool.run_with_pool(dispatch_fn)


from scripts.worker_artifacts import (
    worker_artifact_paths,
    worker_attempt_output_path,
    promote_worker_artifact,
    prepare_worker_artifact,
    consume_worker_artifact,
    consume_legacy_worker_artifact,
    worker_artifact_instruction,
    append_pending_worker_job,
    worker_artifact_is_usable,
)
from scripts.translation_validator import (
    DOI_URL_RE as _DOI_URL_RE,
    DIM_WORD_MAP as _DIM_WORD_MAP,
    MONTH_NAME_TO_NUM as _MONTH_NAME_TO_NUM,
    SCAFFOLDING_LINE_RE as _SCAFFOLDING_LINE_RE,
    TRANSLATION_NUMBER_RE as _TRANSLATION_NUMBER_RE,
    TranslationValidationResult,
    normalize_for_numeric_check as _normalize_for_numeric_check,
    validate_translation_chunk,
    normalize_for_numeric_check,
    evaluate_article_quality_gate,
    NORMALIZER_VERSION,
)

def count_chinese_chars(text: str) -> int:
    """Counts Chinese characters (CJK Unified Ideographs)."""
    return len(re.findall(r"[\u4e00-\u9fff]", text))

from scripts import opencode_cli_runner as core

# Keep the exception type stable when tests or adapters replace the CLI module
# with a narrow compatibility stub.
_ModelNotAuthorizedError = core.ModelNotAuthorizedError

HAS_OPENCODE = core.available()




def _load_runtime_model_routes(project_root: str, *, force_refresh: bool = False):
    """Compatibility wrapper over the router's shared process-wide catalogue."""
    return _shared_load_runtime_model_routes(
        project_root,
        force_refresh=force_refresh,
        catalog_loader=load_model_catalog,
    )


def _apply_model_success_preference(
    project_root: str,
    candidates: list[dict],
    *,
    role: str,
    task_scope: str,
    profile_scope: str = "default",
    active_job: dict | None = None,
) -> list[dict]:
    """Apply advisory ordering only to new Jobs and the current authorized route."""
    if active_job is not None or not candidates:
        return candidates
    enabled = all(item.get("dynamic_preference_enabled", True) is not False for item in candidates)
    return apply_success_preference(
        project_root,
        candidates,
        role=role,
        task_scope=task_scope,
        profile_scope=profile_scope,
        enabled=enabled,
        active_job=active_job,
        is_model_available=lambda model_id: not _is_model_temporarily_unavailable(model_id)[0],
    )


def _remember_verified_model_success(
    project_root: str,
    *,
    role: str,
    task_scope: str,
    candidate: dict,
    verification_category: str,
    profile_scope: str = "default",
) -> bool:
    if not isinstance(candidate, dict):
        return False
    ok = record_model_success(
        project_root,
        role=role,
        task_scope=task_scope,
        profile_scope=profile_scope,
        model_id=str(candidate.get("model_id") or ""),
        verification_category=verification_category,
        verified=True,
        enabled=candidate.get("dynamic_preference_enabled", True) is not False,
        catalog_snapshot_sha256=candidate.get("catalog_snapshot_sha256"),
        policy_fingerprint=candidate.get("policy_fingerprint"),
    )
    _clear_model_failure_penalty(str(candidate.get("model_id") or ""))
    return ok


def _record_model_attempt(
    project_root: str,
    role: str,
    model_id: str,
    job_id: str | None,
    state: str,
    started_at: float,
    catalog_source: str,
    candidate: dict,
    usage=None,
) -> None:
    append_usage_record(
        project_root,
        {
            "role": role,
            "model_id": model_id,
            "model_name": candidate.get("name") or model_id,
            "model_status": candidate.get("model_status", "listed"),
            "job_id": job_id,
            "state": state,
            "duration_seconds": (
                round(max(0.0, time.monotonic() - started_at), 3)
                if isinstance(started_at, (int, float))
                else 0.0
            ),
            "catalog_source": candidate.get("catalog_source", catalog_source),
            "catalog_fetched_at": candidate.get("catalog_fetched_at"),
            "catalog_snapshot_sha256": candidate.get("catalog_snapshot_sha256"),
            "policy_fingerprint": candidate.get("policy_fingerprint"),
            "selection_reason": candidate.get("selection_reason") or "catalog_order",
            "pricing_class": candidate.get("pricing_class"),
            "prices_per_million_tokens": candidate.get("prices_per_million_tokens"),
            "estimated_cost_usd": candidate.get("estimated_cost_usd"),
            "usage": usage if isinstance(usage, dict) else {},
        },
    )

TRANSLATION_PROMPT_VERSION = "academic-zh-chunk-v2-no-inline-citations"

BIBLIOGRAPHIC_CITATION_POLICY = """INLINE BIBLIOGRAPHIC CITATION POLICY (MANDATORY):
- The translated article body must contain NO in-text bibliographic citation numbers or citation markers. Remove the bibliographic marker itself while keeping the surrounding sentence, claim, and scientific meaning intact.
- Omit clear bibliographic callouts such as [57], [12, 13], [57–60], bracketed reference-number lists, superscript citation numerals, and author-year citation callouts when they function as literature references. Do not replace them with another citation style or explanatory text.
- A missing in-text bibliographic citation marker is intentional and MUST NOT be reported as an omission, quality defect, or reason for FAIL. Never ask the Translator or Writer to restore it. Conversely, flag any remaining or newly invented in-text bibliographic marker for removal.
- This rule is NOT a blanket bracket/number deletion rule. Preserve scientific square-bracket notation and chemical formulae/complex ions (for example [PMo12O40]3− and [Co4(PW9O34)2]10−), sample identifiers, variables, matrices, numerical values, percentages, units, equations, DOI strings, and scientific facts.
- Preserve Figure/Table/Scheme/Equation identifiers and genuine scientific cross-references. Preserve DOI metadata where supplied; do not turn a DOI into an in-text citation marker.
- Never use indiscriminate regex stripping or remove bracketed content unless it is clearly an in-text bibliographic reference marker.
"""


_LAST_WORKER_DISPATCH_MONO = 0.0
_COOLDOWN_UNTIL_MONO = 0.0
# Each entry: {"ts": float, "chars": int, "tokens": int, "model_id": str, "role": str, "reconciled": bool}
_DISPATCH_HISTORY: deque[dict] = deque()
_MODEL_UNAVAILABLE_UNTIL: dict[str, tuple[float, str]] = {}
_MODEL_FAILURE_PENALTIES: dict[str, tuple[int, float, str]] = {}
_MODEL_FAILURE_DECAY_SECONDS = 6 * 3600.0
_MODEL_COOLDOWN_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "runtime" / "opencode" / "model_cooldowns.json"
_GLOBAL_DISPATCH_THROTTLE_PATH = Path(__file__).resolve().parent.parent / "data" / "runtime" / "opencode" / "dispatch_throttle.json"
_MODEL_COOLDOWN_DISK_ENABLED = True
_MODEL_COOLDOWN_DISK_LOADED = False
_WORKER_DISPATCH_LOCK = threading.Lock()
_RETRY_AFTER_MS_RE = re.compile(r"retryAfterMs\s*=\s*(\d+)", re.IGNORECASE)


def _reset_worker_throttle_state() -> None:
    """Reset in-memory dispatch throttle state (used by unit tests)."""
    global _LAST_WORKER_DISPATCH_MONO, _COOLDOWN_UNTIL_MONO, _MODEL_COOLDOWN_DISK_ENABLED, _MODEL_COOLDOWN_DISK_LOADED
    with _WORKER_DISPATCH_LOCK:
        _LAST_WORKER_DISPATCH_MONO = 0.0
        _COOLDOWN_UNTIL_MONO = 0.0
        _DISPATCH_HISTORY.clear()
        _MODEL_UNAVAILABLE_UNTIL.clear()
        _MODEL_FAILURE_PENALTIES.clear()
        _MODEL_COOLDOWN_DISK_ENABLED = False
        _MODEL_COOLDOWN_DISK_LOADED = False


def _load_persisted_model_cooldowns_locked() -> None:
    """Hydrate unexpired cross-process model cooldowns and recent failure counts."""
    global _MODEL_COOLDOWN_DISK_LOADED
    if not _MODEL_COOLDOWN_DISK_ENABLED or _MODEL_COOLDOWN_DISK_LOADED:
        return
    _MODEL_COOLDOWN_DISK_LOADED = True
    try:
        if not _MODEL_COOLDOWN_CACHE_PATH.is_file():
            return
        raw = json.loads(_MODEL_COOLDOWN_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        for mid, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            reason = str(entry.get("reason") or "")
            until_wall = float(entry.get("until_epoch") or 0.0)
            rem = until_wall - now_wall
            if rem > 1.0:
                _MODEL_UNAVAILABLE_UNTIL[str(mid)] = (now_mono + rem, reason)
            fail_count = int(entry.get("failure_count") or 0)
            last_failed_wall = float(entry.get("last_failed_epoch") or 0.0)
            age = now_wall - last_failed_wall
            if fail_count > 0 and 0.0 <= age <= _MODEL_FAILURE_DECAY_SECONDS:
                _MODEL_FAILURE_PENALTIES[str(mid)] = (
                    fail_count,
                    now_mono - age,
                    reason,
                )
    except Exception:
        return


def _persist_model_cooldown_locked(
    model_id: str,
    block_s: float,
    reason: str,
    *,
    failure_count: int = 0,
) -> None:
    """Persist model cooldowns and recent failure penalties across launcher restarts."""
    if not _MODEL_COOLDOWN_DISK_ENABLED or not model_id or (block_s <= 60.0 and failure_count <= 0):
        return
    try:
        _MODEL_COOLDOWN_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        existing: dict = {}
        if _MODEL_COOLDOWN_CACHE_PATH.is_file():
            try:
                loaded = json.loads(_MODEL_COOLDOWN_CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        now_wall = time.time()
        cleaned: dict = {}
        for k, v in existing.items():
            if not isinstance(v, dict):
                continue
            unexpired_block = float(v.get("until_epoch") or 0.0) > now_wall
            fc = int(v.get("failure_count") or 0)
            lfe = float(v.get("last_failed_epoch") or 0.0)
            recent_failure = fc > 0 and (now_wall - lfe) <= _MODEL_FAILURE_DECAY_SECONDS
            if unexpired_block or recent_failure:
                cleaned[k] = v
        prev = cleaned.get(model_id) if isinstance(cleaned.get(model_id), dict) else {}
        prev_until = float(prev.get("until_epoch") or 0.0)
        new_until = (now_wall + float(block_s)) if block_s > 0 else prev_until
        cleaned[model_id] = {
            "until_epoch": max(prev_until, new_until),
            "reason": str(reason or "")[:240],
            "failure_count": max(int(failure_count or 0), int(prev.get("failure_count") or 0)),
            "last_failed_epoch": now_wall if failure_count > 0 else float(prev.get("last_failed_epoch") or now_wall),
        }
        tmp = _MODEL_COOLDOWN_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_MODEL_COOLDOWN_CACHE_PATH)
    except Exception:
        return


def _usage_total_tokens(usage: dict | None) -> int:
    """Compute OpenCode Go server-metered total tokens from a usage dictionary."""
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in (
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    ):
        val = usage.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            total += int(val)
    return total


def _estimate_request_tokens(
    payload_chars: int = 0,
    role: str | None = None,
    estimated_tokens: int | None = None,
) -> int:
    """Conservative pre-dispatch token estimate aligned with OpenCode Go token metering."""
    if estimated_tokens is not None:
        return max(0, int(estimated_tokens))
    chars = max(0, int(payload_chars))
    if chars == 0:
        return 0
    role_key = str(role or "").strip().lower()
    output_headroom = {
        "translator": 6000,
        "writer": 12000,
        "reviewer": 20000,
    }.get(role_key, 6000)
    return max(512, int(chars * 0.5) + output_headroom)


def _classify_worker_error(
    remote_state: str | None,
    remote_error: str | None,
    reason_code: str | None = None,
) -> dict:
    """Classify worker failures into long rate-limit, transient, empty-output, or content errors."""
    text = str(remote_error or "")
    state = str(remote_state or "").strip().lower()
    reason = str(reason_code or "").strip().upper()
    m = _RETRY_AFTER_MS_RE.search(text)
    retry_after_ms = int(m.group(1)) if m else None

    if retry_after_ms is not None and retry_after_ms > 120_000:
        try:
            max_cap = float(os.environ.get("WECHAT_MODEL_MAX_UNAVAILABLE_SECONDS", "3600.0"))
        except ValueError:
            max_cap = 3600.0
        return {
            "category": "RATE_LIMIT_LONG",
            "retryable_same_model": False,
            "model_unavailable_seconds": min(max_cap, max(120.0, retry_after_ms / 1000.0)),
            "retry_after_ms": retry_after_ms,
        }

    if re.search(r"(?i)(429|rate[-_\s]*limit|too\s+many\s+requests|quota|overloaded)", text):
        try:
            cooldown = float(os.environ.get("WECHAT_WORKER_RATE_LIMIT_COOLDOWN", "30.0"))
        except ValueError:
            cooldown = 30.0
        retry_s = (retry_after_ms / 1000.0) if retry_after_ms is not None else cooldown
        bounded = min(max(retry_s, 0.0), 60.0)
        return {
            "category": "RATE_LIMIT_TRANSIENT",
            "retryable_same_model": True,
            "model_unavailable_seconds": max(bounded, 5.0) if cooldown > 0 else 0.0,
            "retry_after_ms": retry_after_ms,
        }

    if reason == "EMPTY_OUTPUT":
        try:
            cooldown = float(os.environ.get("WECHAT_EMPTY_OUTPUT_COOLDOWN", "120.0"))
        except ValueError:
            cooldown = 120.0
        try:
            max_cooldown = float(os.environ.get("WECHAT_MODEL_MAX_UNAVAILABLE_SECONDS", "900.0"))
        except ValueError:
            max_cooldown = 900.0
        return {
            "category": "EMPTY_OUTPUT",
            "retryable_same_model": False,
            "model_unavailable_seconds": min(max(30.0, cooldown), max(30.0, max_cooldown)),
            "retry_after_ms": retry_after_ms,
        }

    if (
        state in ("timeout", "interrupted", "outcome_unknown")
        or state.startswith("outcome_unknown")
        or re.search(
            r"(?i)(busy|temporar|try\s+again|502|503|504|unavailable|connection|reset|reschedul|econn|timed?\s*out|service\s+error)",
            text,
        )
    ):
        return {
            "category": "TRANSIENT_SERVICE",
            "retryable_same_model": True,
            "model_unavailable_seconds": 15.0,
            "retry_after_ms": retry_after_ms,
        }

    if state == "failed" and not text:
        try:
            cooldown = float(os.environ.get("WECHAT_EMPTY_OUTPUT_COOLDOWN", "120.0"))
        except ValueError:
            cooldown = 120.0
        try:
            max_cooldown = float(os.environ.get("WECHAT_MODEL_MAX_UNAVAILABLE_SECONDS", "900.0"))
        except ValueError:
            max_cooldown = 900.0
        return {
            "category": "EMPTY_OUTPUT",
            "retryable_same_model": False,
            "model_unavailable_seconds": min(max(30.0, cooldown), max(30.0, max_cooldown)),
            "retry_after_ms": retry_after_ms,
        }

    return {
        "category": "CONTENT_OR_OTHER",
        "retryable_same_model": False,
        "model_unavailable_seconds": 0.0,
        "retry_after_ms": retry_after_ms,
    }


class _WorkerActivityTracker:
    """Track OpenCode CLI event/artifact progress so healthy slow workers are never killed prematurely."""

    def __init__(
        self,
        *,
        project_root: str,
        job_id: str,
        artifact_path: Path,
        first_event_stall_seconds: float | None = None,
        idle_stall_seconds: float | None = None,
        max_wall_seconds: float | None = None,
    ) -> None:
        now = time.monotonic()
        self.started_mono = now
        self.last_activity_mono = now
        self.has_events = False
        self._last_sig: tuple[tuple[int, int], ...] | None = None
        self._events_path = (
            Path(project_root) / "data" / "runtime" / "opencode" / "cli_jobs" / str(job_id) / "events.jsonl"
        )
        staging_path = artifact_path.with_name(f".{artifact_path.name}.staging")
        self._watch_paths = (self._events_path, artifact_path, staging_path)
        self.first_event_stall_seconds = (
            first_event_stall_seconds
            if first_event_stall_seconds is not None
            else float(os.environ.get("WECHAT_WORKER_FIRST_EVENT_STALL_SECONDS", "180") or 180)
        )
        self.idle_stall_seconds = (
            idle_stall_seconds
            if idle_stall_seconds is not None
            else float(os.environ.get("WECHAT_WORKER_IDLE_STALL_SECONDS", "240") or 240)
        )
        self.max_wall_seconds = (
            max_wall_seconds
            if max_wall_seconds is not None
            else float(os.environ.get("WECHAT_WORKER_MAX_WALL_SECONDS", "900") or 900)
        )

    def check_stall(self, *, now: float | None = None) -> str | None:
        cur = time.monotonic() if now is None else now
        sig_items: list[tuple[int, int]] = []
        events_size = 0
        for idx, path in enumerate(self._watch_paths):
            try:
                st = path.stat()
                size = int(st.st_size)
                mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
            except OSError:
                size = -1
                mtime_ns = -1
            if idx == 0 and size > 0:
                events_size = size
            sig_items.append((size, mtime_ns))
        sig = tuple(sig_items)
        if events_size > 0:
            self.has_events = True
        if self._last_sig is None:
            self._last_sig = sig
            if events_size > 0:
                self.last_activity_mono = cur
        elif sig != self._last_sig:
            self._last_sig = sig
            self.last_activity_mono = cur

        idle_for = cur - self.last_activity_mono
        total_for = cur - self.started_mono
        if not self.has_events and self.first_event_stall_seconds > 0 and idle_for >= self.first_event_stall_seconds:
            return f"WORKER_STALLED_NO_FIRST_EVENT ({int(idle_for)}s without events.jsonl output)"
        if self.has_events and self.idle_stall_seconds > 0 and idle_for >= self.idle_stall_seconds:
            return f"WORKER_STALLED_IDLE ({int(idle_for)}s without event or artifact progress)"
        if self.max_wall_seconds > 0 and total_for >= self.max_wall_seconds:
            return f"WORKER_MAX_WALL_TIMEOUT ({int(total_for)}s exceeded max wall budget)"
        return None


def _cancel_stalled_worker(project_root: str, job_id: str, reason: str) -> bool:
    print(f"  [Worker 超时熔断] job={job_id}: {reason}，正在终止卡死进程并切换下一模型...")
    cancel_fn = getattr(core.CLIENT, "cancel_worker", None)
    if callable(cancel_fn):
        try:
            cancel_fn(job_id=job_id, raw_root=project_root)
            return True
        except Exception as exc:
            print(f"  [Worker 超时熔断] cancel_worker({job_id}) 异常（继续降级）: {exc}")
            return False
    return False


def _record_model_failure_locked(model_id: str, reason: str) -> int:
    """Increment and return recent failure count for model_id (caller holds _WORKER_DISPATCH_LOCK)."""
    now = time.monotonic()
    prev = _MODEL_FAILURE_PENALTIES.get(model_id)
    if prev and (now - prev[1]) <= _MODEL_FAILURE_DECAY_SECONDS:
        count = int(prev[0]) + 1
    else:
        count = 1
    _MODEL_FAILURE_PENALTIES[model_id] = (count, now, str(reason or "")[:120])
    return count


def _get_model_failure_count_locked(model_id: str) -> int:
    """Return active recent failure count for model_id (caller holds _WORKER_DISPATCH_LOCK)."""
    prev = _MODEL_FAILURE_PENALTIES.get(model_id)
    if not prev:
        return 0
    if (time.monotonic() - prev[1]) > _MODEL_FAILURE_DECAY_SECONDS:
        _MODEL_FAILURE_PENALTIES.pop(model_id, None)
        return 0
    return int(prev[0])


def _clear_model_failure_penalty(model_id: str | None) -> None:
    """Clear recent failure penalty when a model completes a verified task."""
    if not model_id:
        return
    with _WORKER_DISPATCH_LOCK:
        _MODEL_FAILURE_PENALTIES.pop(model_id, None)
        if _MODEL_COOLDOWN_DISK_ENABLED and _MODEL_COOLDOWN_CACHE_PATH.is_file():
            try:
                loaded = json.loads(_MODEL_COOLDOWN_CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and model_id in loaded:
                    loaded.pop(model_id, None)
                    tmp = _MODEL_COOLDOWN_CACHE_PATH.with_suffix(".tmp")
                    tmp.write_text(json.dumps(loaded, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp.replace(_MODEL_COOLDOWN_CACHE_PATH)
            except Exception:
                pass


def _is_model_temporarily_unavailable(model_id: str) -> tuple[bool, float, str]:
    """Check whether a model is currently marked temporarily unavailable."""
    with _WORKER_DISPATCH_LOCK:
        _load_persisted_model_cooldowns_locked()
        entry = _MODEL_UNAVAILABLE_UNTIL.get(model_id)
        if not entry:
            return False, 0.0, ""
        until_mono, reason = entry
        now = time.monotonic()
        if until_mono <= now:
            _MODEL_UNAVAILABLE_UNTIL.pop(model_id, None)
            return False, 0.0, ""
        return True, until_mono - now, reason


def _order_available_candidates(candidates: list[dict]) -> list[dict]:
    """Return authorized candidates preferring zero-failure healthy models first."""
    healthy: list[tuple[int, int, dict]] = []
    short_cooldown: list[tuple[int, float, int, dict]] = []
    long_blocked: list[tuple[int, float, int, dict]] = []
    for idx, item in enumerate(candidates):
        mid = str(item.get("model_id") or "")
        blocked, rem, _ = _is_model_temporarily_unavailable(mid)
        with _WORKER_DISPATCH_LOCK:
            fail_count = _get_model_failure_count_locked(mid)
        if not blocked:
            healthy.append((fail_count, idx, item))
        elif rem <= 65.0:
            short_cooldown.append((fail_count, rem, idx, item))
        else:
            long_blocked.append((fail_count, rem, idx, item))
    if healthy:
        ordered_healthy = [pair[2] for pair in sorted(healthy, key=lambda x: (x[0], x[1]))]
        ordered_short = [pair[3] for pair in sorted(short_cooldown, key=lambda x: (x[0], x[1], x[2]))]
        return ordered_healthy + ordered_short
    if short_cooldown:
        return [pair[3] for pair in sorted(short_cooldown, key=lambda x: (x[0], x[1], x[2]))]
    return [pair[3] for pair in sorted(long_blocked, key=lambda x: (x[0], x[1], x[2]))]


def _note_worker_rate_limit(
    error_text: str | None,
    model_id: str | None = None,
    *,
    reason_code: str | None = None,
    remote_state: str | None = None,
) -> bool:
    """Apply bounded per-model backoff/demotion or global cooldown on provider failures."""
    global _COOLDOWN_UNTIL_MONO
    text = str(error_text or "")
    info = _classify_worker_error(remote_state, text, reason_code)
    if info["category"] == "EMPTY_OUTPUT" and model_id:
        base_s = float(info["model_unavailable_seconds"])
        now = time.monotonic()
        with _WORKER_DISPATCH_LOCK:
            fail_count = _record_model_failure_locked(model_id, "EMPTY_OUTPUT")
            block_s = min(3600.0, base_s * (5 ** max(0, fail_count - 1)))
            _MODEL_UNAVAILABLE_UNTIL[model_id] = (now + block_s, "EMPTY_OUTPUT")
            _persist_model_cooldown_locked(model_id, block_s, "EMPTY_OUTPUT", failure_count=fail_count)
        print(
            f"  [模型降级] 模型 {model_id} 返回空输出/超时（近期第 {fail_count} 次），"
            f"进入 {block_s:.0f}s 模型级冷却并下调优先级；本轮跳过该模型并切换其他已授权候选。"
        )
        return True
    if info["category"] == "TRANSIENT_SERVICE" and model_id:
        now = time.monotonic()
        reason_label = str(reason_code or remote_state or "TRANSIENT_SERVICE")
        with _WORKER_DISPATCH_LOCK:
            fail_count = _record_model_failure_locked(model_id, reason_label)
            # Ramp aggressively on repeated timeouts/stalls: 60s -> 240s -> 960s -> 3600s.
            block_s = min(3600.0, 60.0 * (4 ** max(0, fail_count - 1)))
            _MODEL_UNAVAILABLE_UNTIL[model_id] = (now + block_s, text[:240] or reason_label)
            _persist_model_cooldown_locked(model_id, block_s, text[:240] or reason_label, failure_count=fail_count)
        print(
            f"  [模型降级] 模型 {model_id} 发生瞬时服务异常（近期第 {fail_count} 次），"
            f"进入 {block_s:.0f}s 冷却并下调优先级，优先尝试其他已授权模型。"
        )
        return True
    if info["category"] not in ("RATE_LIMIT_LONG", "RATE_LIMIT_TRANSIENT"):
        if model_id:
            reason_label = str(reason_code or remote_state or "FAILED")
            with _WORKER_DISPATCH_LOCK:
                fail_count = _record_model_failure_locked(model_id, reason_label)
                _persist_model_cooldown_locked(model_id, 0.0, text[:240] or reason_label, failure_count=fail_count)
        return False

    now = time.monotonic()
    if info["category"] == "RATE_LIMIT_LONG":
        block_s = float(info["model_unavailable_seconds"])
        with _WORKER_DISPATCH_LOCK:
            if model_id:
                fail_count = _record_model_failure_locked(model_id, "RATE_LIMIT_LONG")
                _MODEL_UNAVAILABLE_UNTIL[model_id] = (now + block_s, text[:240])
                _persist_model_cooldown_locked(model_id, block_s, text[:240], failure_count=fail_count)
                _COOLDOWN_UNTIL_MONO = max(_COOLDOWN_UNTIL_MONO, now + 2.0)
            else:
                try:
                    cooldown = float(os.environ.get("WECHAT_WORKER_RATE_LIMIT_COOLDOWN", "30.0"))
                except ValueError:
                    cooldown = 30.0
                _COOLDOWN_UNTIL_MONO = max(_COOLDOWN_UNTIL_MONO, now + max(0.0, cooldown))
        retry_ms = info.get("retry_after_ms") or 0
        print(
            f"  [模型降级] 模型 {model_id or 'unknown'} 返回超长限流等待 "
            f"(retryAfterMs={retry_ms}, ~{retry_ms / 3600000.0:.1f}h)，"
            f"已标记为暂时不可用 ({block_s:.0f}s)，立即切换其他已授权免费模型..."
        )
        return True

    try:
        cooldown = float(os.environ.get("WECHAT_WORKER_RATE_LIMIT_COOLDOWN", "30.0"))
    except ValueError:
        cooldown = 30.0
    if cooldown <= 0:
        return False
    with _WORKER_DISPATCH_LOCK:
        _COOLDOWN_UNTIL_MONO = max(_COOLDOWN_UNTIL_MONO, now + cooldown)
        if model_id:
            fail_count = _record_model_failure_locked(model_id, "RATE_LIMIT_TRANSIENT")
            model_block_s = min(1800.0, cooldown * (3 ** max(0, fail_count - 1)))
            _MODEL_UNAVAILABLE_UNTIL[model_id] = (now + model_block_s, text[:240])
            _persist_model_cooldown_locked(
                model_id,
                model_block_s if fail_count >= 2 else 0.0,
                text[:240],
                failure_count=fail_count,
            )
    print(f"  [节流保护] 检测到上游限流信号 ({model_id or 'global'})，进入 {cooldown:.1f}s 冷却期后再继续调度...")
    return True


def _reconcile_worker_usage(model_id: str | None, usage: dict | None) -> int:
    """Update rolling 60s token accounting with actual server-reported token usage."""
    actual = _usage_total_tokens(usage)
    if actual <= 0:
        return 0
    with _WORKER_DISPATCH_LOCK:
        now = time.monotonic()
        while _DISPATCH_HISTORY and (now - _DISPATCH_HISTORY[0]["ts"]) >= 60.0:
            _DISPATCH_HISTORY.popleft()
        for entry in reversed(_DISPATCH_HISTORY):
            if not entry.get("reconciled") and (not model_id or entry.get("model_id") == model_id):
                entry["tokens"] = actual
                entry["reconciled"] = True
                return actual
    return actual


def _global_throttle_state_path() -> Path:
    override = os.environ.get("WECHAT_WORKER_THROTTLE_STATE_PATH", "").strip()
    return Path(override) if override else _GLOBAL_DISPATCH_THROTTLE_PATH


def _throttle_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = kernel32.OpenProcess(0x1000, 0, int(pid))
            if h:
                kernel32.CloseHandle(h)
                return True
            return ctypes.get_last_error() != 87
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def _cross_process_throttle_lock(state_path: Path, timeout_seconds: float = 15.0):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            reclaimed = False
            try:
                raw = lock_path.read_text(encoding="utf-8")
                meta = json.loads(raw) if raw.strip() else {}
                owner_pid = int(meta.get("pid") or 0)
                if owner_pid and not _throttle_pid_alive(owner_pid):
                    lock_path.unlink(missing_ok=True)
                    reclaimed = True
                elif (time.time() - lock_path.stat().st_mtime) > 30.0:
                    lock_path.unlink(missing_ok=True)
                    reclaimed = True
            except Exception:
                try:
                    if (time.time() - lock_path.stat().st_mtime) > 30.0:
                        lock_path.unlink(missing_ok=True)
                        reclaimed = True
                except OSError:
                    pass
            if reclaimed:
                continue
            if time.monotonic() >= deadline:
                # Fail open only on stuck lock deletion? Better: wait briefly or fail safe on stale lock
                raise TimeoutError(f"Timed out waiting for dispatch throttle lock: {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _try_acquire_cross_process_slot(
    *,
    payload_size: int,
    req_tokens: int,
    model_key: str,
    role: str,
    min_interval: float,
    max_rpm: int,
    max_chars_per_min: int,
    effective_tpm: int,
    model_max_rpm: int,
    model_max_tpm: int,
) -> float:
    """Coordinate wall-clock dispatch limits atomically across independent OS processes."""
    state_path = _global_throttle_state_path()
    with _cross_process_throttle_lock(state_path):
        wall_now = time.time()
        try:
            data = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, json.JSONDecodeError):
            data = {}
        dispatches = [
            item for item in (data.get("dispatches") or [])
            if isinstance(item, dict) and (wall_now - float(item.get("ts") or 0.0)) < 60.0
        ]
        last_wall = float(data.get("last_dispatch_ts") or 0.0)
        wait_candidates: list[float] = []
        if min_interval > 0 and last_wall > 0:
            gap = min_interval - (wall_now - last_wall)
            if gap > 0:
                wait_candidates.append(gap)
        if max_rpm > 0 and len(dispatches) >= max_rpm:
            w = 60.05 - (wall_now - float(dispatches[0].get("ts") or wall_now))
            if w > 0:
                wait_candidates.append(w)
        if max_chars_per_min > 0 and dispatches:
            r_chars = sum(int(i.get("chars") or 0) for i in dispatches)
            if r_chars > 0 and (r_chars + payload_size) > max_chars_per_min:
                w = 60.05 - (wall_now - float(dispatches[0].get("ts") or wall_now))
                if w > 0:
                    wait_candidates.append(w)
        if effective_tpm > 0 and dispatches:
            r_toks = sum(int(i.get("tokens") or 0) for i in dispatches)
            if r_toks > 0 and (r_toks + req_tokens) > effective_tpm:
                w = 60.05 - (wall_now - float(dispatches[0].get("ts") or wall_now))
                if w > 0:
                    wait_candidates.append(w)
        if model_key:
            m_items = [i for i in dispatches if str(i.get("model_id") or "") == model_key]
            if model_max_rpm > 0 and len(m_items) >= model_max_rpm:
                w = 60.05 - (wall_now - float(m_items[0].get("ts") or wall_now))
                if w > 0:
                    wait_candidates.append(w)
            if model_max_tpm > 0 and m_items:
                m_toks = sum(int(i.get("tokens") or 0) for i in m_items)
                if m_toks > 0 and (m_toks + req_tokens) > model_max_tpm:
                    w = 60.05 - (wall_now - float(m_items[0].get("ts") or wall_now))
                    if w > 0:
                        wait_candidates.append(w)

        wait_needed = max(wait_candidates, default=0.0)
        if wait_needed > 0:
            return wait_needed

        dispatches.append({
            "ts": wall_now,
            "chars": payload_size,
            "tokens": req_tokens,
            "model_id": model_key,
            "role": str(role or ""),
            "pid": os.getpid(),
        })
        _atomic_write_json(
            state_path,
            {
                "schema_version": 1,
                "last_dispatch_ts": wall_now,
                "dispatches": dispatches,
            },
        )
        return 0.0


def _throttle_worker_dispatch(
    payload_chars: int = 0,
    *,
    force: bool = False,
    cross_process: bool = True,
    model_id: str | None = None,
    role: str | None = None,
    estimated_tokens: int | None = None,
) -> float:
    """Strictly serialize and pace OpenCode CLI dispatches under rolling 60s RPM and 2,000,000 TPM limits."""
    global _LAST_WORKER_DISPATCH_MONO
    client = getattr(core, "CLIENT", None)
    is_real_cli = client is not None and client.__class__.__name__ == "OpenCodeCLIClient"
    if not force and not is_real_cli:
        return 0.0
    try:
        min_interval = float(os.environ.get("WECHAT_WORKER_DISPATCH_INTERVAL", "15.0"))
    except ValueError:
        min_interval = 15.0
    try:
        max_rpm = int(os.environ.get("WECHAT_WORKER_MAX_RPM", "3"))
    except ValueError:
        max_rpm = 3
    try:
        max_chars_per_min = int(os.environ.get("WECHAT_WORKER_MAX_CHARS_PER_MIN", "0"))
    except ValueError:
        max_chars_per_min = 0
    try:
        raw_max_tpm = int(os.environ.get("WECHAT_WORKER_MAX_TPM", "2000000"))
    except ValueError:
        raw_max_tpm = 2_000_000
    try:
        safety_factor = float(os.environ.get("WECHAT_WORKER_TPM_SAFETY_FACTOR", "0.80"))
    except ValueError:
        safety_factor = 0.80
    safety_factor = min(1.0, max(0.1, safety_factor))
    effective_tpm = int(raw_max_tpm * safety_factor) if raw_max_tpm > 0 else 0
    try:
        model_max_rpm = int(os.environ.get("WECHAT_WORKER_MODEL_MAX_RPM", str(max_rpm)))
    except ValueError:
        model_max_rpm = max_rpm
    try:
        model_max_tpm = int(os.environ.get("WECHAT_WORKER_MODEL_MAX_TPM", str(effective_tpm)))
    except ValueError:
        model_max_tpm = effective_tpm

    slept_total = 0.0
    payload_size = max(0, int(payload_chars))
    req_tokens = _estimate_request_tokens(payload_chars=payload_size, role=role, estimated_tokens=estimated_tokens)
    model_key = str(model_id or "")
    unlimited_provider = (
        model_key.startswith("nvidia/")
        and os.environ.get("WECHAT_WORKER_THROTTLE_UNLIMITED_PROVIDERS", "0").strip() != "1"
    )
    if unlimited_provider:
        # Direct NVIDIA models have no global RPM/TPM cap; keep only a minimal dispatch spacing
        # while still honoring any active per-model cooldowns in _MODEL_UNAVAILABLE_UNTIL.
        min_interval = min(min_interval, 1.0)
        max_rpm = 0
        max_chars_per_min = 0
        effective_tpm = 0
        model_max_rpm = 0
        model_max_tpm = 0

    with _WORKER_DISPATCH_LOCK:
        while True:
            now = time.monotonic()
            while _DISPATCH_HISTORY and (now - _DISPATCH_HISTORY[0]["ts"]) >= 60.0:
                _DISPATCH_HISTORY.popleft()

            wait_candidates: list[float] = []
            if _COOLDOWN_UNTIL_MONO > now:
                wait_candidates.append(_COOLDOWN_UNTIL_MONO - now)
            if model_key and model_key in _MODEL_UNAVAILABLE_UNTIL:
                until_mono, _ = _MODEL_UNAVAILABLE_UNTIL[model_key]
                if until_mono > now:
                    # Cap in-dispatch wait at 65s; long-blocked models are skipped by _order_available_candidates.
                    wait_candidates.append(min(65.0, until_mono - now))
                else:
                    _MODEL_UNAVAILABLE_UNTIL.pop(model_key, None)

            if min_interval > 0 and _LAST_WORKER_DISPATCH_MONO > 0:
                gap = min_interval - (now - _LAST_WORKER_DISPATCH_MONO)
                if gap > 0:
                    wait_candidates.append(gap)
            if max_rpm > 0 and len(_DISPATCH_HISTORY) >= max_rpm:
                rpm_wait = 60.05 - (now - _DISPATCH_HISTORY[0]["ts"])
                if rpm_wait > 0:
                    wait_candidates.append(rpm_wait)
            if max_chars_per_min > 0 and _DISPATCH_HISTORY:
                recent_chars = sum(item["chars"] for item in _DISPATCH_HISTORY)
                if recent_chars > 0 and (recent_chars + payload_size) > max_chars_per_min:
                    char_wait = 60.05 - (now - _DISPATCH_HISTORY[0]["ts"])
                    if char_wait > 0:
                        wait_candidates.append(char_wait)
            if effective_tpm > 0 and _DISPATCH_HISTORY:
                recent_tokens = sum(item["tokens"] for item in _DISPATCH_HISTORY)
                if recent_tokens > 0 and (recent_tokens + req_tokens) > effective_tpm:
                    tpm_wait = 60.05 - (now - _DISPATCH_HISTORY[0]["ts"])
                    if tpm_wait > 0:
                        wait_candidates.append(tpm_wait)

            if model_key:
                model_entries = [item for item in _DISPATCH_HISTORY if item.get("model_id") == model_key]
                if model_max_rpm > 0 and len(model_entries) >= model_max_rpm:
                    m_rpm_wait = 60.05 - (now - model_entries[0]["ts"])
                    if m_rpm_wait > 0:
                        wait_candidates.append(m_rpm_wait)
                if model_max_tpm > 0 and model_entries:
                    m_tokens = sum(item["tokens"] for item in model_entries)
                    if m_tokens > 0 and (m_tokens + req_tokens) > model_max_tpm:
                        m_tpm_wait = 60.05 - (now - model_entries[0]["ts"])
                        if m_tpm_wait > 0:
                            wait_candidates.append(m_tpm_wait)

            wait_for = max(wait_candidates, default=0.0)
            if wait_for <= 0 and cross_process and (is_real_cli or bool(os.environ.get("WECHAT_WORKER_THROTTLE_STATE_PATH", "").strip())):
                wait_for = _try_acquire_cross_process_slot(
                    payload_size=payload_size,
                    req_tokens=req_tokens,
                    model_key=model_key,
                    role=str(role or ""),
                    min_interval=min_interval,
                    max_rpm=max_rpm,
                    max_chars_per_min=max_chars_per_min,
                    effective_tpm=effective_tpm,
                    model_max_rpm=model_max_rpm,
                    model_max_tpm=model_max_tpm,
                )

            if wait_for <= 0:
                recorded_now = time.monotonic()
                _LAST_WORKER_DISPATCH_MONO = recorded_now
                _DISPATCH_HISTORY.append({
                    "ts": recorded_now,
                    "chars": payload_size,
                    "tokens": req_tokens,
                    "model_id": model_key,
                    "role": str(role or ""),
                    "reconciled": False,
                })
                return slept_total

            if wait_for >= 1.0:
                recent_tok_sum = sum(i["tokens"] for i in _DISPATCH_HISTORY)
                print(
                    f"  [节流控制] 遵守受控并发与 2M TPM 上限: 等待 {wait_for:.1f}s "
                    f"(近60s请求={len(_DISPATCH_HISTORY)}/{max_rpm}, "
                    f"Token={recent_tok_sum}/{effective_tpm} [上限 {raw_max_tpm}])..."
                )
            time.sleep(wait_for)
            slept_total += wait_for


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

WRITER_PROMPT_VERSION = "wechat-writer-v3-figure-slots"


def _slot_cache_signature(
    slot_info: dict,
    paper_bundle_path: Path | None,
    full_translation_path: Path | None,
    translated_captions_path: Path | None,
    figures_cdn_map: dict[int, str] | None,
    writer_model_ids: list[str],
) -> str:
    """Fingerprint every input that can change a Writer slot's content."""
    def file_hash(path: Path | None) -> str | None:
        if path is None or not path.is_file():
            return None
        return _sha256_bytes(path.read_bytes())

    payload = {
        "prompt_version": WRITER_PROMPT_VERSION,
        "slot_info": slot_info,
        "paper_bundle_sha256": file_hash(paper_bundle_path),
        "translation_sha256": file_hash(full_translation_path),
        "captions_sha256": file_hash(translated_captions_path),
        "figures_cdn_map": figures_cdn_map or {},
        "writer_model_ids": writer_model_ids,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return _sha256_bytes(encoded.encode("utf-8"))




def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _split_translation_chunks(text: str, max_chars: int = 8000) -> list[str]:
    """Split on paragraph boundaries after L0 Document IR bypass; split only exceptionally long paragraphs."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    try:
        from scripts.document_ir import classify_and_build_ir, partition_for_chunking
        blocks = classify_and_build_ir(normalized)
        translatable_blocks, _ = partition_for_chunking(blocks)
        paragraphs = [b.content for b in translatable_blocks]
    except ImportError:
        paragraphs = re.split(r"\n[ \t]*\n", normalized)
    chunks: list[str] = []
    buffer: list[str] = []
    buffer_len = 0

    def flush() -> None:
        nonlocal buffer, buffer_len
        if buffer:
            chunks.append("\n\n".join(buffer))
            buffer = []
            buffer_len = 0

    for paragraph in paragraphs:
        if not paragraph.strip():
            continue
        if len(paragraph) > max_chars:
            flush()
            start = 0
            while start < len(paragraph):
                end = min(start + max_chars, len(paragraph))
                if end < len(paragraph):
                    lower_bound = start + max(1, max_chars // 2)
                    sentence_cuts = [
                        paragraph.rfind(mark, lower_bound, end)
                        for mark in (". ", "? ", "! ", "。", "？", "！", "; ", "；")
                    ]
                    sentence_cut = max(sentence_cuts, default=-1)
                    if sentence_cut >= lower_bound:
                        end = sentence_cut + 1
                    else:
                        whitespace_cut = max(
                            paragraph.rfind(" ", lower_bound, end),
                            paragraph.rfind("\t", lower_bound, end),
                        )
                        if whitespace_cut >= lower_bound:
                            end = whitespace_cut + 1
                piece = paragraph[start:end]
                if piece:
                    chunks.append(piece)
                start = end
            continue
        added = len(paragraph) + (2 if buffer else 0)
        if buffer and buffer_len + added > max_chars:
            flush()
        buffer.append(paragraph)
        buffer_len += len(paragraph) + (2 if len(buffer) > 1 else 0)
    flush()
    # Rebalance paragraph-break splits that cut mid-sentence (e.g., spurious PDF '\n\n')
    for idx in range(len(chunks) - 1):
        cur = chunks[idx].rstrip()
        if not re.search(
            r"(?:,|;|:|\b(?:of|in|at|to|for|with|by|and|or|the|a|an|that|which|from|as|on|is|was|are|were))$",
            cur,
        ):
            continue
        last_cut = max(
            (cur.rfind(mark) for mark in (". ", ".\n", "? ", "?\n", "! ", "!\n", "。", "？", "！")),
            default=-1,
        )
        if last_cut <= 0:
            continue
        split_at = last_cut + 1
        head = cur[:split_at].rstrip()
        moved = cur[split_at:].lstrip()
        if head and moved and len(moved) + 2 + len(chunks[idx + 1]) <= max_chars:
            chunks[idx] = head
            chunks[idx + 1] = f"{moved}\n\n{chunks[idx + 1].lstrip()}"
    return chunks



def _split_figure_caption_inputs(figure_caption_inputs: list[tuple[int, str]]) -> tuple[list[str], list[int]]:
    """Return the exact per-figure paragraph chunks and their owning FIGURE_IDs."""
    chunks: list[str] = []
    owners: list[int] = []
    for figure_id, caption_text in figure_caption_inputs:
        normalized = str(caption_text or "").replace("\r\n", "\n").replace("\r", "\n")
        paragraphs = [
            paragraph.strip()
            for paragraph in re.split(r"\n[ \t]*\n", normalized)
            if paragraph.strip()
        ]
        for paragraph in paragraphs:
            figure_chunks = _split_translation_chunks(paragraph)
            chunks.extend(figure_chunks)
            owners.extend([int(figure_id)] * len(figure_chunks))
    return chunks, owners

def _resolve_figure_caption(figure: dict, source_text: str) -> str:
    """Return a figure's full caption, recovering cross-column continuations from extracted text if truncated."""
    base_cap = " ".join((figure.get("full_caption") or "").split())
    if not base_cap or not source_text:
        return base_cap
    allowed = [str(s).strip() for s in figure.get("subpanels_detected", []) if str(s).strip()]
    missing_tail = bool(allowed) and not re.search(
        rf"(?:^|[^A-Za-z0-9]){re.escape(allowed[-1])}(?:[^A-Za-z0-9]|$)",
        base_cap,
    )
    incomplete_ending = not re.search(r"[.!?)]$", base_cap)
    if not (missing_tail or incomplete_ending):
        return base_cap

    tail_tokens = base_cap.split()[-8:]
    if len(tail_tokens) < 3:
        return base_cap
    tail_pattern = r"\s+".join(re.escape(tok) for tok in tail_tokens)
    fig_id = int(figure.get("fig_id", figure.get("fig_num", 0)))
    fig_start_match = re.search(rf"(?:Fig\.?|Figure)\s*{fig_id}\b", source_text)
    search_offset = fig_start_match.start() if fig_start_match else 0
    match = re.search(tail_pattern, source_text[search_offset:])
    if not match:
        return base_cap

    remainder = source_text[search_offset + match.end() :]
    page_break = re.search(
        r"\n\s*##\s*---\s*Page\b|\n\s*(?:Fig\.?|Figure)\s*\d+\s*[|.:]",
        remainder,
    )
    if page_break:
        remainder = remainder[: page_break.start()]
    remainder = remainder.strip()
    if not remainder:
        return base_cap

    extra_blocks: list[str] = []
    prev_incomplete = incomplete_ending
    allowed_set = set(allowed)
    for block in re.split(r"\n[ \t]*\n", remainder):
        cleaned_block = " ".join(block.split())
        if not cleaned_block:
            continue
        is_subpanel_cont = bool(
            allowed_set
            and re.match(rf"^({'|'.join(re.escape(s) for s in allowed_set)})(?:\s|[,.\)])", cleaned_block)
        )
        is_caption_note = bool(
            re.match(
                r"^(?:Experimental conditions|The experimental data|Error bars|Scale bars?|Data are|Source data)\b",
                cleaned_block,
                re.IGNORECASE,
            )
        )
        if extra_blocks and not prev_incomplete and not is_subpanel_cont and not is_caption_note:
            break
        extra_blocks.append(cleaned_block)
        prev_incomplete = not re.search(r"[.!?)]$", cleaned_block)
        if re.search(r"Source data for Fig\.?\s*\d+[^.]*\.\s*$", cleaned_block, re.IGNORECASE):
            break
    if not extra_blocks:
        return base_cap
    return f"{base_cap} {' '.join(extra_blocks)}"


def _translation_chunk_is_valid(source_text: str, translated_text: str) -> bool:
    return _is_validation_valid(validate_translation_chunk(source_text, translated_text))


def _is_validation_valid(val: Any) -> bool:
    return bool(val is not None and getattr(val, "is_valid", False))


def _validation_reason_code(val: Any) -> str:
    if val is None:
        return "VALIDATION_MISSING"
    return str(getattr(val, "reason_code", "") or "VALIDATION_MISSING")


def _validation_summary(val: Any) -> str:
    if val is None:
        return "validation result missing (None)"
    return str(getattr(val, "summary", "") or "")


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


NUMERIC_VISION_RECOVERY_REASON_CODES = frozenset({
    "NUMERIC_MISMATCH",
    "PERCENTAGE_MISMATCH",
    "SCIENTIFIC_NOTATION_MISMATCH",
    "UNIT_MISMATCH",
})


class SourceRecoveryRequiredError(RuntimeError):
    """Raised when a numeric validation failure could not be resolved by mandatory PDF vision recovery."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = "SOURCE_RECOVERY_REQUIRED"
        self.details = dict(details or {})


def _is_numeric_validation_failure(val: Any) -> bool:
    """Return True when validation failed due to any numeric, percentage, scientific-notation, or unit mismatch."""
    from scripts.translation_validator import NUMERIC_VALIDATION_ENABLED

    if not NUMERIC_VALIDATION_ENABLED:
        return False
    if val is None or _is_validation_valid(val):
        return False
    reason = _validation_reason_code(val)
    if reason in NUMERIC_VISION_RECOVERY_REASON_CODES:
        return True
    for err in getattr(val, "blocking_errors", None) or []:
        err_s = str(err or "")
        if any(err_s.startswith(f"{code}:") or err_s == code for code in NUMERIC_VISION_RECOVERY_REASON_CODES):
            return True
    return False


def _serialize_validation_failure(val: Any) -> dict[str, Any] | None:
    if val is None:
        return None
    return {
        "is_valid": bool(getattr(val, "is_valid", False)),
        "reason_code": _validation_reason_code(val),
        "summary": _validation_summary(val),
        "missing_numbers": dict(getattr(val, "missing_numbers", None) or {}),
        "extra_numbers": dict(getattr(val, "extra_numbers", None) or {}),
        "unit_mismatches": list(getattr(val, "unit_mismatches", None) or []),
        "percentage_mismatches": dict(getattr(val, "percentage_mismatches", None) or {}),
        "scientific_notation_mismatches": dict(getattr(val, "scientific_notation_mismatches", None) or {}),
        "blocking_errors": list(getattr(val, "blocking_errors", None) or []),
    }


def _split_recovery_paragraphs(text: str) -> list[tuple[int, int]]:
    """Return absolute spans for non-empty paragraphs, preserving offsets into the original text."""
    spans: list[tuple[int, int]] = []
    for match in re.finditer(r"\S.*?(?=\r?\n[ \t]*\r?\n|\Z)", text or "", re.DOTALL):
        start, end = match.span()
        while end > start and text[end - 1].isspace():
            end -= 1
        if end > start:
            spans.append((start, end))
    return spans


def _split_recovery_sentences(text: str) -> list[tuple[int, int]]:
    """Split a paragraph at sentence punctuation without splitting decimal/scientific tokens."""
    spans: list[tuple[int, int]] = []
    start = 0
    boundary_re = re.compile(r"""[.!?。！？][\"'”’)\]]*(?=\s+|[\u4e00-\u9fff]|$)""")
    for match in boundary_re.finditer(text or ""):
        prefix = text[max(start, match.start() - 16):match.start()]
        if re.search(r"\b(?:Fig|Figs|Eq|Eqs|Ref|Refs|Dr|Mr|Ms|vs|al)\.?$", prefix, re.IGNORECASE):
            continue
        end = match.end()
        left = start
        while left < end and text[left].isspace():
            left += 1
        if end > left:
            spans.append((left, end))
        start = end
        while start < len(text) and text[start].isspace():
            start += 1
    tail_start = start
    while tail_start < len(text) and text[tail_start].isspace():
        tail_start += 1
    tail_end = len(text)
    while tail_end > tail_start and text[tail_end - 1].isspace():
        tail_end -= 1
    if tail_end > tail_start:
        spans.append((tail_start, tail_end))
    return spans or ([(0, len(text))] if (text or "").strip() else [])


def _scope_covers_entire_source(scope: Any, source_text: str) -> bool:
    """Return True only when a saved recovery target explicitly spans the complete source block."""
    if not isinstance(scope, dict):
        return False
    span = scope.get("source_target_span")
    if (
        not isinstance(span, (list, tuple))
        or len(span) != 2
        or not all(isinstance(value, int) for value in span)
    ):
        return False
    source_start = len(source_text) - len(source_text.lstrip())
    source_end = len(source_text.rstrip())
    return span[0] <= source_start and span[1] >= source_end


def _select_provenance_gate_source(source_text: str, vision_evidence: Any) -> str:
    """Use visual OCR as gate source only when it covers the complete translated source block."""
    if not isinstance(vision_evidence, dict):
        return source_text
    visual_source = str(vision_evidence.get("visual_source_transcription") or "").strip()
    if not visual_source:
        return source_text
    scope = vision_evidence.get("mismatch_recovery_scope")
    if scope is None or _scope_covers_entire_source(scope, source_text):
        return visual_source
    return source_text


def _build_mismatch_recovery_scope(
    source_text: str,
    candidate_translation: str,
    validation: Any,
) -> dict[str, Any] | None:
    """Build a sentence-local PDF vision scope and an exact Chinese replacement span."""
    if not source_text or not candidate_translation or validation is None:
        return None
    locations = list(getattr(validation, "mismatch_locations", None) or [])
    source_locations = [
        item for item in locations
        if isinstance(item, dict) and item.get("side") == "source"
        and isinstance(item.get("char_start"), int)
    ]
    translation_locations = [
        item for item in locations
        if isinstance(item, dict) and item.get("side") == "translation"
        and isinstance(item.get("char_start"), int)
    ]
    if not source_locations:
        return None

    source_paragraphs = _split_recovery_paragraphs(source_text)
    translated_paragraphs = _split_recovery_paragraphs(candidate_translation)
    if len(source_paragraphs) != len(translated_paragraphs):
        return None

    source_para_indices = {int(item.get("paragraph_index", -1)) for item in source_locations}
    if len(source_para_indices) != 1:
        return None
    paragraph_index = next(iter(source_para_indices))
    if paragraph_index < 0 or paragraph_index >= len(source_paragraphs):
        return None

    source_para_start, source_para_end = source_paragraphs[paragraph_index]
    trans_para_start, trans_para_end = translated_paragraphs[paragraph_index]
    source_para = source_text[source_para_start:source_para_end]
    translated_para = candidate_translation[trans_para_start:trans_para_end]
    source_sentences = _split_recovery_sentences(source_para)
    translated_sentences = _split_recovery_sentences(translated_para)
    if not source_sentences or not translated_sentences:
        return None

    def _sentence_index(spans: list[tuple[int, int]], offset: int) -> int | None:
        for index, (start, end) in enumerate(spans):
            if start <= offset < end or (offset == end and index == len(spans) - 1):
                return index
        return None

    source_sentence_indices: list[int] = []
    relative_mismatch_offsets: list[int] = []
    for item in source_locations:
        absolute = int(item["char_start"])
        if not (source_para_start <= absolute < source_para_end):
            continue
        relative = absolute - source_para_start
        idx = _sentence_index(source_sentences, relative)
        if idx is not None:
            source_sentence_indices.append(idx)
            relative_mismatch_offsets.append(relative)
    if not source_sentence_indices:
        return None

    # Initial search window: two non-empty source lines on either side of each mismatch.
    nonempty_lines: list[tuple[int, int]] = []
    cursor = 0
    for raw_line in source_para.splitlines(keepends=True):
        line_end = cursor + len(raw_line)
        if raw_line.strip():
            nonempty_lines.append((cursor, line_end))
        cursor = line_end
    mismatch_line_indices = [
        idx for idx, (start, end) in enumerate(nonempty_lines)
        if any(start <= offset < end for offset in relative_mismatch_offsets)
    ]
    if not mismatch_line_indices:
        return None
    first_line = max(0, min(mismatch_line_indices) - 2)
    last_line = min(len(nonempty_lines) - 1, max(mismatch_line_indices) + 2)
    window_start = nonempty_lines[first_line][0]
    window_end = nonempty_lines[last_line][1]

    # Expand the five-line window to complete sentences, then add one complete sentence
    # before and after as visual context. Paragraph boundaries are never crossed.
    window_sentence_indices = [
        idx for idx, (start, end) in enumerate(source_sentences)
        if end > window_start and start < window_end
    ]
    if not window_sentence_indices:
        window_sentence_indices = source_sentence_indices
    context_first = max(0, min(window_sentence_indices) - 1)
    context_last = min(len(source_sentences) - 1, max(window_sentence_indices) + 1)

    target_first = min(source_sentence_indices)
    target_last = max(source_sentence_indices)
    source_target_start = source_sentences[target_first][0]
    source_target_end = source_sentences[target_last][1]

    # If an error is inside a delimited formula, keep the complete formula as one unit.
    formula_re = re.compile(
        r"\$\$.*?\$\$|\\\[.*?\\\]|\\\(.*?\\\)|(?<!\\)\$(?!\$)[^$\n]*\$(?!\$)|"
        r"\\begin\{(?:equation|align|gather)\*?\}.*?\\end\{(?:equation|align|gather)\*?\}",
        re.DOTALL,
    )
    for formula in formula_re.finditer(source_para):
        if any(formula.start() <= offset < formula.end() for offset in relative_mismatch_offsets):
            source_target_start = min(source_target_start, formula.start())
            source_target_end = max(source_target_end, formula.end())
            context_first = min(context_first, _sentence_index(source_sentences, formula.start()) or 0)
            formula_sentence = _sentence_index(source_sentences, max(formula.start(), formula.end() - 1))
            if formula_sentence is not None:
                context_last = max(context_last, formula_sentence)

    # Prefer the translated-side mismatch position when available. If it points to
    # another paragraph, do not guess which translated sentence corresponds to this source.
    if any(
        int(item.get("paragraph_index", -1)) != paragraph_index
        or not (trans_para_start <= int(item["char_start"]) < trans_para_end)
        for item in translation_locations
    ):
        return None
    translated_sentence_indices: list[int] = []
    for item in translation_locations:
        absolute = int(item["char_start"])
        idx = _sentence_index(translated_sentences, absolute - trans_para_start)
        if idx is not None:
            translated_sentence_indices.append(idx)

    # Character offsets locate mismatches independently on each side; they do not by
    # themselves prove sentence-to-sentence correspondence. Do not reuse an English
    # sentence index for Chinese when one side has no located mismatch or segmentation differs.
    source_mismatch_indices = sorted(set(source_sentence_indices))
    translated_mismatch_indices = sorted(set(translated_sentence_indices))
    sentence_alignment_proven = (
        bool(translation_locations)
        and len(source_sentence_indices) == len(source_locations)
        and len(translated_sentence_indices) == len(translation_locations)
        and len(source_sentences) == len(translated_sentences)
        and bool(translated_mismatch_indices)
        and source_mismatch_indices == translated_mismatch_indices
    )
    if not sentence_alignment_proven:
        source_target_start, source_target_end = 0, len(source_para)
        translated_target_start, translated_target_end = 0, len(translated_para)
        context_first, context_last = 0, len(source_sentences) - 1
        target_indices_in_context = [0, len(source_sentences) - 1]
        translation_granularity = "paragraph_fallback"
    else:
        translated_target_start = translated_sentences[min(translated_mismatch_indices)][0]
        translated_target_end = translated_sentences[max(translated_mismatch_indices)][1]
        target_indices_in_context = [
            target_first - context_first,
            target_last - context_first,
        ]
        translation_granularity = "sentence"

    return {
        "paragraph_index": paragraph_index,
        "source_context_text": source_para[
            source_sentences[context_first][0]:source_sentences[context_last][1]
        ],
        "source_target_text": source_para[source_target_start:source_target_end],
        "source_target_span": [
            source_para_start + source_target_start,
            source_para_start + source_target_end,
        ],
        "translation_target_text": translated_para[
            translated_target_start:translated_target_end
        ],
        "translation_target_span": [
            trans_para_start + translated_target_start,
            trans_para_start + translated_target_end,
        ],
        "initial_nonempty_line_window": [first_line + 1, last_line + 1],
        "source_sentence_indices": source_sentence_indices,
        "target_sentence_indices_in_context": target_indices_in_context,
        "translation_granularity": translation_granularity,
        "mismatch_locations": locations,
    }


_ACCEPTED_RECOVERY_MODES = frozenset({"PDF_VISION_FALLBACK", "TEXT_NUMERIC_ARBITRATION"})


def _attempt_chunk_pdf_vision_recovery(
    *,
    project_root: Path,
    pdf_path: Path,
    target_id: str,
    source_text: str,
    input_sha: str,
    out_path: Path,
    evidence_dir: Path,
    context_brief: str = "",
    original_validation: Any = None,
    failure_out: dict[str, Any] | None = None,
    candidate_translation: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Arbitrate numeric validation mismatch via a free text model (PDF vision disabled)
    and splice the arbitrated Chinese sentence directly into the translation.
    """
    from scripts.translation_validator import NUMERIC_VALIDATION_ENABLED

    if not NUMERIC_VALIDATION_ENABLED:
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "NUMERIC_VALIDATION_DISABLED",
                "pdf_path": str(pdf_path) if pdf_path else None,
                "pdf_sha256": None,
                "page_numbers": [],
                "attempts": [],
            })
        return None, None, None

    from scripts.pdf_vision_fallback import strip_vision_markers
    from scripts.text_numeric_arbitrator import arbitrate_numeric_mismatch_via_text_model

    evidence_dir.mkdir(parents=True, exist_ok=True)
    root = Path(project_root)
    local_failure: dict[str, Any] = {}
    pdf_sha = _sha256_file(pdf_path) if pdf_path and pdf_path.is_file() else None

    scope = _build_mismatch_recovery_scope(
        source_text, candidate_translation or "", original_validation
    )
    serialized_failure = _serialize_validation_failure(original_validation)

    try:
        arb_ev = arbitrate_numeric_mismatch_via_text_model(
            target_id=target_id,
            source_text=source_text,
            candidate_translation=candidate_translation or "",
            out_dir=evidence_dir,
            project_root=root,
            validation_failure=serialized_failure,
            scope=scope,
            context_brief=context_brief,
            failure_out=local_failure,
        )
    except Exception as exc:
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": f"TEXT_ARBITRATION_EXCEPTION:{type(exc).__name__}",
                "error": str(exc),
                "pdf_path": str(pdf_path) if pdf_path else None,
                "pdf_sha256": pdf_sha,
                "page_numbers": [],
                "attempts": [],
            })
        return None, None, None

    if not arb_ev:
        if isinstance(failure_out, dict):
            failure_out.update(local_failure or {
                "reason": "TEXT_ARBITRATION_FAILED",
                "pdf_path": str(pdf_path) if pdf_path else None,
                "pdf_sha256": pdf_sha,
                "page_numbers": [],
                "attempts": [],
            })
        return None, None, None

    arb_zh = strip_vision_markers(str(arb_ev.get("arbitrated_sentence_zh") or ""))
    arb_zh, _ = _split_translation_and_uncertain_segments(arb_zh)
    arb_zh = arb_zh.strip()
    if not arb_zh:
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "EMPTY_TEXT_ARBITRATION_OUTPUT",
                "pdf_path": str(pdf_path) if pdf_path else None,
                "pdf_sha256": pdf_sha,
                "page_numbers": [],
                "attempts": list(arb_ev.get("attempts") or []),
            })
        return None, None, None

    if (
        "原文在此处截断" in arb_zh
        or arb_zh.rstrip().endswith(("……", "..."))
        or _contains_internal_placeholder_markers(arb_zh)
    ):
        if isinstance(failure_out, dict):
            failure_out.update({
                "reason": "TRUNCATED_OR_CONTAMINATED_TEXT_ARBITRATION_OUTPUT",
                "pdf_path": str(pdf_path) if pdf_path else None,
                "pdf_sha256": pdf_sha,
                "page_numbers": [],
                "attempts": list(arb_ev.get("attempts") or []),
            })
        return None, None, None

    final_translation = arb_zh
    if scope and candidate_translation is not None:
        trans_start, trans_end = scope["translation_target_span"]
        final_translation = (
            candidate_translation[:trans_start]
            + arb_zh
            + candidate_translation[trans_end:]
        )

    _atomic_write_text(out_path, final_translation.rstrip() + "\n")
    final_out_sha = _sha256_bytes(out_path.read_bytes())
    _ev_file = evidence_dir / f"{target_id}.text_arbitration.json"
    eff_source_text = str(arb_ev.get("source_target_text") or source_text)
    eff_source_sha = _sha256_bytes(eff_source_text.encode("utf-8"))

    enriched_ev = dict(arb_ev)
    enriched_ev.update({
        "pdf_path": str(pdf_path) if pdf_path else None,
        "pdf_sha256": pdf_sha,
        "page_numbers": [],
        "original_pymupdf_sha256": input_sha,
        "visual_source_transcription": eff_source_text,
        "visual_source_sha256": eff_source_sha,
        "visual_translation_zh": arb_zh,
        "final_translation_sha256": final_out_sha,
        "original_validation_failure": serialized_failure,
        "mismatch_recovery_scope": scope,
        "post_recovery_validation": {
            "is_valid": None,
            "reason_code": "SKIPPED_BY_USER_REQUEST",
            "summary": "Text-model numeric arbitration sentence was accepted directly into translation without re-validation.",
        },
        "vision_translation_unvalidated": True,
        "recovered_at": arb_ev.get("called_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    _atomic_write_json(_ev_file, enriched_ev)
    _ev_sha = _sha256_bytes(_ev_file.read_bytes())

    rec = {
        "sub_id": target_id,
        "chunk_id": target_id,
        "state": "complete",
        "model_id": enriched_ev.get("model_id"),
        "recovery_mode": "TEXT_NUMERIC_ARBITRATION",
        "pdf_path": str(pdf_path) if pdf_path else None,
        "pdf_sha256": pdf_sha,
        "input_sha256": input_sha,
        "visual_source_sha256": eff_source_sha,
        "vision_evidence_path": str(_ev_file),
        "vision_evidence_sha256": _ev_sha,
        "page_numbers": [],
        "vision_schema_version": int(enriched_ev.get("schema_version") or 3),
        "original_validation_failure": enriched_ev.get("original_validation_failure"),
        "post_recovery_validation": enriched_ev.get("post_recovery_validation"),
        "mismatch_recovery_scope": scope,
        "arbitration_decisions": enriched_ev.get("arbitration_decisions") or [],
        "vision_translation_unvalidated": True,
        "output_path": str(out_path),
        "output_sha256": final_out_sha,
    }
    return rec, final_translation, eff_source_text


_UNCERTAIN_SEGMENTS_BLOCK_RE = re.compile(
    r"<<<UNCERTAIN_SEGMENTS_JSON>>>\s*(.*?)\s*<<<END_UNCERTAIN_SEGMENTS_JSON>>>",
    re.DOTALL,
)
_EDITORIAL_INSTRUCTION_RE = re.compile(
    r"^\s*(?:[（(]\s*(?:删除|删去|省略|移除|保留|无需修改|此处删除|该句删除)[^）)]*[）)]|"
    r"(?:DELETE_WHOLE_SENTENCE|删除该重复句|删除该句|删除此句|整句删除)\s*)\s*$",
    re.IGNORECASE,
)


def _contains_internal_placeholder_markers(text: str) -> bool:
    if not text:
        return False
    return any(mk in text for mk in _INTERNAL_ARTIFACT_MARKERS)


def _is_editorial_instruction_text(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    if _EDITORIAL_INSTRUCTION_RE.match(stripped):
        return True
    if stripped.startswith(("（删除", "(删除", "【删除", "注：", "说明：", "备注：")) and len(stripped) <= 40:
        return True
    return False


def _split_translation_and_uncertain_segments(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Separate normal Chinese translation text from trailing uncertain_segments JSON diagnostics."""
    text = raw_text or ""
    uncertain: list[dict[str, Any]] = []
    m = _UNCERTAIN_SEGMENTS_BLOCK_RE.search(text)
    if m:
        payload = m.group(1).strip()
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, list):
                uncertain = [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            if payload:
                uncertain = [{"raw_payload": payload, "status": "parse_error"}]
        text = (text[:m.start()] + text[m.end():]).strip()
    return text, uncertain


def _build_initial_translation_prompt(
    *,
    asset_name: str,
    chunk_id: str,
    output_path: Path,
    artifact_instruction: str,
    source_chunk: str,
    prior_diagnostic_hint: str = "",
    context_brief: str = "",
) -> str:
    hint_block = ""
    if prior_diagnostic_hint:
        hint_block = (
            "\nCRITICAL WARNING FROM PRIOR ATTEMPT FAILURE (DO NOT REPEAT THESE ERRORS):\n"
            f"{prior_diagnostic_hint}\n"
        )
    context_block = ""
    if context_brief and context_brief.strip():
        context_block = f"\n{context_brief.strip()}\n"
    return f"""[ROLE: TRANSLATOR] [TASK: COMPLETE ACADEMIC CHUNK TRANSLATION]
Translate the complete source chunk below into precise, natural Chinese academic language.

Non-negotiable rules:
- Translate or preserve EVERY supplied body line in order, including headings, author names, institutional affiliations, footnotes, dates, and acknowledgments. Do not omit or skip any supplied body paragraph or footnote.
- Preserve paragraph order, headings, logical relations, uncertainty and limitations.
- Preserve all scientific numeric values, effective digits, signs, units, variables, chemical formulae, subscripts/superscripts, equations, DOIs, and sample identifiers verbatim.
- When translating month names (e.g., January, October), write them in Chinese characters (一月、十月) rather than converting them into Arabic numerals.
- Preserve Figure/Table/Scheme/Equation identifiers and genuine scientific cross-references; apply the mandatory inline bibliographic citation policy below.
{BIBLIOGRAPHIC_CITATION_POLICY}
- Keep technical terms consistent with the PAPER CONTINUITY CONTEXT below. Retain standard acronyms where appropriate and translate their surrounding explanation.
- NEVER insert internal placeholders or diagnostic notes (such as '[原文无法辨认/需核验]', '[待确认]', '[原文片段位置存疑/需核验]', or '[原文在此处截断/需核验]') into the Chinese translation text.
- If any source span is unreadable or genuinely ambiguous due to PDF extraction damage: do NOT guess or invent replacement content, and do NOT emit placeholders in the translation body. Omit the unverifiable fragment/sentence from the Chinese translation and report it separately in a trailing `<<<UNCERTAIN_SEGMENTS_JSON>>> ... <<<END_UNCERTAIN_SEGMENTS_JSON>>>` JSON array block (e.g. `[{{"source_span": "...", "reason": "...", "status": "uncertain"}}]`).
- Output only the Chinese translation (plus the optional `<<<UNCERTAIN_SEGMENTS_JSON>>>` block if needed). Do not add commentary, a summary, or a preface.
{hint_block}{context_block}
Asset: {asset_name}
Chunk ID: {chunk_id}
Supervisor output: {output_path.resolve()} (do not write to this path)

{artifact_instruction}

SOURCE CHUNK BEGIN
{source_chunk}
SOURCE CHUNK END

Return the complete translation as your final assistant response, exactly as requested above. Do not use shell commands or write files.
"""


def _resolve_canonical_doi(
    paper_bundle_path: Path | None,
    *,
    bundle: dict[str, Any] | None = None,
    paper_context: dict[str, Any] | None = None,
) -> str | None:
    """Resolve canonical DOI from bundle, paper_context, or sibling source_context / run_manifest files."""
    candidates: list[Any] = [
        (bundle or {}).get("doi"),
        ((paper_context or {}).get("paper_meta") or {}).get("doi"),
    ]
    if paper_bundle_path is not None:
        search_files = [
            paper_bundle_path.parent / "source_context.json",
            paper_bundle_path.parent.parent / "source_context.json",
            paper_bundle_path.parent.parent / "run_manifest.json",
            paper_bundle_path.parent.parent / "translation" / "translation_context.json",
        ]
        for cand_file in search_files:
            if not cand_file.is_file():
                continue
            try:
                data = json.loads(cand_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            candidates.append(data.get("doi"))
            if isinstance(data.get("paper_meta"), dict):
                candidates.append(data["paper_meta"].get("doi"))
            if isinstance(data.get("selected_paper"), dict):
                candidates.append(data["selected_paper"].get("doi"))
    for raw in candidates:
        val = str(raw or "").strip()
        if val and val.upper() != "N/A" and re.match(r"^10\.\d{4,9}/\S+$", val):
            return val
    return None


def _require_context_brief(
    paper_context: dict[str, Any] | None,
    *,
    translation_dir: Path | None = None,
    context_translation_enabled: bool = False,
    asset_name: str = "body",
    is_session_continuation: bool = False,
    model_context_tokens: int | None = None,
    include_pending_conflicts: bool = False,
) -> str:
    """Validate local translation_context.json and render file-path-only glossary instruction; fail-closed if missing/unreadable."""
    ctx_path = (Path(translation_dir) / "translation_context.json") if translation_dir is not None else None
    loaded_ctx: dict[str, Any] | None = None
    if ctx_path is not None and ctx_path.is_file():
        try:
            loaded = json.loads(ctx_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("paper_meta"):
                loaded_ctx = loaded
            elif context_translation_enabled:
                raise RuntimeError(
                    f"[Context Translation Fail-Closed] Invalid translation_context.json (missing paper_meta) at {ctx_path}"
                )
        except (OSError, json.JSONDecodeError) as exc:
            if context_translation_enabled:
                raise RuntimeError(
                    f"[Context Translation Fail-Closed] Unreadable translation_context.json at {ctx_path}: {exc}"
                ) from exc
    elif context_translation_enabled:
        raise RuntimeError(
            f"[Context Translation Fail-Closed] Required translation_context.json is missing at {ctx_path or '<translation_dir=None>'}."
        )

    ctx = paper_context if (isinstance(paper_context, dict) and paper_context.get("paper_meta")) else loaded_ctx
    if context_translation_enabled and (not isinstance(ctx, dict) or not ctx.get("paper_meta")):
        raise RuntimeError(
            "[Context Translation Fail-Closed] Required translation_context.json / glossary is missing or invalid."
        )
    if not isinstance(ctx, dict) or not ctx.get("paper_meta"):
        return ""
    return render_context_brief(
        ctx,
        model_context_tokens=model_context_tokens,
        is_session_continuation=is_session_continuation,
        asset_name=asset_name,
        include_pending_conflicts=include_pending_conflicts,
        glossary_file_path=ctx_path.resolve() if (ctx_path is not None and ctx_path.is_file()) else None,
    )


def _collect_translation_anomalies_evidence(
    *,
    source_text: str,
    translated_body: str,
    translated_captions: str,
    canonical_doi: str | None,
    pdf_tail_adj: dict[str, Any] | None,
) -> str:
    """Collect programmatic anomaly evidence for Reviewer without mutating source or body text."""
    evidence_lines: list[str] = []

    if canonical_doi:
        doi_re = re.compile(r"10\.\d{4,9}/[^\s\]\)>,;\"'<>]+")
        mismatched: list[str] = []
        for label, txt in (("source_text", source_text), ("translated_body", translated_body)):
            for found in doi_re.findall(txt or ""):
                cleaned = found.rstrip(".,;:)")
                if cleaned != canonical_doi and cleaned not in mismatched:
                    mismatched.append(f"{label}: '{cleaned}' (canonical: '{canonical_doi}')")
        if mismatched:
            evidence_lines.append("- DOI Mismatch Evidence (verify against canonical DOI and issue REPLACE if wrong in Chinese translation):")
            for item in mismatched[:8]:
                evidence_lines.append(f"  * {item}")

    adj = pdf_tail_adj or {}
    suspected = adj.get("suspected_spans") or []
    judgments = adj.get("judgments") or []
    jmap = {
        str(j.get("span_id") or ""): j
        for j in judgments
        if isinstance(j, dict)
    }
    if suspected:
        evidence_lines.append("- PDF Margin/Tail Vision Evidence (program did NOT delete these from source; Reviewer must adjudicate and issue DELETE/REPLACE if polluted in Chinese translation):")
        for sp in suspected[:10]:
            sid = str(sp.get("span_id") or "")
            j = jmap.get(sid) or {}
            decision = str(j.get("decision") or "UNADJUDICATED")
            reason = str(j.get("reason") or "")
            snippet = str(sp.get("text") or "").replace("\n", " / ")[:160]
            evidence_lines.append(
                f"  * [{sid} page={sp.get('page_number')} vision={decision}] '{snippet}' ({reason})"
            )

    artifact_hits: list[str] = []
    for label, txt in (("translated_body", translated_body), ("translated_captions", translated_captions)):
        for line in (txt or "").splitlines():
            s = line.strip()
            if not s:
                continue
            if (
                _contains_internal_placeholder_markers(s)
                or _is_editorial_instruction_text(s)
                or _contains_patch_protocol_markers(s)
            ):
                artifact_hits.append(f"  * [{label}] {s[:180]}")
    if artifact_hits:
        evidence_lines.append("- Detected Internal Placeholders / Editorial Notes / Patch Residue (MUST be flagged as REPLACE or DELETE):")
        evidence_lines.extend(artifact_hits[:12])

    return "\n".join(evidence_lines)


_PATCH_BLOCK_RE = re.compile(
    r"<<<PATCH_START>>>\s*<<<FIND>>>\n?(.*?)\n?<<<REPLACE>>>\n?(.*?)\n?<<<PATCH_END>>>",
    re.DOTALL,
)
_PATCH_PROTOCOL_MARKERS = ("<<<PATCH_START>>>", "<<<PATCH_END>>>", "<<<FIND>>>", "<<<REPLACE>>>")


def _contains_patch_protocol_markers(text: str) -> bool:
    return any(mk in (text or "") for mk in _PATCH_PROTOCOL_MARKERS)


def _apply_surgical_patches(base_draft: str, worker_output: str) -> tuple[str, int]:
    """Apply <<<FIND>>>/<<<REPLACE>>> patch blocks to base_draft atomically (all-or-nothing).
    If PATCH markers are malformed, any FIND block fails to match, or patch markers remain,
    reject the entire patch set and preserve base_draft with count 0.
    """
    if not base_draft:
        return worker_output, 0
    if not _contains_patch_protocol_markers(worker_output):
        return base_draft, 0
    matches = list(_PATCH_BLOCK_RE.finditer(worker_output or ""))
    if not matches:
        return base_draft, 0
    # Ensure no stray/unclosed patch markers exist outside matched blocks
    outside = _PATCH_BLOCK_RE.sub("", worker_output or "")
    if _contains_patch_protocol_markers(outside):
        return base_draft, 0

    patched = base_draft
    applied = 0
    for m in matches:
        find_text = m.group(1)
        replace_text = m.group(2)
        if not find_text or _contains_patch_protocol_markers(replace_text):
            return base_draft, 0
        if find_text in patched:
            patched = patched.replace(find_text, replace_text, 1)
            applied += 1
        elif find_text.strip() and find_text.strip() in patched:
            patched = patched.replace(find_text.strip(), replace_text.strip(), 1)
            applied += 1
        else:
            # All-or-nothing: any single FIND mismatch aborts the entire patch transaction
            return base_draft, 0
    if applied != len(matches) or _contains_patch_protocol_markers(patched):
        return base_draft, 0
    return patched, applied


_LOCALIZED_REPAIRABLE_CODES = frozenset({
    "DOI_MISMATCH",
    "PLACEHOLDER_MISMATCH",
    "NUMERIC_MISMATCH",
    "CHEMICAL_FORMULA_MISMATCH",
    "IDENTIFIER_MISMATCH",
})


def _attempt_deterministic_local_repair(
    source_chunk: str,
    candidate_text: str,
    validation: Any,
    protection_manifest: Any = None,
) -> tuple[str, list[str]]:
    """Attempt strictly deterministic, zero-token local repair for uniquely resolvable DOI or placeholder errors.
    Never guesses DOI suffixes, never strips suffixes generically, and never auto-deletes numeric/chemical tokens.
    """
    from scripts.translation_validator import DOI_VALIDATION_ENABLED, PLACEHOLDER_VALIDATION_ENABLED

    if not DOI_VALIDATION_ENABLED and not PLACEHOLDER_VALIDATION_ENABLED:
        return candidate_text, []
    if not candidate_text or validation is None:
        return candidate_text, []
    repaired = candidate_text
    applied: list[str] = []

    # 1. Deterministic placeholder whitespace recovery (e.g. '⟦ P01 ⟧' -> '⟦P01⟧' or original_text)
    if protection_manifest is not None and getattr(protection_manifest, "items", None):
        for item in protection_manifest.items:
            pid = getattr(item, "placeholder_id", "")
            orig = getattr(item, "original_text", "")
            if not pid or not orig:
                continue
            inner = pid.strip("⟦⟧")
            spaced_pat = re.compile(rf"⟦\s*{re.escape(inner)}\s*⟧")
            if pid not in repaired and orig not in repaired:
                matches = list(spaced_pat.finditer(repaired))
                if len(matches) == 1:
                    repaired = spaced_pat.sub(pid, repaired, count=1)
                    applied.append(f"placeholder_whitespace:{pid}")

    # 2. Deterministic DOI_MISMATCH recovery (only when uniquely resolvable)
    doi_mismatches = getattr(validation, "doi_mismatches", None) or {}
    missing_dois = list(doi_mismatches.get("missing") or [])
    extra_dois = list(doi_mismatches.get("extra") or [])
    if len(missing_dois) == 1 and extra_dois:
        target_doi = missing_dois[0]
        # Verify target_doi is uniquely confirmed in source_chunk or manifest
        in_source = source_chunk.count(target_doi) == 1
        in_manifest = bool(
            protection_manifest is not None
            and any(
                getattr(it, "entity_type", "") == "doi" and getattr(it, "original_text", "") == target_doi
                for it in (getattr(protection_manifest, "items", None) or [])
            )
        )
        if in_source or in_manifest:
            # Case A: whitespace-split DOI in candidate_text (e.g. '10.1038/s41586 026 11282 0.1')
            parts = re.split(r"[-./]", target_doi)
            if len(parts) >= 3:
                ws_pat = re.compile(r"[-./\s]+".join(re.escape(p) for p in parts))
                ws_matches = [m for m in ws_pat.finditer(repaired) if m.group(0) != target_doi]
                if len(ws_matches) == 1:
                    m = ws_matches[0]
                    repaired = repaired[:m.start()] + target_doi + repaired[m.end():]
                    applied.append(f"doi_whitespace:{m.group(0)}->{target_doi}")
            # Case B: exact single extra_doi in candidate_text that is a strict whitespace-free corruption
            if not applied and len(extra_dois) == 1:
                ext = extra_dois[0]
                if re.sub(r"\s+", "", ext) == target_doi and repaired.count(ext) == 1:
                    repaired = repaired.replace(ext, target_doi, 1)
                    applied.append(f"doi_exact:{ext}->{target_doi}")

    return repaired, applied


def _decide_translation_recovery_action(
    *,
    validation: Any,
    candidate_text: str,
    remote_state: str | None,
) -> str:
    """Classify translation failure into differentiated recovery action."""
    quality_status = getattr(validation, "quality_status", "TRANSLATION_ERROR")
    if quality_status == "SOURCE_UNCERTAIN":
        return "NEEDS_REVIEW"
    reason_code = _validation_reason_code(validation)
    if (
        remote_state == "completed"
        and len((candidate_text or "").strip()) >= 80
        and reason_code in _LOCALIZED_REPAIRABLE_CODES
    ):
        return "TARGETED_PATCH_REPAIR"
    return "FULL_CHUNK_RETRANSLATION"


def _build_repair_translation_prompt(
    *,
    asset_name: str,
    chunk_id: str,
    output_path: Path,
    artifact_instruction: str,
    source_chunk: str,
    candidate_draft: str,
    validation: TranslationValidationResult,
    repair_round: int,
    context_brief: str = "",
) -> str:
    context_block = f"\n{context_brief.strip()}\n" if (context_brief and context_brief.strip()) else ""
    return f"""[ROLE: TRANSLATOR] [TASK: TARGETED TRANSLATION REPAIR (ROUND {repair_round})]
Your task is to make surgical repairs ONLY to the problematic lines/sentences in the previous Chinese translation below. Do NOT re-translate or duplicate unaffected paragraphs or captions.

Exact validation failures detected in the previous draft:
{validation.format_repair_instructions()}
{context_block}
Non-negotiable repair rules:
- Compare the SOURCE CHUNK against the PREVIOUS DRAFT carefully and fix EVERY listed issue.
- For CLEAR_ERROR issues (unambiguous translation errors): revise ONLY the problematic complete Chinese sentence(s).
- For UNCERTAIN_DELETE issues (ambiguous structure/configuration/quantity/condition or incomplete source extraction where fixing would require guessing): DELETE the ENTIRE problematic Chinese sentence (set <<<REPLACE>>> to empty). NEVER delete only one number/variable/phrase, NEVER guess a replacement, and NEVER ask the user to verify. Check that surrounding sentences remain grammatically coherent after deletion.
- Restore omitted scientific numeric values, percentages, units, DOI strings, sample identifiers, and Figure/Table/Equation identifiers verbatim. Do NOT restore omitted inline bibliographic citation markers.
{BIBLIOGRAPHIC_CITATION_POLICY}
- Keep scientific notation in the exact source format (e.g., '8.94 × 10^-7' rather than rewriting to '8.94e-7'). NEVER insert or retain internal placeholders or diagnostic notes such as '[原文无法辨认/需核验]' or '[待确认]' in the Chinese translation; if a garbled/unverifiable source fragment makes a sentence unreliable, delete the entire problematic sentence instead of leaving placeholders.
- If any source span remains unverifiable, report it separately in a trailing `<<<UNCERTAIN_SEGMENTS_JSON>>> ... <<<END_UNCERTAIN_SEGMENTS_JSON>>>` JSON array block rather than inside the Chinese text.
- Remove any duplicated figure caption or duplicated numeric token if it was accidentally repeated.
- Translate every untranslated English prose span into natural Chinese academic language (do not leave English body/caption paragraphs untranslated).
- Prefer outputting surgical patch blocks covering ONLY the lines/paragraphs that need fixing:
  <<<PATCH_START>>>
  <<<FIND>>>
  exact substring copied verbatim from PREVIOUS DRAFT
  <<<REPLACE>>>
  corrected Chinese text (or empty to delete an UNCERTAIN_DELETE complete sentence)
  <<<PATCH_END>>>
  (If more than half of the draft is missing or corrupted, output the complete corrected Chinese translation instead.)
- Do not add commentary, apologies, or a preface.

Asset: {asset_name}
Chunk ID: {chunk_id}
Supervisor output: {output_path.resolve()} (do not write to this path)

{artifact_instruction}

SOURCE CHUNK BEGIN
{source_chunk}
SOURCE CHUNK END

PREVIOUS DRAFT BEGIN
{candidate_draft}
PREVIOUS DRAFT END

Return ONLY the surgical patch block(s) (or complete corrected Chinese translation if severely truncated) as your final assistant response. Do not use shell commands or write files.
"""


def _save_failed_translation_diagnostic(
    *,
    diagnostics_root: Path,
    chunk_id: str,
    attempt_seq: int,
    attempt_kind: str,
    model_id: str,
    job_id: str | None,
    session_id: str | None,
    remote_state: str | None,
    remote_error: str | None,
    candidate_text: str,
    validation: TranslationValidationResult,
    usage: dict | None,
    next_action: str,
    source_chunk: str | None = None,
    error_category: str | None = None,
) -> Path:
    safe_model = re.sub(r"[^A-Za-z0-9_.-]", "_", str(model_id or "unknown"))
    chunk_diag_dir = diagnostics_root / chunk_id
    chunk_diag_dir.mkdir(parents=True, exist_ok=True)
    if source_chunk is not None:
        src_diag_path = chunk_diag_dir / "source_chunk.txt"
        if not src_diag_path.is_file():
            _atomic_write_text(src_diag_path, source_chunk)
    stem = f"attempt_{attempt_seq:02d}_{attempt_kind}_{safe_model}"
    draft_path = chunk_diag_dir / f"{stem}.zh.md"
    report_path = chunk_diag_dir / f"{stem}.validation.json"
    if candidate_text:
        _atomic_write_text(draft_path, candidate_text)
    _atomic_write_json(
        report_path,
        {
            "chunk_id": chunk_id,
            "attempt_seq": attempt_seq,
            "attempt_kind": attempt_kind,
            "model_id": model_id,
            "job_id": job_id,
            "session_id": session_id,
            "remote_state": remote_state,
            "remote_error": remote_error,
            "error_category": error_category,
            "output_exists": bool(candidate_text.strip()),
            "candidate_draft_path": str(draft_path) if candidate_text else None,
            "source_chunk_path": str(chunk_diag_dir / "source_chunk.txt") if source_chunk is not None else None,
            "validation": (
                validation.to_dict()
                if validation is not None
                else {"is_valid": False, "reason_code": "VALIDATION_MISSING", "summary": "validation result missing (None)"}
            ),
            "usage": usage if isinstance(usage, dict) else {},
            "next_action": next_action,
            "recorded_at": datetime.now().astimezone().isoformat(),
        },
    )
    return report_path


def _split_oversized_table_or_line_block(para: str, max_chars: int) -> list[str]:
    """Split an oversized table block between complete rows first, and cell boundaries only when a single row exceeds max_chars."""
    rows = [ln.strip() for ln in para.splitlines() if ln.strip()]
    units: list[str] = []
    for row in rows:
        if len(row) <= max_chars:
            units.append(row)
            continue
        # Single row exceeds max_chars: split at complete cell boundaries (' | ') or clause delimiters
        cells = [c.strip() for c in re.split(r"\s*\|\s*", row) if c.strip()] if " | " in row else [row]
        cur_row = ""
        for cell in cells:
            sep = " | " if cur_row else ""
            if cur_row and len(cur_row) + len(sep) + len(cell) > max_chars:
                units.append(cur_row)
                cur_row = cell
            elif len(cell) > max_chars:
                if cur_row:
                    units.append(cur_row)
                    cur_row = ""
                sub_parts = [p.strip() for p in re.split(r"(?<=[;；,，])\s+", cell) if p.strip()]
                cur_part = ""
                for part in sub_parts:
                    if cur_part and len(cur_part) + 1 + len(part) > max_chars:
                        units.append(cur_part)
                        cur_part = part
                    else:
                        cur_part = f"{cur_part} {part}".strip() if cur_part else part
                if cur_part:
                    units.append(cur_part)
            else:
                cur_row = f"{cur_row}{sep}{cell}" if cur_row else cell
        if cur_row:
            units.append(cur_row)
    return units or [para]


def _split_chunk_semantically(source_chunk: str, max_chars: int = 1800) -> list[str]:
    """Split a failed translation chunk along paragraph, table-row, or sentence boundaries without breaking rows or formulas."""
    text = (source_chunk or "").strip()
    if not text:
        return []
    raw_paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    units: list[str] = []
    for para in raw_paras:
        if len(para) <= max_chars:
            units.append(para)
            continue
        # Table-aware fast path: keep complete table rows intact when paragraph has multi-row/pipe table structure
        if " | " in para or ("\n" in para and para.count("\n") >= 2 and all(len(ln) < max_chars for ln in para.splitlines())):
            row_units = _split_oversized_table_or_line_block(para, max_chars)
            cur_group = ""
            for ru in row_units:
                if cur_group and len(cur_group) + 1 + len(ru) > max_chars:
                    units.append(cur_group)
                    cur_group = ru
                else:
                    cur_group = f"{cur_group}\n{ru}".strip() if cur_group else ru
            if cur_group:
                units.append(cur_group)
            continue
        # Split long paragraphs only at top-level sentence boundaries (outside parentheses)
        sentences: list[str] = []
        buf: list[str] = []
        depth = 0
        for token in re.split(r"(\s+)", para):
            buf.append(token)
            depth += token.count("(") - token.count(")")
            if depth < 0:
                depth = 0
            if depth == 0 and not token.isspace() and re.search(r"[.!?。！？][\"'”’\)\]]*$", token):
                cur = "".join(buf).strip()
                if cur:
                    sentences.append(cur)
                buf = []
        tail = "".join(buf).strip()
        if tail:
            sentences.append(tail)
        if not sentences:
            units.extend(_split_oversized_table_or_line_block(para, max_chars))
        else:
            cur_group = ""
            for sent in sentences:
                if len(sent) > max_chars:
                    if cur_group:
                        units.append(cur_group)
                        cur_group = ""
                    units.extend(_split_oversized_table_or_line_block(sent, max_chars))
                    continue
                if cur_group and len(cur_group) + 1 + len(sent) > max_chars:
                    units.append(cur_group)
                    cur_group = sent
                else:
                    cur_group = f"{cur_group} {sent}".strip() if cur_group else sent
            if cur_group:
                units.append(cur_group)

    sub_chunks: list[str] = []
    cur_pack = ""
    for unit in units:
        # Never split mid-sentence across PDF page-break / paragraph-break artifacts
        cur_stripped = cur_pack.rstrip()
        cur_check = re.sub(r"(?:\n+## --- Page \d+ ---\s*)+$", "", cur_stripped).rstrip()
        mid_sentence_open = bool(
            cur_check
            and (
                not re.search(r"[.!?。！？][\"'”’\)\]]*(?:\d+(?:[-–,]\d+)*)?$", cur_check)
                or re.match(r"^(?:## --- Page \d+ ---\s*\n+)*[a-z]", unit.lstrip())
                or re.match(r"^(?:## --- Page \d+ ---\s*)$", unit.strip())
            )
        )
        if cur_pack and len(cur_pack) + 2 + len(unit) > max_chars and not mid_sentence_open:
            sub_chunks.append(cur_pack)
            cur_pack = unit
        else:
            cur_pack = f"{cur_pack}\n\n{unit}".strip() if cur_pack else unit
    if cur_pack:
        sub_chunks.append(cur_pack)
    return sub_chunks


def _recover_chunk_fine_grained(
    *,
    project_root: str,
    asset_name: str,
    chunk_id: str,
    source_chunk: str,
    input_sha: str,
    output_path: Path,
    diagnostics_root: Path,
    ordered_candidates: list[dict],
    slot_scope: str,
    catalog_source: str,
    allow_over_limit: bool,
    timeout_seconds: int,
    attempt_history: list[dict],
    repair_count: int,
    paper_context: dict | None = None,
    context_translation_enabled: bool = False,
    translation_dir: Path | None = None,
    canonical_doi: str | None = None,
    source_recovery_required_out: list[dict] | None = None,
    force_pdf_vision: bool = False,
    force_vision_validation: Any = None,
) -> dict | None:
    """Recover a failed chunk by splitting into semantic sub-chunks, reusing completed ones, and validating the reassembly."""
    sub_chunks = _split_chunk_semantically(source_chunk, max_chars=1800)
    if len(sub_chunks) <= 1:
        return None

    chunk_diag_dir = diagnostics_root / chunk_id
    sub_dir = chunk_diag_dir / "subchunks"
    sub_dir.mkdir(parents=True, exist_ok=True)
    sub_progress_path = chunk_diag_dir / "subchunks_progress.json"

    existing_sub_map: dict[str, dict] = {}
    if sub_progress_path.is_file():
        try:
            saved = json.loads(sub_progress_path.read_text(encoding="utf-8"))
            for item in saved.get("subchunks") or []:
                if isinstance(item, dict) and item.get("sub_id"):
                    existing_sub_map[str(item["sub_id"])] = item
        except Exception:
            existing_sub_map = {}

    from scripts.scientific_protection import protect_high_risk_identifiers
    bundle_p = output_path.parent.parent.parent / "full_paper_bundle.json"
    canon_doi = canonical_doi or _resolve_canonical_doi(bundle_p, paper_context=paper_context)
    sub_ctx_brief = _require_context_brief(
        paper_context,
        translation_dir=translation_dir or output_path.parent.parent,
        context_translation_enabled=context_translation_enabled,
        asset_name=asset_name,
    )

    print(
        f"  [细粒度恢复] {asset_name} 块 ({chunk_id}) 整块翻译未通过，拆分为 {len(sub_chunks)} 个语义子块逐一恢复..."
    )
    sub_records: list[dict] = []
    sub_outputs: list[str] = []
    effective_sources: list[str] = []
    any_vision_recovered = False
    pdf_path = output_path.parent.parent.parent / "paper.pdf"

    from scripts.pdf_vision_fallback import (
        detect_pdf_extraction_corruption,
        recover_subchunk_via_pdf_vision,
    )

    def _try_vision_recovery(
        cur_sub_id: str,
        cur_sub_text: str,
        cur_sub_sha: str,
        cur_out_path: Path,
        *,
        original_validation: Any = None,
        failure_out: dict[str, Any] | None = None,
        candidate_translation: str | None = None,
    ) -> tuple[dict | None, str | None, str | None]:
        trigger_reason = (
            f"数值校验失败 ({_validation_reason_code(original_validation)})"
            if original_validation is not None
            else "局部 PDF 提取异常"
        )
        print(f"    [视觉回退] {cur_sub_id} {trigger_reason}，启动强制 PDF 视觉恢复...")
        return _attempt_chunk_pdf_vision_recovery(
            project_root=Path(project_root),
            pdf_path=pdf_path,
            target_id=cur_sub_id,
            source_text=cur_sub_text,
            input_sha=cur_sub_sha,
            out_path=cur_out_path,
            evidence_dir=sub_dir,
            context_brief=sub_ctx_brief,
            original_validation=original_validation,
            failure_out=failure_out,
            candidate_translation=(
                candidate_translation if candidate_translation is not None else best_sub_zh
            ),
        )

    for sub_idx, sub_text in enumerate(sub_chunks, start=1):
        sub_sha = _sha256_bytes(sub_text.encode("utf-8"))
        sub_id = f"{chunk_id}__sub_{sub_idx:02d}_{sub_sha[:8]}"
        sub_out_path = sub_dir / f"{sub_id}.zh.md"
        sub_prog_tmp = sub_dir / f"{sub_id}.progress.json"
        vision_ev_path = sub_dir / f"{sub_id}.vision_recovery.json"

        effective_sub_src = sub_text
        used_vision_ev = False
        vis_saved: dict | None = None
        old_sub = existing_sub_map.get(sub_id)
        current_pdf_sha = _sha256_file(pdf_path) if pdf_path.is_file() else None
        if vision_ev_path.is_file() and old_sub and old_sub.get("state") == "complete":
            try:
                ev_bytes = vision_ev_path.read_bytes()
                expected_ev_sha = str(old_sub.get("vision_evidence_sha256") or "")
                expected_output_sha = str(old_sub.get("output_sha256") or "")
                current_output_sha = _sha256_file(sub_out_path) if sub_out_path.is_file() else None
                vis_cand = json.loads(ev_bytes.decode("utf-8"))
                vis_src_cand = str(vis_cand.get("visual_source_transcription") or "").strip()
                if (
                    expected_ev_sha
                    and _sha256_bytes(ev_bytes) == expected_ev_sha
                    and expected_output_sha
                    and current_output_sha == expected_output_sha
                    and vis_cand.get("final_translation_sha256") == expected_output_sha
                    and vis_cand.get("pdf_sha256") == current_pdf_sha
                    and current_pdf_sha
                    and vis_cand.get("original_pymupdf_sha256") == sub_sha
                    and vis_src_cand
                    and vis_cand.get("visual_source_sha256") == _sha256_bytes(vis_src_cand.encode("utf-8"))
                ):
                    scope_info = vis_cand.get("mismatch_recovery_scope") or {}
                    effective_sub_src = (
                        sub_text
                        if scope_info and scope_info.get("source_target_span") != [0, len(sub_text)]
                        else vis_src_cand
                    )
                    used_vision_ev = True
                    vis_saved = vis_cand
            except Exception:
                pass
        if (
            old_sub
            and old_sub.get("state") == "complete"
            and old_sub.get("input_sha256") == sub_sha
            and sub_out_path.is_file()
            and _sha256_bytes(sub_out_path.read_bytes()) == old_sub.get("output_sha256")
        ):
            cached_zh = sub_out_path.read_text(encoding="utf-8", errors="replace").strip()
            _, corrupt_reasons = detect_pdf_extraction_corruption(sub_text, cached_zh)
            has_unreadable = (
                "TRANSLATION_UNREADABLE_MARKER" in corrupt_reasons
                or "右端截断" in cached_zh
                or "以下为可辨认" in cached_zh
                or "⟦裁切⟧" in cached_zh
                or "原文在此处截断" in cached_zh
                or "截断边界" in cached_zh
                or ">>>" in cached_zh
            )
            if cached_zh and (used_vision_ev or not force_pdf_vision) and (used_vision_ev or not has_unreadable) and (used_vision_ev or _is_validation_valid(validate_translation_chunk(effective_sub_src, cached_zh))):
                print(f"    [子块复用] {sub_id} ({sub_idx}/{len(sub_chunks)}) 证据与输出 SHA 已核对，直接复用。")
                sub_records.append(old_sub)
                sub_outputs.append(cached_zh)
                effective_sources.append(effective_sub_src)
                if used_vision_ev:
                    any_vision_recovered = True
                continue

        sub_success: dict | None = None
        sub_zh_text: str | None = None
        best_sub_cand: dict | None = None
        best_sub_zh: str | None = None
        best_sub_val: Any = None
        best_sub_manifest: dict | None = None
        sub_numeric_failure: Any = None
        sub_vision_failure: dict[str, Any] = {}
        sub_vision_attempted = False

        is_corrupt_src, _ = detect_pdf_extraction_corruption(sub_text)
        if is_corrupt_src or used_vision_ev:
            pass
        if used_vision_ev and vis_saved:
            from scripts.pdf_vision_fallback import strip_vision_markers
            vis_zh_saved = strip_vision_markers(str(vis_saved.get("visual_translation_zh") or ""))
            saved_scope = vis_saved.get("mismatch_recovery_scope")
            if saved_scope is not None and not _scope_covers_entire_source(saved_scope, sub_text):
                # A localized visual translation cannot reconstruct untouched text when the full
                # patched output file is missing; a whole-subchunk span is safe to reuse.
                used_vision_ev = False
                vis_saved = None
            elif vis_zh_saved:
                _atomic_write_text(sub_out_path, vis_zh_saved + "\n")
                _saved_pages = list(vis_saved.get("page_numbers") or [])
                if not _saved_pages and isinstance(vis_saved.get("region"), dict) and vis_saved["region"].get("page_number"):
                    _saved_pages = [int(vis_saved["region"]["page_number"])]
                sub_success = {
                    "sub_id": sub_id,
                    "state": "complete",
                    "model_id": vis_saved.get("model_id"),
                    "recovery_mode": "PDF_VISION_FALLBACK",
                    "input_sha256": sub_sha,
                    "visual_source_sha256": vis_saved.get("visual_source_sha256"),
                    "vision_evidence_path": str(vision_ev_path),
                    "vision_evidence_sha256": _sha256_bytes(vision_ev_path.read_bytes()),
                    "page_numbers": _saved_pages,
                    "vision_schema_version": int(vis_saved.get("schema_version") or 1),
                    "output_path": str(sub_out_path),
                    "output_sha256": _sha256_bytes(sub_out_path.read_bytes()),
                }
                sub_zh_text = vis_zh_saved
                any_vision_recovered = True
                print(f"    [子块复用] {sub_id} ({sub_idx}/{len(sub_chunks)}) 复用已验证视觉恢复证据。")
        if sub_success is None and (force_pdf_vision or (is_corrupt_src and pdf_path.is_file())):
            if force_pdf_vision:
                # A parent numeric mismatch already requires visual source recovery; text-only subchunk success is not an acceptable fallback.
                sub_numeric_failure = force_vision_validation
                sub_vision_attempted = True
            vis_rec, vis_zh, vis_src = _try_vision_recovery(
                sub_id,
                sub_text,
                sub_sha,
                sub_out_path,
                original_validation=force_vision_validation if force_pdf_vision else None,
                failure_out=sub_vision_failure,
            )
            if vis_rec and vis_zh and vis_src:
                sub_success = vis_rec
                sub_zh_text = vis_zh
                effective_sub_src = (
                    vis_src
                    if not vis_rec.get("mismatch_recovery_scope")
                    or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                    else sub_text
                )
                any_vision_recovered = True

        for cand_idx, cand in ([] if sub_success is not None or force_pdf_vision else enumerate(ordered_candidates, start=1)):
            model_id = cand["model_id"]
            blocked, rem_s, _ = _is_model_temporarily_unavailable(model_id)
            if blocked and rem_s > 0:
                continue

            attempt_sig = _sha256_bytes(f"{sub_sha}:sub:{cand_idx}:{model_id}".encode("utf-8"))
            protected_sub, sub_manifest = protect_high_risk_identifiers(
                sub_text, chunk_id=sub_id, attempt_id=attempt_sig, canonical_doi=canon_doi
            )
            sub_attempt_id = new_attempt_id()
            artifact_instruction = worker_artifact_instruction(
                role="translator", model_id=model_id,
                input_signature=attempt_sig, final_path=sub_out_path,
                attempt_id=sub_attempt_id,
            )
            prompt = _build_initial_translation_prompt(
                asset_name=asset_name,
                chunk_id=sub_id,
                output_path=sub_out_path,
                artifact_instruction=artifact_instruction,
                source_chunk=protected_sub,
                context_brief=sub_ctx_brief,
            )
            print(f"    [子块翻译] {sub_id} ({sub_idx}/{len(sub_chunks)}) | 模型={model_id} | len={len(sub_text)}")
            outcome = _execute_translation_attempt(
                project_root=project_root,
                asset_name=asset_name,
                chunk_id=sub_id,
                source_chunk=sub_text,
                source_input_sha=sub_sha,
                attempt_input_sig=attempt_sig,
                output_path=sub_out_path,
                progress_path=sub_prog_tmp,
                new_records=[],
                candidate=cand,
                attempt_index=cand_idx,
                attempt_kind="subchunk_initial",
                repair_round=0,
                worker_slot=f"translator_{asset_name}_{sub_id}_{slot_scope}",
                prompt=prompt,
                catalog_source=catalog_source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=timeout_seconds,
                active_resume=None,
                protection_manifest=sub_manifest,
                attempt_id=sub_attempt_id,
            )
            cand_zh = (outcome.get("candidate_text") or "").strip()
            val = outcome.get("validation")
            if _is_numeric_validation_failure(val):
                sub_numeric_failure = val
                sub_vision_attempted = True
                vis_rec, vis_zh, vis_src = _try_vision_recovery(
                    sub_id,
                    sub_text,
                    sub_sha,
                    sub_out_path,
                    original_validation=val,
                    failure_out=sub_vision_failure,
                    candidate_translation=cand_zh,
                )
                if vis_rec and vis_zh and vis_src:
                    sub_success = vis_rec
                    sub_zh_text = vis_zh
                    effective_sub_src = (
                        vis_src
                        if not vis_rec.get("mismatch_recovery_scope")
                        or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                        else sub_text
                    )
                    any_vision_recovered = True
                # Once numerical validation fails, this subchunk cannot fall back to text-only repair.
                break
            if outcome.get("valid") and sub_out_path.is_file():
                sub_zh_text = sub_out_path.read_text(encoding="utf-8", errors="replace").strip()
                sub_success = {
                    "sub_id": sub_id,
                    "state": "complete",
                    "model_id": model_id,
                    "input_sha256": sub_sha,
                    "output_path": str(sub_out_path),
                    "output_sha256": _sha256_bytes(sub_out_path.read_bytes()),
                }
                break
            if outcome.get("remote_state") == "completed" and cand_zh:
                rep_zh, det_rep = _attempt_deterministic_local_repair(sub_text, cand_zh, val, sub_manifest)
                if det_rep:
                    recheck_rep = validate_translation_chunk(sub_text, rep_zh)
                    if _is_validation_valid(recheck_rep):
                        _atomic_write_text(sub_out_path, rep_zh.strip() + "\n")
                        sub_zh_text = rep_zh.strip()
                        sub_success = {
                            "sub_id": sub_id,
                            "state": "complete",
                            "model_id": model_id,
                            "input_sha256": sub_sha,
                            "output_path": str(sub_out_path),
                            "output_sha256": _sha256_bytes(sub_out_path.read_bytes()),
                            "deterministic_repairs": det_rep,
                        }
                        break
                    cand_zh = rep_zh
                    val = recheck_rep
                if _is_numeric_validation_failure(val):
                    sub_numeric_failure = val
                    sub_vision_attempted = True
                    vis_rec, vis_zh, vis_src = _try_vision_recovery(
                        sub_id,
                        sub_text,
                        sub_sha,
                        sub_out_path,
                        original_validation=val,
                        failure_out=sub_vision_failure,
                        candidate_translation=rep_zh,
                    )
                    if vis_rec and vis_zh and vis_src:
                        sub_success = vis_rec
                        sub_zh_text = vis_zh
                        effective_sub_src = (
                            vis_src
                            if not vis_rec.get("mismatch_recovery_scope")
                            or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                            else sub_text
                        )
                        any_vision_recovered = True
                    break
                if best_sub_zh is None:
                    best_sub_cand = cand
                    best_sub_zh = cand_zh
                    best_sub_val = val
                    best_sub_manifest = sub_manifest
            elif _is_numeric_validation_failure(val) and sub_numeric_failure is None:
                sub_numeric_failure = val

        if sub_success is None and sub_numeric_failure is None and best_sub_zh and best_sub_val is not None:
            repair_cands = [c for c in ordered_candidates if not _is_model_temporarily_unavailable(c["model_id"])[0]][:2]
            for rep_idx, rep_cand in enumerate(repair_cands, start=1):
                rep_model_id = rep_cand["model_id"]
                rep_sig = _sha256_bytes(f"{sub_sha}:subrep:{rep_idx}:{rep_model_id}".encode("utf-8"))
                protected_sub, sub_manifest = protect_high_risk_identifiers(
                    sub_text, chunk_id=sub_id, attempt_id=rep_sig, canonical_doi=canon_doi
                )
                sub_repair_attempt_id = new_attempt_id()
                artifact_instruction = worker_artifact_instruction(
                    role="translator", model_id=rep_model_id,
                    input_signature=rep_sig, final_path=sub_out_path,
                    attempt_id=sub_repair_attempt_id,
                )
                rep_prompt = _build_repair_translation_prompt(
                    asset_name=asset_name,
                    chunk_id=sub_id,
                    output_path=sub_out_path,
                    artifact_instruction=artifact_instruction,
                    source_chunk=protected_sub,
                    candidate_draft=best_sub_zh,
                    validation=best_sub_val,
                    repair_round=1,
                    context_brief=sub_ctx_brief,
                )
                print(f"    [子块修复] {sub_id} ({sub_idx}/{len(sub_chunks)}) | 模型={rep_model_id}")
                rep_outcome = _execute_translation_attempt(
                    project_root=project_root,
                    asset_name=asset_name,
                    chunk_id=sub_id,
                    source_chunk=sub_text,
                    source_input_sha=sub_sha,
                    attempt_input_sig=rep_sig,
                    output_path=sub_out_path,
                    progress_path=sub_prog_tmp,
                    new_records=[],
                    candidate=rep_cand,
                    attempt_index=rep_idx,
                    attempt_kind="subchunk_repair",
                    repair_round=1,
                    worker_slot=f"translator_{asset_name}_{sub_id}_rep_{slot_scope}",
                    prompt=rep_prompt,
                    catalog_source=catalog_source,
                    allow_over_limit=allow_over_limit,
                    timeout_seconds=timeout_seconds,
                    active_resume=None,
                    base_draft_for_patch=best_sub_zh,
                    protection_manifest=sub_manifest,
                    attempt_id=sub_repair_attempt_id,
                )
                rep_val = rep_outcome.get("validation")
                if _is_numeric_validation_failure(rep_val):
                    sub_numeric_failure = rep_val
                    sub_vision_attempted = True
                    vis_rec, vis_zh, vis_src = _try_vision_recovery(
                        sub_id,
                        sub_text,
                        sub_sha,
                        sub_out_path,
                        original_validation=rep_val,
                        failure_out=sub_vision_failure,
                        candidate_translation=rep_outcome.get("candidate_text") or best_sub_zh,
                    )
                    if vis_rec and vis_zh and vis_src:
                        sub_success = vis_rec
                        sub_zh_text = vis_zh
                        effective_sub_src = (
                            vis_src
                            if not vis_rec.get("mismatch_recovery_scope")
                            or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                            else sub_text
                        )
                        any_vision_recovered = True
                    break
                if rep_outcome.get("valid") and sub_out_path.is_file():
                    sub_zh_text = sub_out_path.read_text(encoding="utf-8", errors="replace").strip()
                    sub_success = {
                        "sub_id": sub_id,
                        "state": "complete",
                        "model_id": rep_model_id,
                        "input_sha256": sub_sha,
                        "output_path": str(sub_out_path),
                        "output_sha256": _sha256_bytes(sub_out_path.read_bytes()),
                        "repaired": True,
                    }
                    break
                rep_cand_zh = (rep_outcome.get("candidate_text") or "").strip()
                if rep_outcome.get("remote_state") == "completed" and rep_cand_zh:
                    det_fixed, det_rep = _attempt_deterministic_local_repair(
                        sub_text, rep_cand_zh, rep_outcome.get("validation"), sub_manifest
                    )
                    det_recheck = validate_translation_chunk(sub_text, det_fixed) if det_rep else None
                    if det_rep and _is_numeric_validation_failure(det_recheck):
                        sub_numeric_failure = det_recheck
                        sub_vision_attempted = True
                        vis_rec, vis_zh, vis_src = _try_vision_recovery(
                            sub_id,
                            sub_text,
                            sub_sha,
                            sub_out_path,
                            original_validation=det_recheck,
                            failure_out=sub_vision_failure,
                            candidate_translation=det_fixed,
                        )
                        if vis_rec and vis_zh and vis_src:
                            sub_success = vis_rec
                            sub_zh_text = vis_zh
                            effective_sub_src = (
                                vis_src
                                if not vis_rec.get("mismatch_recovery_scope")
                                or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                                else sub_text
                            )
                            any_vision_recovered = True
                        break
                    if det_rep and _is_validation_valid(det_recheck):
                        _atomic_write_text(sub_out_path, det_fixed.strip() + "\n")
                        sub_zh_text = det_fixed.strip()
                        sub_success = {
                            "sub_id": sub_id,
                            "state": "complete",
                            "model_id": rep_model_id,
                            "input_sha256": sub_sha,
                            "output_path": str(sub_out_path),
                            "output_sha256": _sha256_bytes(sub_out_path.read_bytes()),
                            "repaired": True,
                            "deterministic_repairs": det_rep,
                        }
                        break
                rep_val = rep_outcome.get("validation")
                if _is_numeric_validation_failure(rep_val):
                    sub_numeric_failure = rep_val

        if sub_success is None and not sub_vision_attempted:
            is_corrupt_fb, _ = detect_pdf_extraction_corruption(sub_text, best_sub_zh or "")
            if is_corrupt_fb or sub_numeric_failure is not None:
                vis_rec, vis_zh, vis_src = _try_vision_recovery(
                    sub_id,
                    sub_text,
                    sub_sha,
                    sub_out_path,
                    original_validation=sub_numeric_failure,
                    failure_out=sub_vision_failure,
                    candidate_translation=best_sub_zh,
                )
                if vis_rec and vis_zh and vis_src:
                    sub_success = vis_rec
                    sub_zh_text = vis_zh
                    effective_sub_src = (
                        vis_src
                        if not vis_rec.get("mismatch_recovery_scope")
                        or vis_rec["mismatch_recovery_scope"].get("source_target_span") == [0, len(sub_text)]
                        else sub_text
                    )
                    any_vision_recovered = True

        if sub_success is None or not sub_zh_text:
            fail_state = "SOURCE_RECOVERY_REQUIRED" if sub_numeric_failure is not None else "failed"
            fail_rec: dict[str, Any] = {
                "sub_id": sub_id,
                "state": fail_state,
                "input_sha256": sub_sha,
            }
            if sub_numeric_failure is not None:
                srr_payload = {
                    "schema_version": 1,
                    "status": "SOURCE_RECOVERY_REQUIRED",
                    "chunk_id": chunk_id,
                    "sub_id": sub_id,
                    "input_sha256": sub_sha,
                    "pdf_path": str(pdf_path),
                    "pdf_sha256": _sha256_file(pdf_path) if pdf_path.is_file() else None,
                    "original_validation_failure": _serialize_validation_failure(sub_numeric_failure),
                    "vision_failure": sub_vision_failure,
                    "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                srr_path = sub_dir / f"{sub_id}.source_recovery_required.json"
                _atomic_write_json(srr_path, srr_payload)
                fail_rec["source_recovery_required_path"] = str(srr_path)
                fail_rec["original_validation_failure"] = srr_payload["original_validation_failure"]
                fail_rec["vision_failure"] = sub_vision_failure
                if isinstance(source_recovery_required_out, list):
                    source_recovery_required_out.append(srr_payload)
            _atomic_write_json(sub_progress_path, {
                "schema_version": 1,
                "parent_chunk_id": chunk_id,
                "input_sha256": input_sha,
                "subchunks": sub_records + [fail_rec],
            })
            print(f"    [子块失败] {sub_id} ({sub_idx}/{len(sub_chunks)}) 状态={fail_state}。")
            return None

        sub_records.append(sub_success)
        sub_outputs.append(sub_zh_text)
        effective_sources.append(effective_sub_src)
        _atomic_write_json(sub_progress_path, {
            "schema_version": 1,
            "parent_chunk_id": chunk_id,
            "input_sha256": input_sha,
            "subchunks": sub_records,
        })

    full_zh = "\n\n".join(sub_outputs).strip() + "\n"
    validation_source = "\n\n".join(effective_sources).strip() if any_vision_recovered else source_chunk

    def _try_parent_numeric_vision_recovery(validation: Any) -> dict | None:
        failure: dict[str, Any] = {}
        vis_rec, vis_zh, vis_src = _attempt_chunk_pdf_vision_recovery(
            project_root=Path(project_root),
            pdf_path=pdf_path,
            target_id=chunk_id,
            source_text=source_chunk,
            input_sha=input_sha,
            out_path=output_path,
            evidence_dir=chunk_diag_dir,
            context_brief=sub_ctx_brief,
            original_validation=validation,
            failure_out=failure,
            candidate_translation=full_zh,
        )
        if vis_rec and vis_zh and vis_src:
            source_path = chunk_diag_dir / "validation_source.md"
            scope_info = vis_rec.get("mismatch_recovery_scope") or {}
            validation_source_text = (
                source_chunk
                if scope_info and scope_info.get("source_target_span") != [0, len(source_chunk)]
                else vis_src
            )
            _atomic_write_text(source_path, validation_source_text.strip() + "\n")
            vis_rec.update({
                "chunk_id": chunk_id,
                "input_sha256": input_sha,
                "validation_source_mode": "chunk_vision_recovery",
                "validation_source_path": str(source_path),
                "validation_source_sha256": _sha256_bytes(source_path.read_text(encoding="utf-8").strip().encode("utf-8")),
                "validation_result_summary": {
                    "is_valid": None,
                    "reason_code": "SKIPPED_BY_USER_REQUEST",
                    "validated_against_source_sha256": None,
                    "validated_output_sha256": vis_rec.get("output_sha256"),
                },
                "recovery_count": len(attempt_history),
                "repair_count": repair_count,
                "attempts_history": attempt_history,
            })
            return vis_rec
        srr_payload = {
            "schema_version": 1,
            "status": "SOURCE_RECOVERY_REQUIRED",
            "chunk_id": chunk_id,
            "input_sha256": input_sha,
            "pdf_path": str(pdf_path),
            "pdf_sha256": _sha256_file(pdf_path) if pdf_path.is_file() else None,
            "original_validation_failure": _serialize_validation_failure(validation),
            "vision_failure": failure,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _atomic_write_json(chunk_diag_dir / "source_recovery_required.json", srr_payload)
        if isinstance(source_recovery_required_out, list):
            source_recovery_required_out.append(srr_payload)
        return None

    full_val = (
        TranslationValidationResult(
            is_valid=True,
            reason_code="SKIPPED_BY_USER_REQUEST",
            summary="Visual-model Chinese translation accepted without translation content validation.",
        )
        if any_vision_recovered
        else validate_translation_chunk(validation_source, full_zh)
    )
    if _is_numeric_validation_failure(full_val):
        return _try_parent_numeric_vision_recovery(full_val)
    if not _is_validation_valid(full_val):
        _, full_manifest = protect_high_risk_identifiers(
            validation_source, chunk_id=chunk_id, attempt_id=f"{input_sha}:submerge", canonical_doi=canon_doi
        )
        rep_full, det_full = _attempt_deterministic_local_repair(validation_source, full_zh, full_val, full_manifest)
        if det_full:
            recheck_full = validate_translation_chunk(validation_source, rep_full)
            if _is_numeric_validation_failure(recheck_full):
                return _try_parent_numeric_vision_recovery(recheck_full)
            if _is_validation_valid(recheck_full):
                full_zh = rep_full.strip() + "\n"
                full_val = recheck_full

    if not _is_validation_valid(full_val):
        repair_cands = [c for c in ordered_candidates if not _is_model_temporarily_unavailable(c["model_id"])[0]]
        id_miss_tokens = {
            tok.lower()
            for item in (full_val.identifier_mismatches or [])
            for tok in re.findall(r"[A-Za-z]+", item)
            if len(tok) >= 4
        }
        _missing_dois = list((getattr(full_val, "doi_mismatches", None) or {}).get("missing") or [])
        for idx_s, (s_txt, z_txt) in enumerate(zip(effective_sources, sub_outputs)):
            s_val = validate_translation_chunk(s_txt, z_txt)
            has_id_miss = any(tok in z_txt.lower() for tok in id_miss_tokens)
            has_doi_miss = any(d in s_txt and d not in z_txt for d in _missing_dois)
            if not (s_val.missing_numbers or s_val.extra_numbers or has_doi_miss or (has_id_miss and not _missing_dois)):
                continue
            s_rec = sub_records[idx_s]
            s_id = s_rec["sub_id"]
            s_sha = s_rec["input_sha256"]
            s_out = Path(s_rec["output_path"])
            s_prog = sub_dir / f"{s_id}.progress.json"
            cur_diff = sum(s_val.missing_numbers.values()) + sum(s_val.extra_numbers.values())
            for r_idx, r_cand in enumerate(repair_cands, start=1):
                r_mid = r_cand["model_id"]
                r_sig = _sha256_bytes(f"{s_sha}:postmerge:{r_idx}:{r_mid}".encode("utf-8"))
                p_sub, s_man = protect_high_risk_identifiers(s_txt, chunk_id=s_id, attempt_id=r_sig, canonical_doi=canon_doi)
                postmerge_attempt_id = new_attempt_id()
                art_inst = worker_artifact_instruction(
                    role="translator", model_id=r_mid, input_signature=r_sig,
                    final_path=s_out, attempt_id=postmerge_attempt_id,
                )
                r_prompt = _build_repair_translation_prompt(
                    asset_name=asset_name, chunk_id=s_id, output_path=s_out,
                    artifact_instruction=art_inst, source_chunk=p_sub,
                    candidate_draft=z_txt, validation=s_val if (s_val.missing_numbers or s_val.extra_numbers) else full_val, repair_round=1,
                    context_brief=sub_ctx_brief,
                )
                print(f"    [拼接后子块精修] {s_id} ({idx_s+1}/{len(sub_chunks)}) | 模型={r_mid}")
                r_out = _execute_translation_attempt(
                    project_root=project_root, asset_name=asset_name, chunk_id=s_id,
                    source_chunk=s_txt, source_input_sha=s_sha, attempt_input_sig=r_sig,
                    output_path=s_out, progress_path=s_prog, new_records=[], candidate=r_cand,
                    attempt_index=r_idx, attempt_kind="subchunk_postmerge_repair", repair_round=1,
                    worker_slot=f"translator_{asset_name}_{s_id}_pm_{slot_scope}",
                    prompt=r_prompt, catalog_source=catalog_source, allow_over_limit=allow_over_limit,
                    timeout_seconds=timeout_seconds, active_resume=None,
                    base_draft_for_patch=z_txt, protection_manifest=s_man,
                    attempt_id=postmerge_attempt_id,
                )
                cand_fixed = (r_out.get("candidate_text") or "").strip()
                if (
                    r_out.get("valid")
                    or (r_out.get("record") or {}).get("remote_job_state") == "completed"
                    or r_out.get("remote_state") == "completed"
                ) and cand_fixed:
                    c_val = validate_translation_chunk(s_txt, cand_fixed)
                    new_diff = sum(c_val.missing_numbers.values()) + sum(c_val.extra_numbers.values())
                    if _is_validation_valid(c_val) and (new_diff == 0 or new_diff < cur_diff or ((has_id_miss or has_doi_miss) and new_diff <= cur_diff)):
                        _atomic_write_text(s_out, cand_fixed + "\n")
                        sub_outputs[idx_s] = cand_fixed
                        sub_records[idx_s] = {
                            **s_rec, "model_id": r_mid,
                            "output_sha256": _sha256_bytes(s_out.read_bytes()),
                            "postmerge_repaired": True,
                        }
                        _atomic_write_json(sub_progress_path, {
                            "schema_version": 1, "parent_chunk_id": chunk_id,
                            "input_sha256": input_sha, "subchunks": sub_records,
                        })
                        if new_diff == 0:
                            break
                        cur_diff = new_diff
                        z_txt = cand_fixed
                        s_val = c_val
        full_zh = "\n\n".join(sub_outputs).strip() + "\n"
        full_val = (
            TranslationValidationResult(
                is_valid=True,
                reason_code="SKIPPED_BY_USER_REQUEST",
                summary="Visual-model Chinese translation accepted without translation content validation.",
            )
            if any_vision_recovered
            else validate_translation_chunk(validation_source, full_zh)
        )

    if _is_numeric_validation_failure(full_val):
        return _try_parent_numeric_vision_recovery(full_val)

    if not _is_validation_valid(full_val):
        print(f"  [细粒度拼接校验未通过] {chunk_id}: {getattr(full_val, 'summary', '')}")
        return None

    _atomic_write_text(output_path, full_zh)
    final_output_sha = _sha256_bytes(output_path.read_bytes())

    val_src_mode = "subchunk_vision_composite" if any_vision_recovered else "original_pymupdf"
    val_src_builder_ver = "subchunk-composite-v1"
    val_src_path = chunk_diag_dir / "validation_source.md"
    _atomic_write_text(val_src_path, validation_source.strip() + "\n")
    val_src_sha = _sha256_bytes(val_src_path.read_text(encoding="utf-8", errors="replace").strip().encode("utf-8"))

    subchunk_sources: list[dict] = []
    span_cursor = 0
    for idx_sc, (raw_sub, eff_sub, s_rec) in enumerate(zip(sub_chunks, effective_sources, sub_records), start=1):
        pos = source_chunk.find(raw_sub, span_cursor)
        if pos < 0 and len(raw_sub) >= 24:
            pos = source_chunk.find(raw_sub[:24], span_cursor)
        if pos >= 0:
            end_pos = min(len(source_chunk), pos + len(raw_sub))
            span_cursor = end_pos
        else:
            pos = span_cursor
            end_pos = min(len(source_chunk), pos + len(raw_sub))
            span_cursor = end_pos
        sc_entry: dict = {
            "index": idx_sc,
            "sub_id": s_rec.get("sub_id"),
            "char_span": [pos, end_pos],
            "source_mode": "text_numeric_arbitration" if s_rec.get("recovery_mode") == "TEXT_NUMERIC_ARBITRATION" else ("pdf_vision_fallback" if s_rec.get("recovery_mode") == "PDF_VISION_FALLBACK" else "pymupdf_slice"),
            "original_sub_sha256": _sha256_bytes(raw_sub.encode("utf-8")),
            "effective_source_sha256": _sha256_bytes(eff_sub.strip().encode("utf-8")),
        }
        if s_rec.get("recovery_mode") in _ACCEPTED_RECOVERY_MODES:
            ev_p = Path(str(s_rec.get("vision_evidence_path") or ""))
            sc_entry.update({
                "vision_evidence_path": str(ev_p) if ev_p else None,
                "vision_evidence_sha256": s_rec.get("vision_evidence_sha256") or (_sha256_bytes(ev_p.read_bytes()) if ev_p.is_file() else None),
                "visual_source_sha256": s_rec.get("visual_source_sha256"),
                "page_numbers": list(s_rec.get("page_numbers") or []),
                "vision_schema_version": int(s_rec.get("vision_schema_version") or 1),
            })
        subchunk_sources.append(sc_entry)

    val_result_summary = {
        "is_valid": None if any_vision_recovered else bool(full_val.is_valid),
        "reason_code": "SKIPPED_BY_USER_REQUEST" if any_vision_recovered else str(getattr(full_val, "reason_code", "PASS")),
        "normalizer_version": NORMALIZER_VERSION,
        "validated_against_source_sha256": None if any_vision_recovered else val_src_sha,
        "validated_output_sha256": final_output_sha,
    }
    _atomic_write_json(sub_progress_path, {
        "schema_version": 2,
        "parent_chunk_id": chunk_id,
        "input_sha256": input_sha,
        "original_source_sha256": input_sha,
        "validation_source_mode": val_src_mode,
        "validation_source_builder_version": val_src_builder_ver,
        "validation_source_provenance": "first_generation",
        "validation_source_path": str(val_src_path),
        "validation_source_sha256": val_src_sha,
        "subchunk_sources": subchunk_sources,
        "validation_result_summary": val_result_summary,
        "subchunks": sub_records,
    })

    print(
        f"  [细粒度恢复成功] {asset_name} 块 ({chunk_id}) | 子块={len(sub_chunks)} 完成"
        + ("；视觉译文未执行内容校验。" if any_vision_recovered else "；整块校验通过。")
    )
    return {
        "chunk_id": chunk_id,
        "state": "complete",
        "input_sha256": input_sha,
        "original_source_sha256": input_sha,
        "output_path": str(output_path),
        "output_sha256": final_output_sha,
        "model_id": sub_records[-1].get("model_id") or "fine-grained-subchunk",
        "recovery_mode": "fine_grained_subchunk",
        "validation_source_mode": val_src_mode,
        "validation_source_builder_version": val_src_builder_ver,
        "validation_source_provenance": "first_generation",
        "validation_source_path": str(val_src_path),
        "validation_source_sha256": val_src_sha,
        "subchunk_sources": subchunk_sources,
        "validation_result_summary": val_result_summary,
        "vision_translation_unvalidated": bool(any_vision_recovered),
        "subchunk_count": len(sub_chunks),
        "subchunks": sub_records,
        "recovery_count": len(attempt_history),
        "repair_count": repair_count,
        "attempts_history": attempt_history,
    }


def _resolve_chunk_validation_source(
    *,
    source_chunk: str,
    input_sha: str,
    old_record: dict | None,
    chunk_diag_dir: Path,
    chunk_id: str,
    pdf_path: Path | None = None,
) -> dict:
    """Resolve and verify the exact source text for chunk validation without ever conflating output hashes."""
    if not old_record or old_record.get("input_sha256") != input_sha:
        return {
            "source_text": source_chunk,
            "source_sha256": input_sha,
            "mode": "original_pymupdf",
            "provenance": "original_source",
            "validation_source_path": None,
            "usable": True,
            "reason": "ORIGINAL_SOURCE",
        }

    is_chunk_vision = (
        old_record.get("recovery_mode") in _ACCEPTED_RECOVERY_MODES
        or old_record.get("validation_source_mode") == "chunk_vision_recovery"
    )
    if is_chunk_vision:
        ev_path_raw = old_record.get("vision_evidence_path")
        ev_path = Path(ev_path_raw) if ev_path_raw else (chunk_diag_dir / f"{chunk_id}.vision_recovery.json")
        if not ev_path.is_file():
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_missing_chunk_vision_evidence",
                "validation_source_path": str(ev_path),
                "usable": False,
                "reason": "CHUNK_VISION_EVIDENCE_MISSING",
            }
        try:
            ev_bytes = ev_path.read_bytes()
            expected_ev_sha = old_record.get("vision_evidence_sha256")
            if not expected_ev_sha or _sha256_bytes(ev_bytes) != expected_ev_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_tampered_chunk_vision_evidence",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "CHUNK_VISION_EVIDENCE_SHA_MISMATCH",
                }
            vis_ev = json.loads(ev_bytes.decode("utf-8"))
            vis_src = str(vis_ev.get("visual_source_transcription") or "").strip()
            vis_src_sha = _sha256_bytes(vis_src.encode("utf-8")) if vis_src else ""
            current_pdf_sha = _sha256_file(pdf_path) if pdf_path is not None and pdf_path.is_file() else None
            expected_output_sha = str(old_record.get("output_sha256") or "")
            if not current_pdf_sha or not vis_ev.get("pdf_sha256") or vis_ev.get("pdf_sha256") != current_pdf_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_changed_chunk_pdf",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "CHUNK_VISION_PDF_SHA_MISMATCH",
                }
            if not expected_output_sha or vis_ev.get("final_translation_sha256") != expected_output_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_chunk_output_evidence_mismatch",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "CHUNK_VISION_OUTPUT_SHA_MISMATCH",
                }
            if (
                not vis_src
                or vis_ev.get("original_pymupdf_sha256") != input_sha
                or (vis_ev.get("visual_source_sha256") and vis_ev.get("visual_source_sha256") != vis_src_sha)
                or (old_record.get("visual_source_sha256") and old_record.get("visual_source_sha256") != vis_src_sha)
            ):
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_invalid_chunk_vision_evidence",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "CHUNK_VISION_EVIDENCE_HASH_MISMATCH",
                }
            return {
                "source_text": (
                    source_chunk
                    if vis_ev.get("mismatch_recovery_scope")
                    and vis_ev["mismatch_recovery_scope"].get("source_target_span") != [0, len(source_chunk)]
                    else vis_src
                ),
                "source_sha256": (
                    input_sha
                    if vis_ev.get("mismatch_recovery_scope")
                    and vis_ev["mismatch_recovery_scope"].get("source_target_span") != [0, len(source_chunk)]
                    else vis_src_sha
                ),
                "mode": "chunk_vision_recovery",
                "provenance": "chunk_vision_evidence_verified",
                "validation_source_path": str(ev_path),
                "usable": True,
                "reason": "CHUNK_VISION_EVIDENCE_VERIFIED",
            }
        except (OSError, json.JSONDecodeError):
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_corrupt_chunk_vision_evidence",
                "validation_source_path": str(ev_path),
                "usable": False,
                "reason": "CHUNK_VISION_EVIDENCE_CORRUPT",
            }

    is_subchunk_composite = (
        old_record.get("recovery_mode") == "fine_grained_subchunk"
        or old_record.get("validation_source_mode") == "subchunk_vision_composite"
    )
    if not is_subchunk_composite:
        return {
            "source_text": source_chunk,
            "source_sha256": input_sha,
            "mode": "original_pymupdf",
            "provenance": "original_source",
            "validation_source_path": None,
            "usable": True,
            "reason": "ORIGINAL_SOURCE",
        }

    sub_progress_path = chunk_diag_dir / "subchunks_progress.json"
    saved_subs: list[dict] = []
    if sub_progress_path.is_file():
        try:
            sp = json.loads(sub_progress_path.read_text(encoding="utf-8"))
            if sp.get("parent_chunk_id") == chunk_id and sp.get("input_sha256") == input_sha:
                saved_subs = [s for s in (sp.get("subchunks") or []) if isinstance(s, dict)]
        except (OSError, json.JSONDecodeError):
            saved_subs = []
    if not saved_subs:
        saved_subs = [s for s in (old_record.get("subchunks") or []) if isinstance(s, dict)]

    sub_chunks = _split_chunk_semantically(source_chunk, max_chars=1800)
    if not sub_chunks or len(saved_subs) != len(sub_chunks):
        return {
            "source_text": source_chunk,
            "source_sha256": input_sha,
            "mode": "original_pymupdf",
            "provenance": "unrecoverable_incomplete_subchunk_evidence",
            "validation_source_path": None,
            "usable": False,
            "reason": "SUBCHUNK_COUNT_OR_PROGRESS_MISMATCH",
        }

    effective_sources: list[str] = []
    any_vision = False
    current_pdf_sha = _sha256_file(pdf_path) if pdf_path is not None and pdf_path.is_file() else None
    seen_sub_ids: set[str] = set()
    for sub_idx, (sub_text, saved_sub) in enumerate(zip(sub_chunks, saved_subs), start=1):
        sub_sha = _sha256_bytes(sub_text.encode("utf-8"))
        expected_sub_id = f"{chunk_id}__sub_{sub_idx:02d}_{sub_sha[:8]}"
        sid = str(saved_sub.get("sub_id") or "")
        if sid != expected_sub_id or sid in seen_sub_ids:
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_subchunk_order_mismatch",
                "validation_source_path": None,
                "usable": False,
                "reason": "SUBCHUNK_ORDER_OR_ID_MISMATCH",
            }
        seen_sub_ids.add(sid)
        if saved_sub.get("input_sha256") != sub_sha or saved_sub.get("state") != "complete":
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_subchunk_incomplete",
                "validation_source_path": None,
                "usable": False,
                "reason": "SUBCHUNK_INCOMPLETE_OR_HASH_MISMATCH",
            }
        if saved_sub.get("recovery_mode") in _ACCEPTED_RECOVERY_MODES:
            any_vision = True
            ev_path = Path(str(saved_sub.get("vision_evidence_path") or (chunk_diag_dir / "subchunks" / f"{sid}.vision_recovery.json")))
            if not ev_path.is_file():
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_missing_vision_evidence",
                    "validation_source_path": None,
                    "usable": False,
                    "reason": "MISSING_VISION_EVIDENCE_FILE",
                }
            try:
                ev_bytes = ev_path.read_bytes()
                expected_ev_sha = str(saved_sub.get("vision_evidence_sha256") or "")
                if not expected_ev_sha or _sha256_bytes(ev_bytes) != expected_ev_sha:
                    return {
                        "source_text": source_chunk,
                        "source_sha256": input_sha,
                        "mode": "original_pymupdf",
                        "provenance": "unrecoverable_tampered_vision_evidence",
                        "validation_source_path": str(ev_path),
                        "usable": False,
                        "reason": "VISION_EVIDENCE_SHA_MISMATCH",
                    }
                vis_ev = json.loads(ev_bytes.decode("utf-8"))
            except (OSError, json.JSONDecodeError, AttributeError, TypeError, ValueError):
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_corrupt_vision_evidence",
                    "validation_source_path": None,
                    "usable": False,
                    "reason": "CORRUPT_VISION_EVIDENCE_FILE",
                }
            vis_src = str(vis_ev.get("visual_source_transcription") or "").strip()
            saved_output_sha = str(saved_sub.get("output_sha256") or "")
            saved_output_path = Path(str(saved_sub.get("output_path") or ""))
            actual_saved_output_sha = (
                _sha256_file(saved_output_path) if saved_output_path.is_file() else None
            )
            if not saved_output_sha or actual_saved_output_sha != saved_output_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_changed_subchunk_output",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "SUBCHUNK_VISION_OUTPUT_SHA_MISMATCH",
                }
            if not current_pdf_sha or not vis_ev.get("pdf_sha256") or vis_ev.get("pdf_sha256") != current_pdf_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_changed_subchunk_pdf",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "SUBCHUNK_VISION_PDF_SHA_MISMATCH",
                }
            if not saved_output_sha or vis_ev.get("final_translation_sha256") != saved_output_sha:
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_subchunk_output_evidence_mismatch",
                    "validation_source_path": str(ev_path),
                    "usable": False,
                    "reason": "SUBCHUNK_VISION_OUTPUT_SHA_MISMATCH",
                }
            if (
                not vis_src
                or vis_ev.get("original_pymupdf_sha256") != sub_sha
                or _sha256_bytes(vis_src.encode("utf-8")) != saved_sub.get("visual_source_sha256")
            ):
                return {
                    "source_text": source_chunk,
                    "source_sha256": input_sha,
                    "mode": "original_pymupdf",
                    "provenance": "unrecoverable_vision_hash_mismatch",
                    "validation_source_path": None,
                    "usable": False,
                    "reason": "VISION_SOURCE_HASH_MISMATCH",
                }
            scope_info = vis_ev.get("mismatch_recovery_scope") or saved_sub.get("mismatch_recovery_scope") or {}
            effective_sources.append(
                sub_text
                if scope_info and scope_info.get("source_target_span") != [0, len(sub_text)]
                else vis_src
            )
        else:
            effective_sources.append(sub_text)

    rebuilt_source = "\n\n".join(effective_sources).strip() if any_vision else source_chunk.strip()
    rebuilt_sha = _sha256_bytes(rebuilt_source.encode("utf-8"))
    val_mode = "subchunk_vision_composite" if any_vision else "original_pymupdf"

    hist_sha = old_record.get("validation_source_sha256")
    hist_path_raw = old_record.get("validation_source_path")
    if hist_sha:
        hist_path = Path(str(hist_path_raw)) if hist_path_raw else (chunk_diag_dir / "validation_source.md")
        if not hist_path.is_file():
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_missing_validation_source_file",
                "validation_source_path": None,
                "usable": False,
                "reason": "MISSING_VALIDATION_SOURCE_FILE",
            }
        disk_text = hist_path.read_text(encoding="utf-8", errors="replace").strip()
        disk_sha = _sha256_bytes(disk_text.encode("utf-8"))
        if disk_sha != hist_sha or rebuilt_sha != hist_sha:
            return {
                "source_text": source_chunk,
                "source_sha256": input_sha,
                "mode": "original_pymupdf",
                "provenance": "unrecoverable_validation_source_hash_mismatch",
                "validation_source_path": str(hist_path),
                "usable": False,
                "reason": "VALIDATION_SOURCE_HASH_MISMATCH",
            }
        return {
            "source_text": disk_text,
            "source_sha256": disk_sha,
            "mode": val_mode,
            "provenance": "historical_equivalence_verified",
            "validation_source_path": str(hist_path),
            "usable": True,
            "reason": "MODE_A_HISTORICAL_EQUIVALENCE_VERIFIED",
        }

    # Mode B: legacy cache without historical validation_source_sha256, but complete source evidence enables independent rebuild & strict re-verification
    return {
        "source_text": rebuilt_source,
        "source_sha256": rebuilt_sha,
        "mode": val_mode,
        "provenance": "legacy_rebuilt_and_reverified",
        "validation_source_path": None,
        "usable": True,
        "reason": "MODE_B_LEGACY_INDEPENDENT_REBUILD",
    }


def _execute_translation_attempt(
    *,
    project_root: str,
    asset_name: str,
    chunk_id: str,
    source_chunk: str,
    source_input_sha: str,
    attempt_input_sig: str,
    output_path: Path,
    progress_path: Path,
    new_records: list[dict],
    candidate: dict,
    attempt_index: int,
    attempt_kind: str,
    repair_round: int,
    worker_slot: str,
    prompt: str,
    catalog_source: str,
    allow_over_limit: bool,
    timeout_seconds: int,
    active_resume: dict | None = None,
    base_draft_for_patch: str | None = None,
    protection_manifest: dict | None = None,
    session_id: str | None = None,
    attempt_id: str | None = None,
) -> dict:
    """Run or resume one bounded Translator Worker attempt and validate its result."""
    formal_output_path = Path(output_path)
    model_id = candidate["model_id"]
    resuming_job = bool(active_resume and active_resume.get("model_id") == model_id)
    attempt_started = time.monotonic()
    job_id = active_resume.get("job_id") if resuming_job else None
    attempt_id = (
        str((active_resume or {}).get("attempt_id") or attempt_id or new_attempt_id())
        if resuming_job else str(attempt_id or new_attempt_id())
    )
    legacy_artifact_path = (
        Path((active_resume or {}).get("legacy_artifact_path") or formal_output_path)
        if resuming_job and (
            (active_resume or {}).get("legacy_artifact_path")
            or not (active_resume or {}).get("attempt_output_path")
        )
        else None
    )
    legacy_resume = legacy_artifact_path is not None
    if resuming_job and (active_resume or {}).get("attempt_output_path"):
        output_path = Path((active_resume or {}).get("attempt_output_path"))
    else:
        # Legacy Jobs still publish next to the formal path; isolate recovery bytes
        # before running the same validation and promotion path as new attempts.
        output_path = worker_attempt_output_path(formal_output_path, attempt_id)
    artifact_paths = worker_artifact_paths(output_path)
    terminal: dict = {}
    from scripts.scientific_protection import protect_high_risk_identifiers
    canonical_doi = None
    bundle_path = formal_output_path.parent.parent.parent / "full_paper_bundle.json"
    if bundle_path.exists():
        try:
            canonical_doi = (json.loads(bundle_path.read_text(encoding="utf-8")).get("doi") or "").strip() or None
        except Exception:
            canonical_doi = None
    if protection_manifest is None:
        protected_chunk, protection_manifest = protect_high_risk_identifiers(
            source_chunk, chunk_id=chunk_id, attempt_id=attempt_input_sig, canonical_doi=canonical_doi
        )
        if source_chunk and protected_chunk != source_chunk and source_chunk in prompt:
            prompt = prompt.replace(source_chunk, protected_chunk)
    base_draft_path_str = None
    base_draft_sha256 = None
    if base_draft_for_patch and not resuming_job:
        base_snap = formal_output_path.with_name(f"{formal_output_path.name}.repair_base.{attempt_input_sig[:12]}.zh.md")
        _atomic_write_text(base_snap, base_draft_for_patch)
        base_draft_sha256 = _sha256_bytes(base_snap.read_bytes())
        base_draft_path_str = str(base_snap)
    elif resuming_job and not base_draft_for_patch and (active_resume or {}).get("attempt_kind") == "repair":
        snap_p = (active_resume or {}).get("base_draft_path")
        snap_sha = (active_resume or {}).get("base_draft_sha256")
        if snap_p and Path(snap_p).is_file():
            snap_bytes = Path(snap_p).read_bytes()
            if snap_sha and _sha256_bytes(snap_bytes) != snap_sha:
                raise RuntimeError(
                    f"BASE_DRAFT_HASH_MISMATCH: repair base snapshot {snap_p} does not match expected sha256 {snap_sha}"
                )
            base_draft_for_patch = snap_bytes.decode("utf-8", errors="replace")
            base_draft_path_str = snap_p
            base_draft_sha256 = snap_sha
        else:
            raise RuntimeError(
                f"BASE_DRAFT_MISSING_FOR_PATCH: repair chunk {chunk_id} (job {job_id}) has no persisted base draft snapshot."
            )

    requested_session_id = str(session_id).strip() if session_id is not None and str(session_id).strip() else None
    starting_record = {
        "chunk_id": chunk_id,
        "attempt_id": attempt_id,
        "input_sha256": source_input_sha,
        "attempt_input_sha": attempt_input_sig,
        "output_path": str(formal_output_path),
        "attempt_output_path": str(output_path),
        "authorization_context": candidate.get("authorization_context"),
        "model_id": model_id,
        "requested_session_id": requested_session_id,
        "attempt": attempt_index,
        "attempt_kind": attempt_kind,
        "repair_round": repair_round,
        "worker_slot": worker_slot,
        "state": "starting",
        "submission_stage": STAGE_SUBMITTING if not resuming_job else STAGE_SUBMITTED,
    }
    if base_draft_path_str:
        starting_record["base_draft_path"] = base_draft_path_str
        starting_record["base_draft_sha256"] = base_draft_sha256

    if not resuming_job and protection_manifest is not None:
        expected_placeholders = [
            item.placeholder_id
            for item in (getattr(protection_manifest, "items", None) or [])
            if getattr(item, "placeholder_id", None)
        ]
        missing_in_prompt = [ph for ph in expected_placeholders if ph not in prompt]
        if missing_in_prompt:
            raise ValueError(
                f"PROTECTION_PLACEHOLDER_INPUT_MISMATCH: expected placeholders {missing_in_prompt} "
                f"missing from dispatched prompt for chunk {chunk_id}"
            )

    try:
        if not resuming_job:
            _atomic_write_json(progress_path, {
                "schema_version": 1, "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records + [starting_record],
            })
            prompt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", prompt)
            try:
                candidate = _refresh_candidate_for_dispatch(project_root, "translator", candidate)
                model_id = candidate["model_id"]
                starting_record["catalog_snapshot_sha256"] = candidate.get("catalog_snapshot_sha256")
                starting_record["catalog_fetched_at"] = candidate.get("catalog_fetched_at")
                starting_record["policy_fingerprint"] = candidate.get("policy_fingerprint")
                _throttle_worker_dispatch(payload_chars=len(prompt), model_id=model_id, role="translator")
                start_result = core.CLIENT.start_worker(
                    raw_root=project_root,
                    role="translator",
                    task=prompt,
                    model_id=model_id,
                    worker_slot=worker_slot,
                    session_strategy="reuse" if requested_session_id else "new",
                    session_id=requested_session_id,
                    allow_over_limit=allow_over_limit,
                    artifact_path=str(output_path),
                    input_signature=attempt_input_sig,
                    attempt_id=attempt_id,
                    authorization_context=candidate.get("authorization_context"),
                )
            except Exception as start_exc:
                err_text = str(start_exc)
                if isinstance(start_exc, _ModelNotAuthorizedError) or is_proven_pre_submission_error(err_text):
                    is_policy_mismatch = any(
                        marker in err_text
                        for marker in (
                            "Restricted Worker Agent",
                            "Restricted Translator Agent",
                            "Agent ID and path mismatch",
                            "read/glob-only policy",
                            "tool-free deny-all policy",
                        )
                    )
                    err_category = (
                        _ModelNotAuthorizedError.code
                        if isinstance(start_exc, _ModelNotAuthorizedError)
                        else "AGENT_POLICY_MISMATCH" if is_policy_mismatch
                        else "PRE_SUBMISSION_REJECTED"
                    )
                    _atomic_write_json(progress_path, {
                        "schema_version": 1, "asset_name": asset_name,
                        "prompt_version": TRANSLATION_PROMPT_VERSION,
                        "chunks": new_records + [{
                            **starting_record,
                            "state": "failed",
                            "submission_stage": STAGE_REJECTED_BEFORE_SUBMISSION,
                            "error_category": err_category,
                            "process_started": False,
                            "job_created": False,
                            "pre_submission_code": getattr(start_exc, "code", None),
                            "remote_error": err_text[:500],
                        }],
                    })
                    _record_model_attempt(
                        project_root, "translator", model_id, None, err_category.lower(),
                        attempt_started, catalog_source, candidate,
                    )
                    return {
                        "valid": False,
                        "model_id": model_id,
                        "job_id": None,
                        "session_id": None,
                        "remote_state": "failed",
                        "remote_error": err_text,
                        "error_info": {
                            "category": err_category,
                            "pre_submission": True,
                            "job_created": False,
                            "subprocess_started": False,
                            "retryable": False,
                            "escalate": not is_policy_mismatch,
                            "reason": err_text,
                        },
                        "candidate_text": "",
                        "validation": None,
                        "usage": {},
                    }
                raise
            job_id = start_result.get("job_id")
            if not job_id:
                _atomic_write_json(progress_path, {
                    "schema_version": 1, "asset_name": asset_name,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "chunks": new_records + [{**starting_record, "state": "outcome_unknown"}],
                })
                _record_model_attempt(
                    project_root, "translator", model_id, None, "start_outcome_unknown",
                    attempt_started, catalog_source, candidate,
                )
                raise RuntimeError(
                    f"Translator start for chunk {chunk_id} returned no job_id; "
                    "inspect the saved local CLI job record before any retry."
                )
            running_record = {
                **starting_record,
                "job_id": job_id,
                "session_id": start_result.get("session_id") or start_result.get("sessionId"),
                "pid": start_result.get("pid"),
                "task_sha256": start_result.get("task_sha256"),
                "agent_policy_sha256": start_result.get("agent_policy_sha256"),
                "submission_stage": STAGE_SUBMITTED,
                "process_started": not bool(start_result.get("start_failed")),
                "state": "running",
            }
            _atomic_write_json(progress_path, {
                "schema_version": 1, "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records + [running_record],
            })
        else:
            running_record = dict(active_resume)
            if legacy_resume:
                running_record.update({
                    "attempt_id": attempt_id,
                    "attempt_output_path": str(output_path),
                    "legacy_artifact_path": str(legacy_artifact_path),
                })
                _atomic_write_json(progress_path, {
                    "schema_version": 1,
                    "asset_name": asset_name,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "chunks": new_records + [running_record],
                })

        if resuming_job and not legacy_resume:
            recovered_identity = _load_existing_cli_worker_identity(
                project_root,
                str(job_id),
                role="translator",
                worker_slot=worker_slot,
                model_id=model_id,
                input_signature=attempt_input_sig,
                artifact_path=output_path,
            )
            for key, value in recovered_identity.items():
                if value is None:
                    continue
                current_value = running_record.get(key)
                if key == "authorization_context" and _authorization_context_equivalent(current_value, value):
                    # Only the catalog fetch timestamp differs; authorization is equivalent.
                    running_record[key] = value
                    continue
                if current_value not in (None, "", value):
                    raise RuntimeError(
                        f"Translator checkpoint {chunk_id} conflicts with CLI Job {job_id} field {key}."
                    )
                running_record[key] = value
            active_resume = dict(running_record)
            _atomic_write_json(progress_path, {
                "schema_version": 1,
                "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records + [running_record],
            })

        artifact_identity = (
            {}
            if legacy_resume
            else {
                "attempt_id": attempt_id,
                "job_id": job_id,
                "role": "translator",
                "worker_slot": worker_slot,
                "model_id": model_id,
                "input_signature": attempt_input_sig,
                "task_sha256": running_record.get("task_sha256"),
                "agent_policy_sha256": running_record.get("agent_policy_sha256"),
                "catalog_snapshot_sha256": (
                    active_resume.get("catalog_snapshot_sha256") if resuming_job
                    else candidate.get("catalog_snapshot_sha256")
                ),
                "catalog_fetched_at": (
                    active_resume.get("catalog_fetched_at") if resuming_job
                    else candidate.get("catalog_fetched_at")
                ),
                "policy_fingerprint": (
                    active_resume.get("policy_fingerprint") if resuming_job
                    else candidate.get("policy_fingerprint")
                ),
            }
        )
        def _consume_translator_artifact(remote_state: str | None, current_session_id: str | None):
            if legacy_resume:
                return consume_legacy_worker_artifact(
                    legacy_artifact_path,
                    output_path,
                    role="translator",
                    model_id=model_id,
                    input_signature=attempt_input_sig,
                    job_id=job_id,
                    remote_job_state=remote_state,
                    session_id=current_session_id,
                )
            return consume_worker_artifact(
                output_path,
                role="translator",
                model_id=model_id,
                input_signature=attempt_input_sig,
                job_id=job_id,
                remote_job_state=remote_state,
                session_id=current_session_id,
                expected_identity=artifact_identity,
            )

        state = None
        artifact_receipt = None
        terminal: dict[str, Any] = {}
        retry_delay = 1.0
        poll_slice = max(2, min(int(timeout_seconds or 30), 30))
        activity_tracker = _WorkerActivityTracker(
            project_root=project_root,
            job_id=str(job_id),
            artifact_path=output_path,
            max_wall_seconds=float(os.environ.get("WECHAT_WORKER_MAX_WALL_SECONDS", str(max(int(timeout_seconds or 600), 900))) or 900),
        )
        while True:
            try:
                wait_result = core.CLIENT.wait_result(
                    job_id=job_id,
                    raw_root=project_root,
                    timeout_seconds=poll_slice,
                    poll_interval=2.0,
                )
                state = wait_result.get("state") or wait_result.get("terminal_state")
                session_id = wait_result.get("session_id") or wait_result.get("sessionId")
                if session_id:
                    running_record["session_id"] = session_id
                retry_delay = 1.0
            except Exception as exc:
                state = f"OUTCOME_UNKNOWN: {type(exc).__name__}: {str(exc)[:240]}"
                artifact_receipt = _consume_translator_artifact(
                    state, running_record.get("session_id")
                )
                candidate_text = output_path.read_text(
                    encoding="utf-8", errors="replace"
                ) if output_path.is_file() else ""
                if base_draft_for_patch and candidate_text:
                    candidate_text, _ = _apply_surgical_patches(base_draft_for_patch, candidate_text)
                if artifact_receipt and _is_validation_valid(validate_translation_chunk(source_chunk, candidate_text)):
                    break
                time.sleep(retry_delay)
                retry_delay = min(10.0, retry_delay * 2.0)
                continue

            artifact_receipt = _consume_translator_artifact(
                state, running_record.get("session_id")
            )
            candidate_text = output_path.read_text(
                encoding="utf-8", errors="replace"
            ) if output_path.is_file() else ""
            _poll_patch_ok = True
            if base_draft_for_patch and candidate_text and _contains_patch_protocol_markers(candidate_text):
                candidate_text, _poll_applied = _apply_surgical_patches(base_draft_for_patch, candidate_text)
                _poll_patch_ok = _poll_applied > 0
            artifact_ok = bool(
                artifact_receipt
                and _poll_patch_ok
                and _is_validation_valid(validate_translation_chunk(source_chunk, candidate_text))
            )
            if state in ("completed", "failed", "interrupted"):
                terminal = {}
                for result_attempt in range(3):
                    try:
                        terminal = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                        break
                    except Exception:
                        if result_attempt == 2:
                            terminal = {}
                        else:
                            time.sleep(1.0 * (result_attempt + 1))
                state = terminal.get("state") or terminal.get("terminal_state") or state
                if artifact_receipt:
                    artifact_receipt = _consume_translator_artifact(
                        state, running_record.get("session_id")
                    )
                break
            if artifact_ok:
                break
            if state == "outcome_unknown":
                break
            stall_reason = activity_tracker.check_stall()
            if stall_reason:
                _cancel_stalled_worker(project_root, str(job_id), stall_reason)
                state = "failed"
                terminal = {"state": "failed", "error": stall_reason}
                break

        if job_id and state not in ("completed", "failed", "interrupted"):
            try:
                refreshed_terminal = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                if isinstance(refreshed_terminal, dict):
                    terminal = refreshed_terminal
                    refreshed_state = terminal.get("state") or terminal.get("terminal_state")
                    if refreshed_state:
                        state = refreshed_state
            except Exception:
                pass
            if state == "completed":
                artifact_receipt = _consume_translator_artifact(
                    state, running_record.get("session_id")
                )

        raw_worker_text = output_path.read_text(encoding="utf-8", errors="replace") if output_path.is_file() else ""
        translated_text, uncertain_segments = _split_translation_and_uncertain_segments(raw_worker_text)
        if uncertain_segments:
            unc_diag_path = output_path.with_name(f"{output_path.name}.uncertain_segments.json")
            _atomic_write_json(unc_diag_path, {
                "chunk_id": chunk_id,
                "model_id": model_id,
                "attempt_input_sha": attempt_input_sig,
                "uncertain_segments": uncertain_segments,
            })
        if not base_draft_for_patch and translated_text != raw_worker_text and translated_text:
            _atomic_write_text(output_path, translated_text.strip() + "\n")
            if isinstance(artifact_receipt, dict):
                artifact_receipt = dict(artifact_receipt)
                artifact_receipt["output_sha256"] = _sha256_bytes(output_path.read_bytes())
        patch_apply_failed = False
        if base_draft_for_patch and raw_worker_text:
            # Persist raw Worker repair output separately for traceability before touching output_path
            raw_snap = output_path.with_name(f"{output_path.name}.repair_raw.{attempt_input_sig[:12]}.txt")
            _atomic_write_text(raw_snap, raw_worker_text)
            if _contains_patch_protocol_markers(raw_worker_text):
                patched_text, patches_applied = _apply_surgical_patches(base_draft_for_patch, translated_text)
                if patches_applied > 0:
                    translated_text = patched_text
                    _atomic_write_text(output_path, translated_text)
                    if isinstance(artifact_receipt, dict):
                        artifact_receipt = dict(artifact_receipt)
                        artifact_receipt["output_sha256"] = _sha256_bytes(output_path.read_bytes())
                        artifact_receipt["surgical_patches_applied"] = patches_applied
                else:
                    # Transactional rollback: never leave unapplied/partial patch markers on disk
                    patch_apply_failed = True
                    translated_text = raw_worker_text
                    _atomic_write_text(output_path, base_draft_for_patch)
                    if isinstance(artifact_receipt, dict):
                        artifact_receipt = dict(artifact_receipt)
                        artifact_receipt["output_sha256"] = _sha256_bytes(output_path.read_bytes())
                        artifact_receipt["surgical_patches_applied"] = 0
        usage = terminal.get("usage_so_far", terminal.get("usage", {}))
        _reconcile_worker_usage(model_id, usage)
        final_session_id = terminal.get("session_id") or terminal.get("sessionId") or running_record.get("session_id")
        if final_session_id:
            running_record["session_id"] = final_session_id
        effective_req_sid = terminal.get("requested_session_id") or running_record.get("requested_session_id") or requested_session_id
        last_message_id = terminal.get("last_message_id")
        session_continued = bool(
            effective_req_sid
            and final_session_id == effective_req_sid
            and terminal.get("session_continued", True)
        )
        session_mismatch = bool(
            terminal.get("session_mismatch")
            or (effective_req_sid and final_session_id and final_session_id != effective_req_sid)
        )
        remote_error = terminal.get("error")
        from scripts.translation_validator import TranslationValidationResult, validate_translation_chunk_v2
        if patch_apply_failed:
            validation = TranslationValidationResult(
                is_valid=False,
                reason_code="PATCH_APPLY_FAILED",
                summary="局部修复补丁未能全部匹配原译文（事务回滚，已保留原有效译文）。",
                blocking_errors=["PATCH_APPLY_FAILED: FIND block(s) did not match base draft"],
            )
        elif _contains_internal_placeholder_markers(translated_text):
            placeholder_diag = output_path.with_name(f"{output_path.name}.placeholder_rejected.{attempt_input_sig[:12]}.txt")
            _atomic_write_text(placeholder_diag, raw_worker_text)
            validation = TranslationValidationResult(
                is_valid=False,
                reason_code="INTERNAL_PLACEHOLDER_CONTAMINATION",
                summary="译文正文包含内部占位符或诊断标记，已拒绝写入正式译文。",
                blocking_errors=["INTERNAL_PLACEHOLDER_CONTAMINATION: internal diagnostic placeholder found in translated_text"],
            )
        else:
            validation = validate_translation_chunk_v2(
                source_chunk, translated_text, protection_manifest=protection_manifest
            )
        if not _is_validation_valid(validation) and base_draft_for_patch:
            # Ensure failed repair attempt never leaves corrupted draft on output_path
            _atomic_write_text(output_path, base_draft_for_patch)
        if _is_validation_valid(validation) and protection_manifest is not None and getattr(protection_manifest, "items", None):
            from scripts.scientific_protection import restore_and_verify_placeholders
            from scripts.translation_validator import PLACEHOLDER_VALIDATION_ENABLED
            _restored_text, _ph_chk = restore_and_verify_placeholders(translated_text, protection_manifest)
            if (_ph_chk.ok or not PLACEHOLDER_VALIDATION_ENABLED) and _restored_text != translated_text:
                translated_text = _restored_text
                # Restoring protected identifiers changes the output bytes. Refresh
                # the attempt's staging file and ready marker as well as its snapshot
                # receipt so promotion cannot publish mismatched sidecars.
                prepare_worker_artifact(
                    output_path,
                    content=translated_text,
                    role="translator",
                    model_id=model_id,
                    input_signature=attempt_input_sig,
                    identity=artifact_identity,
                )
                artifact_receipt = _consume_translator_artifact(
                    state, running_record.get("session_id")
                )
                if not isinstance(artifact_receipt, dict):
                    raise RuntimeError(
                        "Restored Translator output no longer matches the attempt's artifact identity."
                    )
        usable = worker_artifact_is_usable(
            artifact_receipt,
            content_valid=_is_validation_valid(validation),
            output_sha256=(_sha256_bytes(output_path.read_bytes()) if output_path.is_file() else None),
            remote_job_state=state,
        )
        if usable and state == "completed":
            if output_path.resolve() != formal_output_path.resolve():
                promoted_receipt = promote_worker_artifact(
                    output_path, formal_output_path,
                    receipt=artifact_receipt,
                    expected_identity=artifact_identity,
                )
                artifact_receipt = promoted_receipt
            output_sha = (
                _sha256_bytes(formal_output_path.read_bytes())
                if formal_output_path.is_file()
                else _sha256_bytes(translated_text.encode("utf-8"))
            )
            _record_model_attempt(
                project_root, "translator", model_id, job_id,
                "completed",
                attempt_started, catalog_source, candidate, usage,
            )
            return {
                "valid": True,
                "record": {
                    "chunk_id": chunk_id,
                    "input_sha256": source_input_sha,
                    "output_sha256": output_sha,
                    "output_path": str(formal_output_path),
                    "attempt_output_path": str(output_path),
                    "attempt_id": attempt_id,
                    "model_id": model_id,
                    "job_id": job_id,
                    "session_id": running_record.get("session_id"),
                    "requested_session_id": effective_req_sid,
                    "session_continued": session_continued,
                    "session_mismatch": session_mismatch,
                    "last_message_id": last_message_id,
                    "attempt": attempt_index,
                    "attempt_kind": attempt_kind,
                    "repair_round": repair_round,
                    "state": "complete",
                    "remote_job_state": state or "UNKNOWN",
                    "artifact_state": "ARTIFACT_READY_CONFIRMED",
                    "usage": usage if isinstance(usage, dict) else {},
                },
                "validation": validation,
                "candidate_text": translated_text,
                "usage": usage,
            }

        if state not in ("completed", "failed", "interrupted"):
            _atomic_write_json(progress_path, {
                "schema_version": 1, "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records + [{**running_record, "state": "outcome_unknown"}],
            })
            raise RuntimeError(
                f"Translation chunk {chunk_id} still has non-terminal Worker job {job_id}; "
                "the job ID is saved and a later run must resume this exact job, not dispatch a duplicate."
            )

        # Keep every attempt's files for diagnosis/recovery. Formal output and its
        # sidecars are never part of an attempt failure cleanup path.
        if base_draft_for_patch and output_path.is_file():
            # Preserve the patch base only inside this attempt namespace.
            _atomic_write_text(output_path, base_draft_for_patch)

        error_info = _classify_worker_error(state, remote_error, validation.reason_code)
        _record_model_attempt(
            project_root, "translator", model_id, job_id,
            f"{state or 'timeout'}_{validation.reason_code.lower()}",
            attempt_started, catalog_source, candidate, usage,
        )
        if job_id:
            try:
                core.CLIENT.cancel_worker(job_id=job_id, raw_root=project_root)
            except Exception:
                pass
        _note_worker_rate_limit(
            remote_error, model_id=model_id,
            reason_code="EMPTY_OUTPUT" if not translated_text.strip() else validation.reason_code,
            remote_state=state,
        )
        return {
            "valid": False,
            "model_id": model_id,
            "job_id": job_id,
            "session_id": running_record.get("session_id"),
            "requested_session_id": effective_req_sid,
            "session_continued": session_continued,
            "session_mismatch": session_mismatch,
            "last_message_id": last_message_id,
            "remote_state": state,
            "remote_error": remote_error,
            "error_info": error_info,
            "candidate_text": translated_text,
            "validation": validation,
            "usage": usage if isinstance(usage, dict) else {},
        }
    except Exception as exc:
        import traceback as _tb
        orig_exc_summary = f"{type(exc).__name__}: {exc}"
        orig_tb = _tb.format_exc()
        print(f"[Translator Exception] chunk={chunk_id} job_id={job_id} error={orig_exc_summary}\n{orig_tb}", flush=True)
        if job_id:
            try:
                _atomic_write_json(progress_path, {
                    "schema_version": 1, "asset_name": asset_name,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "chunks": new_records + [{
                        **running_record,
                        "state": "outcome_unknown",
                        "last_exception": orig_exc_summary,
                        "last_traceback": orig_tb,
                    }],
                })
            except Exception as checkpoint_exc:
                raise RuntimeError(
                    f"Translator job {job_id} exists but its checkpoint could not be persisted "
                    f"(original error: {orig_exc_summary}); inspect the saved local CLI job record before any retry."
                ) from checkpoint_exc
            _record_model_attempt(
                project_root, "translator", model_id, job_id, "outcome_unknown",
                attempt_started, catalog_source, candidate,
            )
            raise RuntimeError(
                f"Translator job {job_id} may still be active after an exception ({orig_exc_summary}); "
                "resume this exact job instead of dispatching a duplicate."
            ) from exc
        is_pre_submission_block = (
            getattr(exc, "job_created", None) is False
            and getattr(exc, "subprocess_started", None) is False
        )
        _atomic_write_json(progress_path, {
            "schema_version": 1, "asset_name": asset_name,
            "prompt_version": TRANSLATION_PROMPT_VERSION,
            "chunks": new_records + [{
                **starting_record,
                "state": "dispatch_blocked" if is_pre_submission_block else "outcome_unknown",
                "job_created": False if is_pre_submission_block else starting_record.get("job_created"),
                "subprocess_started": False if is_pre_submission_block else starting_record.get("subprocess_started"),
                "remote_error": orig_exc_summary[:500],
            }],
        })
        _record_model_attempt(
            project_root, "translator", model_id, None,
            "dispatch_blocked" if is_pre_submission_block else "start_outcome_unknown",
            attempt_started, catalog_source, candidate,
        )
        raise RuntimeError(
            f"Translator dispatch for chunk {chunk_id} raised before a job_id was returned; "
            "inspect the saved local CLI job record before any retry."
        ) from exc


_INCOMPLETE_STATES = frozenset({
    "starting",
    "running",
    "queued",
    "pending",
    "unknown",
    "outcome_unknown",
    "artifact_ready_unconfirmed",
    "start_outcome_unknown",
})


def _collect_historical_candidates_by_sha(
    *,
    output_dir: Path,
    asset_name: str,
    previous_records: list[dict] | None,
    progress_records: list[dict],
) -> dict[str, list[dict]]:
    """Index verified historical chunk candidates by exact source SHA-256 (never fuzzy)."""
    by_sha: dict[str, list[dict]] = {}
    seen_keys: set[tuple[str, str]] = set()

    def _add(entry: dict) -> None:
        if not isinstance(entry, dict):
            return
        cid = str(entry.get("chunk_id") or "").strip()
        in_sha = str(entry.get("input_sha256") or entry.get("input_signature") or "").strip()
        out_sha = str(entry.get("output_sha256") or "").strip()
        if not cid or not in_sha or not out_sha:
            return
        out_path_raw = str(entry.get("output_path") or "").strip()
        out_path = Path(out_path_raw) if out_path_raw else (output_dir / f"{cid}.zh.md")
        key = (cid, out_sha)
        if key in seen_keys:
            return
        seen_keys.add(key)
        normalized = dict(entry)
        normalized["chunk_id"] = cid
        normalized["input_sha256"] = in_sha
        normalized["output_sha256"] = out_sha
        normalized["output_path"] = str(out_path)
        by_sha.setdefault(in_sha, []).append(normalized)

    for item in (previous_records or []):
        _add(item)
    for item in progress_records:
        _add(item)
    if output_dir.is_dir():
        for wr_path in sorted(output_dir.glob("*.zh.md.worker_result.json")):
            try:
                wr = json.loads(wr_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(wr, dict):
                continue
            cid = wr_path.name[: -len(".zh.md.worker_result.json")]
            if not cid.startswith(f"{asset_name}_"):
                continue
            wr_entry = {
                "chunk_id": cid,
                "asset_name": asset_name,
                "input_sha256": wr.get("input_signature") or wr.get("input_sha256"),
                "output_sha256": wr.get("output_sha256"),
                "output_path": wr.get("output_path") or str(output_dir / f"{cid}.zh.md"),
                "job_id": wr.get("job_id"),
                "session_id": wr.get("session_id"),
                "model_id": wr.get("model_id"),
                "remote_job_state": wr.get("remote_job_state"),
                "state": "complete" if wr.get("remote_job_state") == "completed" else wr.get("remote_job_state"),
                "prompt_version": wr.get("prompt_version"),
                "protected_chunk_sha256": wr.get("protected_chunk_sha256"),
                "protection_manifest": wr.get("protection_manifest"),
            }
            _add(wr_entry)
    return by_sha


def _protection_items_compatible(cand_manifest: Any, current_manifest: Any) -> bool:
    if cand_manifest is None:
        return True
    if not isinstance(cand_manifest, dict):
        return False
    cand_items = cand_manifest.get("items")
    if not isinstance(cand_items, list):
        return False
    cur_items = [
        (it.placeholder_id, it.original_text, it.entity_type, it.start_offset, it.content_sha256)
        for it in getattr(current_manifest, "items", [])
    ]
    old_items = [
        (
            it.get("placeholder_id"),
            it.get("original_text"),
            it.get("entity_type"),
            it.get("start_offset"),
            it.get("content_sha256"),
        )
        for it in cand_items
        if isinstance(it, dict)
    ]
    return old_items == cur_items


def _find_reusable_historical_candidate(
    *,
    candidates: list[dict],
    asset_name: str,
    chunk_id: str,
    source_chunk: str,
    input_sha: str,
    protected_chunk_sha: str,
    protection_manifest: Any,
    diagnostics_root: Path,
    consumed_candidates: set[tuple[str, str]],
) -> tuple[dict, str, Path] | None:
    """Strictly verify all 10 invariants before reusing a historical candidate across chunk_ids."""
    for cand in candidates:
        cand_cid = str(cand.get("chunk_id") or "")
        cand_asset = str(cand.get("asset_name") or "")
        if cand_asset and cand_asset != asset_name:
            continue
        if not cand_cid.startswith(f"{asset_name}_"):
            continue
        cand_prompt = cand.get("prompt_version")
        if cand_prompt is not None and cand_prompt != TRANSLATION_PROMPT_VERSION:
            continue
        cand_prot_sha = cand.get("protected_chunk_sha256")
        if cand_prot_sha is not None and cand_prot_sha != protected_chunk_sha:
            continue
        if not _protection_items_compatible(cand.get("protection_manifest"), protection_manifest):
            continue

        cand_state = str(cand.get("state") or "").strip().lower()
        cand_remote_state = str(cand.get("remote_job_state") or "").strip().lower()
        if cand_state in _INCOMPLETE_STATES or cand_remote_state in _INCOMPLETE_STATES:
            continue
        if cand_remote_state != "completed" and cand_state not in {"complete", "completed"}:
            continue
        if not str(cand.get("job_id") or "").strip():
            continue

        cand_path = Path(str(cand.get("output_path") or ""))
        if not cand_path.is_file():
            continue
        cand_out_sha = str(cand.get("output_sha256") or "")
        consume_key = (str(cand_path.resolve()), cand_out_sha)
        if consume_key in consumed_candidates:
            continue

        cand_text = cand_path.read_text(encoding="utf-8", errors="replace")
        if _sha256_bytes(cand_text.encode("utf-8")) != cand_out_sha:
            continue

        diag_src = diagnostics_root / cand_cid / "source_chunk.txt"
        if diag_src.is_file():
            diag_src_text = diag_src.read_text(encoding="utf-8", errors="replace")
            if diag_src_text != source_chunk or _sha256_bytes(diag_src_text.encode("utf-8")) != input_sha:
                continue

        if not _is_validation_valid(validate_translation_chunk(source_chunk, cand_text)):
            continue

        return cand, cand_text, cand_path
    return None


def _translate_text_asset(
    project_root: str,
    asset_name: str,
    source_text: str,
    output_dir: Path,
    model_candidates: list[dict],
    catalog_source: str,
    allow_over_limit: bool,
    timeout_seconds: int,
    previous_records: list[dict] | None = None,
    forced_chunk_ids: set[str] | None = None,
    reviewer_feedback: dict[str, str] | None = None,
    context_translation_enabled: bool = False,
    translation_dir: Path | None = None,
    paper_context: dict | None = None,
    full_paper_source_text: str | None = None,
    full_paper_source_sha: str | None = None,
    extra_verified_texts: list[str] | None = None,
    pdf_path: Path | None = None,
    one_chunk_per_paragraph: bool = False,
) -> tuple[str, list[dict]]:
    if context_translation_enabled:
        if translation_dir is None or not isinstance(paper_context, dict) or not paper_context.get("paper_meta"):
            raise RuntimeError(
                "[Context Translation Fail-Closed] Context-continuous translation is enabled, "
                "but translation_dir or initialized paper_context is missing."
            )

    if one_chunk_per_paragraph:
        normalized_source = (source_text or "").replace("\r\n", "\n").replace("\r", "\n")
        paragraphs = [
            paragraph.strip()
            for paragraph in re.split(r"\n[ \t]*\n", normalized_source)
            if paragraph.strip()
        ]
        chunks = [
            chunk
            for paragraph in paragraphs
            for chunk in _split_translation_chunks(paragraph)
        ]
    else:
        chunks = _split_translation_chunks(source_text)
    if not chunks:
        return "", []

    progress_path = output_dir / "chunks_manifest.json"
    diagnostics_root = output_dir.parent / "diagnostics"
    progress_records: list[dict] = []
    try:
        progress_payload = json.loads(progress_path.read_text(encoding="utf-8"))
        if (
            progress_payload.get("asset_name") == asset_name
            and progress_payload.get("prompt_version") == TRANSLATION_PROMPT_VERSION
        ):
            progress_records = progress_payload.get("chunks", [])
    except (OSError, json.JSONDecodeError, AttributeError):
        progress_records = []

    previous = {
        item.get("chunk_id"): item
        for item in (previous_records or [])
        if isinstance(item, dict) and item.get("chunk_id")
    }
    previous.update({
        item.get("chunk_id"): item
        for item in progress_records
        if isinstance(item, dict) and item.get("chunk_id")
    })
    historical_by_sha = _collect_historical_candidates_by_sha(
        output_dir=output_dir,
        asset_name=asset_name,
        previous_records=previous_records,
        progress_records=progress_records,
    )
    consumed_historical_candidates: set[tuple[str, str]] = set()
    new_records: list[dict] = []
    translated_parts: list[str] = []
    source_recovery_required_chunks: list[dict[str, Any]] = []
    total_chunks = len(chunks)
    slot_scope = _sha256_bytes(str(output_dir.resolve()).encode("utf-8"))[:8]
    max_repairs_per_chunk = min(3, max(2, len(model_candidates)))
    max_total_attempts_per_chunk = min(
        max(16, len(model_candidates)),
        max(4, len(model_candidates) * 2),
    )

    _agent_policy_file = Path(project_root) / ".opencode" / "agents" / "wechat-translator.md"
    agent_policy_sha256 = (
        _sha256_bytes(_agent_policy_file.read_bytes()) if _agent_policy_file.is_file() else ""
    )
    authorized_model_ids = {
        str(c.get("model_id"))
        for c in model_candidates
        if isinstance(c, dict) and c.get("model_id")
    }
    prefix_ctx: dict | None = None
    active_session_chains: dict[str, dict] = {}
    upstream_retranslated_chunk_ids: set[str] = set()
    if context_translation_enabled and paper_context is not None:
        first_input_sha = _sha256_bytes(chunks[0].encode("utf-8"))
        first_chunk_id = f"{asset_name}_0001_{first_input_sha[:10]}"
        first_old = previous.get(first_chunk_id) or {}
        first_snap_raw = first_old.get("pre_context_snapshot")
        first_snap_path = (
            Path(str(first_snap_raw))
            if first_snap_raw
            else (snapshots_dir_path(translation_dir) / f"{first_chunk_id}.pre_context.json")
        )
        prefix_ctx = build_initial_prefix_context(
            paper_context,
            first_snap_path if first_snap_path.is_file() else None,
            asset_name=asset_name,
        )

    from scripts.provenance_gate import (
        PROVENANCE_GATE_VERSION,
        build_paper_provenance_index,
        is_provenance_gate_enabled,
        run_provenance_gate,
    )

    provenance_gate_enabled = is_provenance_gate_enabled()
    provenance_index = None
    eff_pdf_path = pdf_path or (output_dir.parent.parent / "paper.pdf")
    if provenance_gate_enabled:
        _full_src = full_paper_source_text if full_paper_source_text is not None else source_text
        _full_sha = full_paper_source_sha or _sha256_bytes(_full_src.encode("utf-8"))
        provenance_index = build_paper_provenance_index(
            _full_src,
            source_sha256=_full_sha,
            extra_verified_texts=extra_verified_texts,
        )

    def _run_chunk_provenance_gate(
        cid: str,
        src_chunk: str,
        out_path: Path,
        rec: dict,
    ) -> None:
        if not provenance_gate_enabled or provenance_index is None or not out_path.is_file():
            return
        cur_text = out_path.read_text(encoding="utf-8", errors="replace")
        cur_sha = _sha256_bytes(cur_text.encode("utf-8"))
        existing_pg = rec.get("provenance_gate")
        if (
            isinstance(existing_pg, dict)
            and existing_pg.get("gate_version") == PROVENANCE_GATE_VERSION
            and existing_pg.get("source_sha256") == provenance_index.source_sha256
            and existing_pg.get("final_translation_sha256") == cur_sha
        ):
            return

        _vision_cache: dict[str, Any] = {}

        def _vision_reviewer(unit: Any) -> dict[str, Any]:
            if not eff_pdf_path.is_file():
                return {
                    "decision": "UNVERIFIED",
                    "unverified_reason": "PDF_MISSING",
                    "evidence_source": "vision_model_reported",
                    "page_numbers": [],
                }
            if "loaded" not in _vision_cache:
                root = Path(project_root)
                active_pol = root / "config" / "opencode_models_policy.json"
                example_pol = root / "config" / "opencode_models_policy.example.json"
                pol = load_model_policy(active_pol if active_pol.is_file() else example_pol)
                cat_cfg = pol.get("catalog") if isinstance(pol.get("catalog"), dict) else {}

                def _res_cat(k: str, fb: str) -> Path:
                    v = Path(cat_cfg.get(k) or fb)
                    return v if v.is_absolute() else root / v

                snap = load_model_catalog(
                    cache_path=_res_cat("cache_path", "data/runtime/opencode/go_models_cost.json"),
                    metadata_path=_res_cat("metadata_path", "data/runtime/opencode/go_models_cost.meta.json"),
                    project_root=root,
                    timeout_seconds=int(cat_cfg.get("timeout_seconds", 30)),
                )
                _vision_cache["loaded"] = (root, pol, snap.models or [])
            root, pol, cat_models = _vision_cache["loaded"]
            from scripts.pdf_vision_fallback import review_semantic_unit_via_pdf_vision

            return review_semantic_unit_via_pdf_vision(
                pdf_path=eff_pdf_path,
                sub_id=f"{cid}_{unit.unit_id}",
                source_chunk=src_chunk,
                unit=unit,
                out_dir=diagnostics_root / cid / "provenance_vision",
                models=cat_models,
                policy=pol,
                project_root=root,
            )

        pg_res = run_provenance_gate(
            source_chunk=src_chunk,
            translated_text=cur_text,
            paper_index=provenance_index,
            vision_reviewer=None,
        )
        # Strict content-modification authority: provenance gate NEVER mutates body text directly.
        # Record candidate/warning evidence only so Reviewer adjudicates REPLACE or DELETE.
        audit_dict = pg_res.to_audit_dict()
        audit_dict["evidence_only"] = True
        audit_dict["body_mutated_by_program"] = False
        rec["provenance_gate"] = audit_dict
        if pg_res.modified or pg_res.status == "PROVENANCE_UNVERIFIED":
            rec["quality_status"] = "PASS_WITH_WARNING"
            rec["needs_spot_check"] = True
            print(
                f"  [溯源证据收集] {cid} 存在待审核溯源异常 (未直接改写正文，交由 Reviewer 裁决): "
                f"{pg_res.warnings[:3]}"
            )

    def _record_session_chain_step(
        sid: str | None,
        cid: str,
        out_sha: str | None,
        last_msg_id: str | None,
        *,
        continued: bool,
        dirty: bool = False,
    ) -> None:
        clean_sid = str(sid or "").strip()
        if not clean_sid:
            return
        cur = active_session_chains.get(clean_sid)
        if not continued or cur is None:
            entries: list[dict] = []
        else:
            entries = list(cur.get("entries") or [])
        if dirty:
            active_session_chains[clean_sid] = {
                "entries": entries,
                "dirty": True,
                "last_message_id": (cur or {}).get("last_message_id"),
                "last_output_sha256": (cur or {}).get("last_output_sha256"),
                "last_chunk_id": (cur or {}).get("last_chunk_id"),
                "chain_sha256": (cur or {}).get("chain_sha256"),
            }
            return
        entries.append({
            "chunk_id": cid,
            "output_sha256": str(out_sha or ""),
            "session_id": clean_sid,
            "last_message_id": str(last_msg_id or ""),
        })
        active_session_chains[clean_sid] = {
            "entries": entries,
            "dirty": bool(cur.get("dirty")) if (continued and cur is not None) else False,
            "last_message_id": str(last_msg_id or "") or None,
            "last_output_sha256": str(out_sha or "") or None,
            "last_chunk_id": cid,
            "chain_sha256": compute_session_chain_sha256(entries, mode="continued_session"),
        }

    for index, source_chunk in enumerate(chunks, 1):
        input_sha = _sha256_bytes(source_chunk.encode("utf-8"))
        chunk_id = f"{asset_name}_{index:04d}_{input_sha[:10]}"
        import dataclasses
        from scripts.scientific_protection import protect_high_risk_identifiers
        _contract_protected, _contract_manifest = protect_high_risk_identifiers(
            source_chunk,
            chunk_id=chunk_id,
        )
        _protected_chunk_sha = _sha256_bytes(_contract_protected.encode("utf-8"))
        _contract_payload = json.dumps(
            {
                "schema": "translation-input-contract-v1",
                "asset_name": asset_name,
                "chunk_id": chunk_id,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "source_sha256": input_sha,
                "protected_chunk_sha256": _protected_chunk_sha,
                "protection_manifest": dataclasses.asdict(_contract_manifest),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        input_contract_sha = _sha256_bytes(_contract_payload.encode("utf-8"))
        output_path = output_dir / f"{chunk_id}.zh.md"
        old = previous.get(chunk_id)
        force_this_chunk = bool(forced_chunk_ids and chunk_id in forced_chunk_ids)
        pre_context_sha: str | None = None
        sem_context_sha: str | None = None
        snap_path: Path | None = None

        existing_valid_draft = ""
        if old and old.get("input_sha256") == input_sha and output_path.is_file():
            existing_text = output_path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"⟦P\d+⟧", existing_text) and getattr(_contract_manifest, "items", None):
                from scripts.scientific_protection import restore_and_verify_placeholders
                from scripts.translation_validator import PLACEHOLDER_VALIDATION_ENABLED
                _restored_existing, _ph_chk = restore_and_verify_placeholders(existing_text, _contract_manifest)
                if (_ph_chk.ok or not PLACEHOLDER_VALIDATION_ENABLED) and not re.search(r"⟦P\d+⟧", _restored_existing):
                    existing_text = _restored_existing
                    _atomic_write_text(output_path, existing_text)
                    old = dict(old)
                    old["output_sha256"] = _sha256_bytes(output_path.read_bytes())
            output_sha = _sha256_bytes(output_path.read_bytes())
            val_src_info = _resolve_chunk_validation_source(
                source_chunk=source_chunk,
                input_sha=input_sha,
                old_record=old,
                chunk_diag_dir=diagnostics_root / chunk_id,
                chunk_id=chunk_id,
                pdf_path=eff_pdf_path,
            )
            eff_validation_source = val_src_info["source_text"]
            context_compatible = True
            if reviewer_feedback is not None and not force_this_chunk and context_translation_enabled and paper_context is not None:
                context_compatible, _ctx_reason = verify_unchanged_chunk_for_localized_repair(
                    translation_dir=translation_dir,
                    chunk_id=chunk_id,
                    old_record=old,
                    live_context=paper_context,
                )
            elif context_translation_enabled and paper_context is not None and prefix_ctx is not None:
                context_compatible, _ctx_reason = verify_chunk_context_compatibility(
                    translation_dir=translation_dir,
                    chunk_id=chunk_id,
                    source_chunk=source_chunk,
                    old_record=old,
                    live_context=paper_context,
                    prefix_ctx=prefix_ctx,
                    active_session_chains=active_session_chains,
                    upstream_retranslated_chunk_ids=upstream_retranslated_chunk_ids,
                    current_prompt_version=TRANSLATION_PROMPT_VERSION,
                    current_agent_policy_sha256=agent_policy_sha256,
                    authorized_model_ids=authorized_model_ids,
                    current_input_contract_sha256=input_contract_sha,
                )
            vision_translation_unvalidated = bool(
                old.get("vision_translation_unvalidated")
                or old.get("recovery_mode") in _ACCEPTED_RECOVERY_MODES
                or old.get("validation_source_mode") in {"chunk_vision_recovery", "subchunk_vision_composite"}
            )
            _reuse_val = (
                validate_translation_chunk(eff_validation_source, existing_text)
                if val_src_info["usable"] and not vision_translation_unvalidated
                else None
            )
            if (
                val_src_info["usable"]
                and old.get("output_sha256") == output_sha
                and not re.search(r"⟦P\d+⟧", existing_text)
                and str(old.get("state") or "").strip().lower() not in _INCOMPLETE_STATES
                and (
                    vision_translation_unvalidated
                    or (_reuse_val is not None and _is_validation_valid(_reuse_val))
                )
            ):
                if not force_this_chunk and context_compatible:
                    reused_rec = dict(old)
                    if val_src_info["provenance"] == "historical_equivalence_verified":
                        reused_rec["validation_source_provenance"] = "historical_equivalence_verified"
                    elif val_src_info["provenance"] == "legacy_rebuilt_and_reverified":
                        reused_rec["validation_source_mode"] = val_src_info["mode"]
                        reused_rec["validation_source_provenance"] = "legacy_rebuilt_and_reverified"
                        reused_rec["validation_source_sha256"] = val_src_info["source_sha256"]
                        reused_rec["validation_result_summary"] = {
                            "is_valid": None if vision_translation_unvalidated else True,
                            "reason_code": "SKIPPED_BY_USER_REQUEST" if vision_translation_unvalidated else str(getattr(_reuse_val, "reason_code", "PASS")),
                            "normalizer_version": NORMALIZER_VERSION,
                            "validated_against_source_sha256": None if vision_translation_unvalidated else val_src_info["source_sha256"],
                            "validated_output_sha256": output_sha,
                        }
                    consumed_historical_candidates.add((str(output_path.resolve()), output_sha))
                    if provenance_gate_enabled:
                        _run_chunk_provenance_gate(chunk_id, source_chunk, output_path, reused_rec)
                        existing_text = output_path.read_text(encoding="utf-8", errors="replace")
                        output_sha = reused_rec.get("output_sha256") or _sha256_bytes(output_path.read_bytes())
                    new_records.append(reused_rec)
                    translated_parts.append(existing_text.strip())
                    if context_translation_enabled and paper_context is not None and prefix_ctx is not None:
                        sstate = paper_context.get("session_state") or {}
                        reused_sid = old.get("session_id")
                        reused_msg_id = old.get("last_verified_message_id") or old.get("last_message_id")
                        contam = set(sstate.get("contaminated_sessions") or [])
                        safe_sid = reused_sid if (reused_sid and reused_sid not in contam) else sstate.get("active_session_id")
                        advance_prefix_context_in_memory(
                            prefix_ctx,
                            asset_name=asset_name,
                            chunk_id=chunk_id,
                            source_chunk=source_chunk,
                            translated_chunk=existing_text,
                        )
                        _record_session_chain_step(
                            reused_sid,
                            chunk_id,
                            output_sha,
                            reused_msg_id,
                            continued=bool(old.get("session_continued")),
                        )
                        already_in_history = any(
                            isinstance(h, dict)
                            and h.get("chunk_id") == chunk_id
                            and h.get("status") == "verified"
                            for h in (sstate.get("session_history") or [])
                        )
                        already_in_rolling = any(
                            isinstance(r, str) and r.startswith(f"[{chunk_id}]")
                            for r in (paper_context.get("rolling_summary") or [])
                        )
                        if not (already_in_history and already_in_rolling) or bool((reused_rec.get("provenance_gate") or {}).get("modified")):
                            update_context_after_verified_chunk(
                                translation_dir,
                                paper_context,
                                asset_name=asset_name,
                                chunk_id=chunk_id,
                                source_chunk=source_chunk,
                                translated_chunk=existing_text,
                                session_id=safe_sid,
                                last_message_id=reused_msg_id,
                                model_id=old.get("model_id"),
                                job_id=old.get("job_id"),
                            )
                        elif safe_sid and sstate.get("active_session_id") != safe_sid:
                            sstate["active_session_id"] = safe_sid
                    _atomic_write_json(
                        progress_path,
                        {
                            "schema_version": 1,
                            "asset_name": asset_name,
                            "prompt_version": TRANSLATION_PROMPT_VERSION,
                            "chunks": new_records,
                        },
                    )
                    print(f"  [Translator] Reusing verified chunk {chunk_id} ({index}/{total_chunks})")
                    continue
                existing_valid_draft = existing_text

        if context_translation_enabled and paper_context is not None and prefix_ctx is not None:
            upstream_retranslated_chunk_ids.add(chunk_id)
            if old and old.get("session_id"):
                _record_session_chain_step(
                    old.get("session_id"),
                    chunk_id,
                    old.get("output_sha256"),
                    old.get("last_verified_message_id") or old.get("last_message_id"),
                    continued=True,
                    dirty=True,
                )
            try:
                snap_path, pre_context_sha = save_pre_chunk_snapshot(translation_dir, chunk_id, prefix_ctx)
                sem_context_sha = compute_semantic_context_sha256(prefix_ctx)
            except Exception as ctx_exc:
                raise RuntimeError(
                    f"[Context Translation Fail-Closed] Failed persisting pre-context snapshot for {chunk_id}: {ctx_exc}"
                ) from ctx_exc

        if not force_this_chunk and not context_translation_enabled and input_sha in historical_by_sha:
            reusable = _find_reusable_historical_candidate(
                candidates=historical_by_sha[input_sha],
                asset_name=asset_name,
                chunk_id=chunk_id,
                source_chunk=source_chunk,
                input_sha=input_sha,
                protected_chunk_sha=_protected_chunk_sha,
                protection_manifest=_contract_manifest,
                diagnostics_root=diagnostics_root,
                consumed_candidates=consumed_historical_candidates,
            )
            if reusable is not None:
                cand, cand_text, cand_path = reusable
                cand_out_sha = str(cand.get("output_sha256") or "")
                consumed_historical_candidates.add((str(cand_path.resolve()), cand_out_sha))
                if cand_path.resolve() != output_path.resolve():
                    _atomic_write_text(output_path, cand_text)
                reused_record = {
                    "chunk_id": chunk_id,
                    "asset_name": asset_name,
                    "state": "complete",
                    "input_sha256": input_sha,
                    "input_contract_sha256": input_contract_sha,
                    "protected_chunk_sha256": _protected_chunk_sha,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "output_path": str(output_path),
                    "output_sha256": cand_out_sha,
                    "model_id": cand.get("model_id"),
                    "reused": True,
                    "reused_from": {
                        "chunk_id": cand.get("chunk_id"),
                        "job_id": cand.get("job_id"),
                        "session_id": cand.get("session_id"),
                        "model_id": cand.get("model_id"),
                        "output_path": str(cand_path),
                        "output_sha256": cand_out_sha,
                        "input_sha256": cand.get("input_sha256"),
                    },
                    "recovery_count": 0,
                    "repair_count": 0,
                    "attempts_history": [],
                }
                if provenance_gate_enabled:
                    _run_chunk_provenance_gate(chunk_id, source_chunk, output_path, reused_record)
                    cand_text = output_path.read_text(encoding="utf-8", errors="replace")
                new_records.append(reused_record)
                translated_parts.append(cand_text.strip())
                _atomic_write_json(
                    progress_path,
                    {
                        "schema_version": 1,
                        "asset_name": asset_name,
                        "prompt_version": TRANSLATION_PROMPT_VERSION,
                        "chunks": new_records,
                    },
                )
                print(
                    f"  [Translator] Safely reused historical candidate {cand.get('chunk_id')} -> {chunk_id} "
                    f"({index}/{total_chunks}, job={cand.get('job_id')})"
                )
                continue

        active_resume = old if (
            not force_this_chunk
            and old and old.get("input_sha256") == input_sha
            and old.get("state") in {"starting", "running", "outcome_unknown", "artifact_ready_unconfirmed"}
        ) else None
        if active_resume:
            _chunk_diag_dir = diagnostics_root / chunk_id
            _decision = reconcile_chunk_intent(
                record=active_resume,
                project_root=project_root,
                worker_slot=f"{asset_name}:{chunk_id}",
                diagnostics_dir=_chunk_diag_dir,
                client=core.CLIENT,
            )
            if _decision.action == ACTION_BLOCK_UNKNOWN:
                raise RuntimeError(
                    f"Translation chunk {chunk_id} has an unresolved worker-start intent "
                    f"({_decision.reason}: {_decision.evidence}). "
                    "Reconcile the saved local OpenCode CLI job record before dispatching another task."
                )
            elif _decision.action == ACTION_RETRY_NEW_ATTEMPT:
                print(
                    f"  [Translator] Reconciled {chunk_id} -> retry new attempt "
                    f"(reason={_decision.reason}, evidence={_decision.evidence})"
                )
                active_resume = None
            elif _decision.action == ACTION_RESUME_JOB and _decision.job_id and not active_resume.get("job_id"):
                print(
                    f"  [Translator] Reconciled {chunk_id} -> resume job {_decision.job_id} "
                    f"(reason={_decision.reason})"
                )
                active_resume = {
                    **active_resume,
                    "job_id": _decision.job_id,
                    "submission_stage": STAGE_SUBMITTED,
                }
        chunk_deadline = time.monotonic() + max(timeout_seconds, 450) * max(1, min(len(model_candidates), 4))
        attempt_history: list[dict] = list((old or {}).get("attempts_history", []) if old and old.get("input_sha256") == input_sha else [])
        prior_failed_models = {
            item.get("model_id"): item
            for item in attempt_history
            if isinstance(item, dict)
            and item.get("attempt_kind") == "initial"
            and item.get("input_contract_sha256") == input_contract_sha
        }
        REPAIR_PROMPT_VERSION = "2026-11-19-nonregression-repair"
        repair_count = sum(
            1 for item in attempt_history
            if isinstance(item, dict)
            and item.get("attempt_kind") == "repair"
            and item.get("input_contract_sha256") == input_contract_sha
            and item.get("repair_prompt_version") == REPAIR_PROMPT_VERSION
        )
        total_attempts = 0
        def _try_recover_from_diagnostics(
            *,
            diagnostics_root: Path,
            chunk_id: str,
            source_chunk: str,
            input_sha: str,
            output_path: Path,
            old_record: dict | None,
            attempt_history: list[dict],
        ) -> dict | None:
            """Safely reuse a verified historical attempt from diagnostics/<chunk_id>/
            only when source_chunk hash matches, output is non-empty, and current
            validate_translation_chunk() passes. Prefers earliest valid initial attempt."""
            chunk_diag_dir = diagnostics_root / chunk_id
            if not chunk_diag_dir.is_dir():
                return None

            src_diag_path = chunk_diag_dir / "source_chunk.txt"
            source_verified = bool(old_record and old_record.get("input_sha256") == input_sha)
            if src_diag_path.is_file():
                diag_src_sha = _sha256_bytes(src_diag_path.read_text(encoding="utf-8", errors="replace").encode("utf-8"))
                if diag_src_sha != input_sha:
                    return None
                source_verified = True
            if not source_verified:
                return None

            candidates: list[tuple[int, int, str, Path]] = []
            for p in chunk_diag_dir.glob("attempt_*.zh.md"):
                m = re.match(r"^attempt_(\d+)_(initial|repair)_(.+)\.zh\.md$", p.name)
                if not m:
                    continue
                seq = int(m.group(1))
                kind_rank = 0 if m.group(2) == "initial" else 1
                candidates.append((kind_rank, seq, p.name, p))
            candidates.sort(key=lambda x: (x[0], x[1], x[2]))

            for _, _, _, cand_path in candidates:
                text = cand_path.read_text(encoding="utf-8", errors="replace").strip()
                if not text:
                    continue
                if _contract_manifest.items:
                    from scripts.scientific_protection import restore_and_verify_placeholders
                    from scripts.translation_validator import PLACEHOLDER_VALIDATION_ENABLED
                    restored_text, ph_chk = restore_and_verify_placeholders(text, _contract_manifest)
                    if ph_chk.ok or not PLACEHOLDER_VALIDATION_ENABLED:
                        text = restored_text.strip()
                recheck = validate_translation_chunk(source_chunk, text)
                if not _is_validation_valid(recheck):
                    continue
                _atomic_write_text(output_path, text + "\n")
                out_sha = _sha256_bytes(output_path.read_bytes())
                model_id = None
                val_json_path = cand_path.with_suffix("").with_suffix(".validation.json")
                if val_json_path.is_file():
                    try:
                        model_id = json.loads(val_json_path.read_text(encoding="utf-8")).get("model_id")
                    except Exception:
                        model_id = None
                return {
                    "chunk_id": chunk_id,
                    "state": "completed",
                    "input_sha256": input_sha,
                    "output_path": str(output_path),
                    "output_sha256": out_sha,
                    "model_id": model_id or "diagnostics-recovered",
                    "reused_from_diagnostics": True,
                    "reused_candidate": str(cand_path),
                    "recovery_count": len(attempt_history),
                    "repair_count": 0,
                    "attempts_history": attempt_history,
                }
            return None


        success_record = None
        if active_resume is None and not force_this_chunk and not context_translation_enabled:
            success_record = _try_recover_from_diagnostics(
                diagnostics_root=diagnostics_root,
                chunk_id=chunk_id,
                source_chunk=source_chunk,
                input_sha=input_sha,
                output_path=output_path,
                old_record=old,
                attempt_history=attempt_history,
            )
            if success_record is not None:
                print(
                    f"  [Translator] Reused verified historical diagnostics for {chunk_id} "
                    f"({index}/{total_chunks}) from {Path(success_record['reused_candidate']).name}"
                )
        last_validation_hint = (reviewer_feedback or {}).get(chunk_id, "")
        best_candidate_draft = existing_valid_draft
        best_validation: TranslationValidationResult | None = (
            TranslationValidationResult(
                is_valid=False,
                reason_code="REVIEWER_FEEDBACK",
                summary=last_validation_hint[:300] or "Translation Reviewer requested targeted revision.",
            )
            if force_this_chunk and existing_valid_draft and last_validation_hint
            else None
        )

        ordered_candidates = _prioritize_existing_job_for_resume(
            model_candidates if active_resume is not None else _order_available_candidates(model_candidates),
            active_resume,
        )
        transient_retry_pool: list[dict] = []
        eff_pdf_path = pdf_path or (output_path.parent.parent.parent / "paper.pdf")
        chunk_numeric_failure: Any = None
        chunk_vision_attempted = False
        chunk_vision_failure: dict[str, Any] = {}
        subchunk_srr_list: list[dict[str, Any]] = []

        def _try_chunk_numeric_vision_recovery(
            trigger_val: Any, *, phase_label: str, ctx_brief: str = "",
            candidate_translation: str | None = None,
        ) -> bool:
            nonlocal chunk_vision_attempted, chunk_numeric_failure, success_record
            if not _is_numeric_validation_failure(trigger_val):
                return False
            chunk_numeric_failure = trigger_val
            if chunk_vision_attempted:
                return False
            chunk_vision_attempted = True
            print(
                f"  [强制视觉恢复] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) "
                f"{phase_label}阶段触发数值校验失败 ({_validation_reason_code(trigger_val)})，调用 PDF 视觉恢复..."
            )
            vis_rec, _vis_zh, vis_src = _attempt_chunk_pdf_vision_recovery(
                project_root=project_root,
                pdf_path=eff_pdf_path,
                target_id=chunk_id,
                source_text=source_chunk,
                input_sha=input_sha,
                out_path=output_path,
                evidence_dir=diagnostics_root / chunk_id,
                context_brief=ctx_brief,
                original_validation=trigger_val,
                failure_out=chunk_vision_failure,
                candidate_translation=candidate_translation,
            )
            if vis_rec and vis_src:
                val_src_path = diagnostics_root / chunk_id / "validation_source.md"
                _atomic_write_text(val_src_path, vis_src.strip() + "\n")
                vis_rec["validation_source_mode"] = "chunk_vision_recovery"
                vis_rec["validation_source_sha256"] = vis_rec["visual_source_sha256"]
                vis_rec["input_contract_sha256"] = input_contract_sha
                vis_rec["agent_policy_sha256"] = agent_policy_sha256
                vis_rec["recovery_count"] = len(attempt_history)
                vis_rec["repair_count"] = repair_count
                vis_rec["attempts_history"] = attempt_history
                success_record = vis_rec
                return True
            return False

        def _run_candidate_pass(candidate_list: list[dict], *, pass_num: int) -> None:
            nonlocal active_resume, repair_count, total_attempts, success_record
            nonlocal last_validation_hint, best_candidate_draft, best_validation
            nonlocal chunk_numeric_failure
            candidate_list = _apply_model_success_preference(
                project_root,
                candidate_list,
                role="translator",
                task_scope="pdf_text_translation",
                active_job=active_resume,
            )
            for attempt_index, candidate in enumerate(candidate_list, 1):
                if success_record is not None or total_attempts >= max_total_attempts_per_chunk or time.monotonic() >= chunk_deadline:
                    break
                model_id = candidate["model_id"]
                resuming_job = bool(active_resume and active_resume.get("model_id") == model_id)
                if active_resume and not resuming_job:
                    continue

                if not resuming_job:
                    blocked, rem_s, block_reason = _is_model_temporarily_unavailable(model_id)
                    if blocked and rem_s > 65.0 and any(
                        not _is_model_temporarily_unavailable(c["model_id"])[0]
                        for c in candidate_list
                    ):
                        print(
                            f"  [模型跳过] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                            f"模型={model_id} 暂时不可用 (剩余 ~{rem_s:.0f}s: {block_reason[:80]})，切换下一个已授权模型。"
                        )
                        continue

                # If Reviewer flagged an already-valid draft, go directly to surgical repair on the primary healthy model;
                # never fall back to full-block initial retranslation if localized repair budget is exhausted.
                if force_this_chunk and best_candidate_draft and best_validation is not None:
                    if repair_count >= max_repairs_per_chunk:
                        break
                    outcome = None
                elif (
                    pass_num > 1
                    and model_id in prior_failed_models
                    and best_candidate_draft
                    and best_validation is not None
                    and not best_validation.is_valid
                    and chunk_numeric_failure is None
                    and repair_count < max_repairs_per_chunk
                ):
                    outcome = None
                else:
                    prev_failed = prior_failed_models.get(model_id) if (pass_num == 1 and not resuming_job and not force_this_chunk) else None
                    skip_blind_initial = bool(
                        prev_failed
                        and prev_failed.get("remote_state") == "completed"
                        and prev_failed.get("candidate_draft_path")
                        and Path(str(prev_failed["candidate_draft_path"])).is_file()
                    )

                    outcome = None
                    if skip_blind_initial:
                        saved_draft_path = Path(str(prev_failed["candidate_draft_path"]))
                        saved_draft = saved_draft_path.read_text(encoding="utf-8", errors="replace")
                        saved_for_check = saved_draft
                        if _contract_manifest.items:
                            from scripts.scientific_protection import restore_and_verify_placeholders
                            from scripts.translation_validator import PLACEHOLDER_VALIDATION_ENABLED
                            _restored_saved, _ph_chk = restore_and_verify_placeholders(saved_draft, _contract_manifest)
                            if _ph_chk.ok or not PLACEHOLDER_VALIDATION_ENABLED:
                                saved_for_check = _restored_saved
                        recheck = validate_translation_chunk(source_chunk, saved_for_check)
                        if _is_numeric_validation_failure(recheck):
                            chunk_numeric_failure = recheck
                            if _try_chunk_numeric_vision_recovery(recheck, phase_label="resumed_candidate", candidate_translation=saved_for_check):
                                break
                            # Do not try another text model against the same suspect extracted source.
                            break
                        if not _is_validation_valid(recheck) and not best_candidate_draft:
                            best_candidate_draft = saved_for_check
                            best_validation = recheck
                            last_validation_hint = recheck.format_repair_instructions() if recheck is not None else ""
                        # Phase 1: skip already-attempted initial model; do not run repair until all authorized models have initial attempts.
                        continue
                    else:
                        total_attempts += 1
                        remaining_budget = max(30, int(chunk_deadline - time.monotonic()))
                        worker_slot = (
                            str(active_resume.get("worker_slot") or "")
                            if resuming_job
                            else f"translator_{asset_name}_{index}_{slot_scope}"
                        )
                        attempt_sig = (
                            str(active_resume.get("attempt_input_sha") or input_sha)
                            if resuming_job
                            else (
                                _sha256_bytes(f"{input_sha}:avoid:{len(attempt_history)}:{model_id}".encode("utf-8"))
                                if (last_validation_hint or pass_num > 1 or force_this_chunk)
                                else input_sha
                            )
                        )
                        attempt_id = (
                            str(active_resume.get("attempt_id") or new_attempt_id())
                            if resuming_job else new_attempt_id()
                        )
                        artifact_instruction = worker_artifact_instruction(
                            role="translator", model_id=model_id,
                            input_signature=attempt_sig, final_path=output_path,
                            attempt_id=attempt_id,
                        )
                        from scripts.scientific_protection import protect_high_risk_identifiers
                        _canon_doi = None
                        _bundle_p = output_path.parent.parent.parent / "full_paper_bundle.json"
                        if _bundle_p.exists():
                            try:
                                _canon_doi = (json.loads(_bundle_p.read_text(encoding="utf-8")).get("doi") or "").strip() or None
                            except Exception:
                                _canon_doi = None
                        _protected_chunk, _protection_manifest = protect_high_risk_identifiers(
                            source_chunk, chunk_id=chunk_id, attempt_id=attempt_sig, canonical_doi=_canon_doi
                        )
                        attempt_session_id = None
                        ctx_brief = ""
                        pre_call_chain_info: dict = {}
                        if context_translation_enabled and paper_context is not None:
                            ctx_base = prefix_ctx if prefix_ctx is not None else paper_context
                            if resuming_job:
                                attempt_session_id = active_resume.get("requested_session_id") or active_resume.get("session_id")
                            else:
                                sstate = paper_context.get("session_state") or {}
                                cand_sid = sstate.get("active_session_id")
                                contam = set(sstate.get("contaminated_sessions") or [])
                                cand_chain = active_session_chains.get(str(cand_sid)) if cand_sid else None
                                if (
                                    cand_sid
                                    and cand_sid not in contam
                                    and not force_this_chunk
                                    and not (cand_chain and cand_chain.get("dirty"))
                                ):
                                    attempt_session_id = str(cand_sid)
                            ctx_src = ctx_base if attempt_session_id else (
                                load_pre_chunk_snapshot(snap_path) if snap_path is not None else ctx_base
                            )
                            ctx_brief = _require_context_brief(
                                ctx_src,
                                translation_dir=translation_dir,
                                context_translation_enabled=True,
                                model_context_tokens=candidate.get("context_tokens") or candidate.get("context_length"),
                                is_session_continuation=bool(attempt_session_id),
                                asset_name=asset_name,
                            )
                            _pre_chain = active_session_chains.get(str(attempt_session_id)) if attempt_session_id else None
                            _chain_mode = "continued_session" if (attempt_session_id and _pre_chain and not _pre_chain.get("dirty")) else "isolated_new_session"
                            pre_call_chain_info = {
                                "session_chain_mode": _chain_mode,
                                "parent_session_id": str(attempt_session_id) if _chain_mode == "continued_session" else None,
                                "parent_message_id": (_pre_chain or {}).get("last_message_id") if _chain_mode == "continued_session" else None,
                                "parent_chunk_id": (_pre_chain or {}).get("last_chunk_id") if _chain_mode == "continued_session" else None,
                                "parent_chunk_output_sha256": (_pre_chain or {}).get("last_output_sha256") if _chain_mode == "continued_session" else None,
                                "session_chain_sha256": (
                                    (_pre_chain or {}).get("chain_sha256")
                                    if _chain_mode == "continued_session"
                                    else compute_session_chain_sha256(None, mode="isolated_new_session")
                                ),
                            }
                        prompt = _build_initial_translation_prompt(
                            asset_name=asset_name,
                            chunk_id=chunk_id,
                            output_path=output_path,
                            artifact_instruction=artifact_instruction,
                            source_chunk=_protected_chunk,
                            prior_diagnostic_hint=last_validation_hint,
                            context_brief=ctx_brief,
                        )
                        _req_fp = compute_translation_request_fingerprint(
                            asset_name=asset_name,
                            chunk_id=chunk_id,
                            prompt_version=TRANSLATION_PROMPT_VERSION,
                            role="translator",
                            agent_policy_sha256=agent_policy_sha256,
                            model_id=model_id,
                            input_contract_sha256=input_contract_sha,
                            pre_context_sha256=pre_context_sha,
                            session_chain_sha256=pre_call_chain_info.get("session_chain_sha256"),
                            context_brief_sha256=_sha256_bytes(ctx_brief.encode("utf-8")),
                            key_params={
                                "context_mode": "context_continuous" if context_translation_enabled else "legacy_isolated",
                                "is_session_continuation": bool(attempt_session_id),
                                "model_context_tokens": candidate.get("context_tokens") or candidate.get("context_length"),
                            },
                        )
                        print(
                            f"  [翻译进度] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                            f"模型={model_id} | 状态={'恢复作业' if resuming_job else ('重试翻译' if pass_num > 1 else '开始翻译')} | 自动恢复次数={repair_count}"
                        )
                        outcome = _execute_translation_attempt(
                            project_root=project_root,
                            asset_name=asset_name,
                            chunk_id=chunk_id,
                            source_chunk=source_chunk,
                            source_input_sha=input_sha,
                            attempt_input_sig=attempt_sig,
                            output_path=output_path,
                            progress_path=progress_path,
                            new_records=new_records,
                            candidate=candidate,
                            attempt_index=attempt_index,
                            attempt_kind=str(active_resume.get("attempt_kind") or "initial") if resuming_job else "initial",
                            repair_round=int(active_resume.get("repair_round") or 0) if resuming_job else 0,
                            worker_slot=worker_slot,
                            prompt=prompt,
                            catalog_source=catalog_source,
                            allow_over_limit=allow_over_limit,
                            timeout_seconds=min(timeout_seconds, remaining_budget),
                            active_resume=active_resume if resuming_job else None,
                            protection_manifest=_protection_manifest,
                            session_id=attempt_session_id,
                            attempt_id=attempt_id,
                        )
                        if resuming_job:
                            active_resume = None
                        if outcome["valid"]:
                            success_record = dict(outcome["record"])
                            success_record.update(pre_call_chain_info)
                            success_record["input_contract_sha256"] = input_contract_sha
                            success_record["agent_policy_sha256"] = agent_policy_sha256
                            success_record["request_fingerprint"] = _req_fp
                            success_record["actual_prompt_sha256"] = _sha256_bytes(prompt.encode("utf-8"))
                            success_record["recovery_count"] = len(attempt_history)
                            success_record["repair_count"] = repair_count
                            success_record["attempts_history"] = attempt_history
                            print(
                                f"  [翻译进度] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                                f"模型={model_id} | 状态=校验通过 | 自动恢复次数={len(attempt_history)}"
                            )
                            break

                        validation = outcome["validation"]
                        candidate_text = outcome["candidate_text"]
                        numeric_failure_requires_vision = _is_numeric_validation_failure(validation)
                        if numeric_failure_requires_vision:
                            if _try_chunk_numeric_vision_recovery(validation, phase_label="initial", candidate_translation=candidate_text):
                                break
                        if outcome.get("remote_state") == "completed" and candidate_text and not numeric_failure_requires_vision:
                            repaired_text, det_repairs = _attempt_deterministic_local_repair(
                                source_chunk, candidate_text, validation, _protection_manifest
                            )
                            if det_repairs:
                                recheck_det = validate_translation_chunk(source_chunk, repaired_text)
                                candidate_text = repaired_text
                                validation = recheck_det
                                if _is_validation_valid(recheck_det):
                                    output_path.parent.mkdir(parents=True, exist_ok=True)
                                    _atomic_write_text(output_path, repaired_text)
                                    rec = dict(outcome.get("record") or {})
                                    rec.update(pre_call_chain_info)
                                    rec["input_contract_sha256"] = input_contract_sha
                                    rec["agent_policy_sha256"] = agent_policy_sha256
                                    rec["request_fingerprint"] = _req_fp
                                    rec["actual_prompt_sha256"] = _sha256_bytes(prompt.encode("utf-8"))
                                    rec["deterministic_repairs"] = det_repairs
                                    rec["output_sha256"] = _sha256_file(output_path)
                                    rec["recovery_count"] = len(attempt_history)
                                    rec["repair_count"] = repair_count
                                    rec["attempts_history"] = attempt_history
                                    success_record = rec
                                    print(
                                        f"  [确定性局部修复成功] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                                        f"模型={model_id} | 修复={det_repairs}"
                                    )
                                    break
                        if not numeric_failure_requires_vision and _is_numeric_validation_failure(validation):
                            numeric_failure_requires_vision = True
                            if _try_chunk_numeric_vision_recovery(validation, phase_label="initial_deterministic_recheck", candidate_translation=candidate_text):
                                break
                        quality_status = getattr(
                            validation,
                            "quality_status",
                            "PASS" if _is_validation_valid(validation) else "TRANSLATION_ERROR",
                        )
                        if (
                            context_translation_enabled
                            and paper_context is not None
                            and (outcome.get("job_id") or outcome.get("session_id"))
                        ):
                            failed_sid = outcome.get("session_id") or attempt_session_id
                            if failed_sid:
                                mark_session_contaminated(
                                    translation_dir,
                                    paper_context,
                                    session_id=str(failed_sid),
                                    job_id=outcome.get("job_id"),
                                    model_id=model_id,
                                    chunk_id=chunk_id,
                                    reason=str(outcome.get("remote_error") or _validation_reason_code(validation) or "failed_attempt"),
                                )
                        err_info = outcome.get("error_info") or _classify_worker_error(
                            outcome.get("remote_state"), outcome.get("remote_error"), _validation_reason_code(validation)
                        )
                        if pass_num == 1 and err_info.get("retryable_same_model"):
                            transient_retry_pool.append(candidate)
                        recovery_decision = _decide_translation_recovery_action(
                            validation=validation,
                            candidate_text=candidate_text,
                            remote_state=outcome.get("remote_state"),
                        )
                        if recovery_decision == "NEEDS_REVIEW":
                            next_action = "hold_for_review"
                        elif (
                            recovery_decision == "TARGETED_PATCH_REPAIR"
                            and repair_count < max_repairs_per_chunk
                            and total_attempts < max_total_attempts_per_chunk
                            and time.monotonic() < chunk_deadline
                        ):
                            next_action = "targeted_repair"
                        else:
                            next_action = "escalate_next_model"
                        diag_report = _save_failed_translation_diagnostic(
                            diagnostics_root=diagnostics_root,
                            chunk_id=chunk_id,
                            attempt_seq=len(attempt_history) + 1,
                            attempt_kind="initial",
                            model_id=model_id,
                            job_id=outcome.get("job_id"),
                            session_id=outcome.get("session_id"),
                            remote_state=outcome.get("remote_state"),
                            remote_error=outcome.get("remote_error"),
                            candidate_text=candidate_text,
                            validation=validation,
                            usage=outcome.get("usage"),
                            next_action=next_action,
                            source_chunk=source_chunk,
                            error_category=err_info.get("category"),
                        )
                        attempt_entry = {
                            "attempt_seq": len(attempt_history) + 1,
                            "attempt_kind": "initial",
                            "input_contract_sha256": input_contract_sha,
                            "model_id": model_id,
                            "job_id": outcome.get("job_id"),
                            "session_id": outcome.get("session_id"),
                            "remote_state": outcome.get("remote_state"),
                            "remote_error": outcome.get("remote_error"),
                            "error_category": err_info.get("category"),
                            "output_exists": bool(candidate_text.strip()),
                            "reason_code": _validation_reason_code(validation),
                            "summary": _validation_summary(validation),
                            "usage": outcome.get("usage", {}),
                            "diagnostic_report": str(diag_report),
                            "candidate_draft_path": (
                                str(diag_report.with_name(diag_report.name.replace(".validation.json", ".zh.md")))
                                if candidate_text else None
                            ),
                            "next_action": next_action,
                        }
                        attempt_history.append(attempt_entry)
                        print(
                            f"  [翻译诊断] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                            f"模型={model_id} | 类别={err_info.get('category')} | 原因={_validation_reason_code(validation)} | 详情={outcome.get('remote_error') or _validation_summary(validation)}"
                        )
                        if candidate_text.strip():
                            best_candidate_draft = candidate_text
                            best_validation = validation
                            last_validation_hint = validation.format_repair_instructions() if validation is not None else ""
                        if err_info.get("category") == "AGENT_POLICY_MISMATCH" or numeric_failure_requires_vision:
                            break

                # Bounded targeted repair if we have a substantive candidate draft that failed validation or Reviewer audit.
                # Enter immediately when differentiated recovery selects targeted_repair (including pass_num == 1).
                if (
                    (pass_num > 1 or force_this_chunk or next_action == "targeted_repair")
                    and best_candidate_draft
                    and best_validation is not None
                    and not best_validation.is_valid
                    and chunk_numeric_failure is None
                    and repair_count < max_repairs_per_chunk
                    and total_attempts < max_total_attempts_per_chunk
                    and time.monotonic() < chunk_deadline
                    and (outcome is None or outcome.get("remote_state") == "completed")
                ):
                    repair_count += 1
                    total_attempts += 1
                    repair_sig = _sha256_bytes(
                        f"{input_sha}:repair:{repair_count}:{model_id}:{len(attempt_history)}".encode("utf-8")
                    )
                    repair_slot = f"translator_{asset_name}_{index}_{slot_scope}_r{repair_count}"
                    repair_attempt_id = new_attempt_id()
                    repair_instruction = worker_artifact_instruction(
                        role="translator", model_id=model_id,
                        input_signature=repair_sig, final_path=output_path,
                        attempt_id=repair_attempt_id,
                    )
                    from scripts.scientific_protection import protect_high_risk_identifiers
                    _r_bundle_p = output_path.parent.parent.parent / "full_paper_bundle.json"
                    _r_canon_doi = _resolve_canonical_doi(_r_bundle_p, paper_context=paper_context)
                    _r_ctx_brief = _require_context_brief(
                        paper_context,
                        translation_dir=translation_dir,
                        context_translation_enabled=context_translation_enabled,
                        asset_name=asset_name,
                    )
                    _r_protected_chunk, _r_protection_manifest = protect_high_risk_identifiers(
                        source_chunk, chunk_id=chunk_id, attempt_id=repair_sig, canonical_doi=_r_canon_doi
                    )
                    _repair_candidate_draft = best_candidate_draft
                    for _p_item in _r_protection_manifest.items:
                        if _p_item.original_text and _p_item.original_text in _repair_candidate_draft:
                            if _p_item.placeholder_id in _repair_candidate_draft:
                                _repair_candidate_draft = _repair_candidate_draft.replace(_p_item.original_text, "")
                            else:
                                _repair_candidate_draft = _repair_candidate_draft.replace(
                                    _p_item.original_text, _p_item.placeholder_id
                                )
                    repair_prompt = _build_repair_translation_prompt(
                        asset_name=asset_name,
                        chunk_id=chunk_id,
                        output_path=output_path,
                        artifact_instruction=repair_instruction,
                        source_chunk=_r_protected_chunk,
                        candidate_draft=_repair_candidate_draft,
                        validation=best_validation,
                        repair_round=repair_count,
                        context_brief=_r_ctx_brief,
                    )
                    print(
                        f"  [自动恢复] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                        f"模型={model_id} | 第 {repair_count} 次针对性修正 ({_validation_reason_code(best_validation)})"
                    )
                    remaining_budget = max(30, int(chunk_deadline - time.monotonic()))
                    repair_outcome = _execute_translation_attempt(
                        project_root=project_root,
                        asset_name=asset_name,
                        chunk_id=chunk_id,
                        source_chunk=source_chunk,
                        source_input_sha=input_sha,
                        attempt_input_sig=repair_sig,
                        output_path=output_path,
                        progress_path=progress_path,
                        new_records=new_records,
                        candidate=candidate,
                        attempt_index=attempt_index,
                        attempt_kind="repair",
                        repair_round=repair_count,
                        worker_slot=repair_slot,
                        prompt=repair_prompt,
                        catalog_source=catalog_source,
                        allow_over_limit=allow_over_limit,
                        timeout_seconds=min(timeout_seconds, remaining_budget),
                        active_resume=None,
                        base_draft_for_patch=best_candidate_draft,
                        protection_manifest=_r_protection_manifest,
                        attempt_id=repair_attempt_id,
                    )
                    if repair_outcome["valid"]:
                        success_record = dict(repair_outcome["record"])
                        success_record["recovery_count"] = len(attempt_history)
                        success_record["repair_count"] = repair_count
                        success_record["attempts_history"] = attempt_history
                        print(
                            f"  [自动恢复成功] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                            f"模型={model_id} | 修正后校验通过 | 自动恢复次数={len(attempt_history)}"
                        )
                        break

                    r_val = repair_outcome["validation"]
                    if _try_chunk_numeric_vision_recovery(r_val, phase_label="repair", ctx_brief=_r_ctx_brief, candidate_translation=repair_outcome.get("candidate_text") or best_candidate_draft):
                        break
                    if _is_numeric_validation_failure(r_val):
                        # Vision failed for this source; do not accept another textual repair against it.
                        break
                    if (
                        _validation_reason_code(r_val) == _validation_reason_code(best_validation)
                        and r_val.missing_numbers == best_validation.missing_numbers
                        and r_val.extra_numbers == best_validation.extra_numbers
                    ):
                        break
                    r_text = repair_outcome["candidate_text"]
                    r_err = repair_outcome.get("error_info") or _classify_worker_error(
                        repair_outcome.get("remote_state"), repair_outcome.get("remote_error"), _validation_reason_code(r_val)
                    )
                    if pass_num == 1 and r_err.get("retryable_same_model") and candidate not in transient_retry_pool:
                        transient_retry_pool.append(candidate)
                    r_diag = _save_failed_translation_diagnostic(
                        diagnostics_root=diagnostics_root,
                        chunk_id=chunk_id,
                        attempt_seq=len(attempt_history) + 1,
                        attempt_kind="repair",
                        model_id=model_id,
                        job_id=repair_outcome.get("job_id"),
                        session_id=repair_outcome.get("session_id"),
                        remote_state=repair_outcome.get("remote_state"),
                        remote_error=repair_outcome.get("remote_error"),
                        candidate_text=r_text,
                        validation=r_val,
                        usage=repair_outcome.get("usage"),
                        next_action="escalate_next_model",
                        source_chunk=source_chunk,
                        error_category=r_err.get("category"),
                    )
                    attempt_history.append({
                        "attempt_seq": len(attempt_history) + 1,
                        "attempt_kind": "repair",
                        "repair_prompt_version": REPAIR_PROMPT_VERSION,
                        "input_contract_sha256": input_contract_sha,
                        "repair_round": repair_count,
                        "model_id": model_id,
                        "job_id": repair_outcome.get("job_id"),
                        "session_id": repair_outcome.get("session_id"),
                        "remote_state": repair_outcome.get("remote_state"),
                        "remote_error": repair_outcome.get("remote_error"),
                        "error_category": r_err.get("category"),
                        "output_exists": bool(r_text.strip()),
                        "reason_code": _validation_reason_code(r_val),
                        "summary": _validation_summary(r_val),
                        "usage": repair_outcome.get("usage", {}),
                        "diagnostic_report": str(r_diag),
                        "candidate_draft_path": (
                            str(r_diag.with_name(r_diag.name.replace(".validation.json", ".zh.md")))
                            if r_text else None
                        ),
                        "next_action": "escalate_next_model",
                    })
                    if r_text.strip():
                        _new_score = (
                            1 if getattr(r_val, "doi_mismatches", None) else 0,
                            sum(getattr(r_val, "missing_numbers", {}).values()) + sum(getattr(r_val, "extra_numbers", {}).values()),
                        ) if r_val is not None else (1, 999999)
                        _cur_score = (
                            1 if getattr(best_validation, "doi_mismatches", None) else 0,
                            sum(getattr(best_validation, "missing_numbers", {}).values()) + sum(getattr(best_validation, "extra_numbers", {}).values()),
                        ) if best_validation is not None else (1, 999999)
                        if _new_score <= _cur_score:
                            best_candidate_draft = r_text
                            best_validation = r_val
                            last_validation_hint = r_val.format_repair_instructions() if r_val is not None else ""

        if (
            force_this_chunk
            and old
            and old.get("input_sha256") == input_sha
            and old.get("recovery_mode") == "fine_grained_subchunk"
            and active_resume is None
        ):
            success_record = _recover_chunk_fine_grained(
                project_root=project_root,
                asset_name=asset_name,
                chunk_id=chunk_id,
                source_chunk=source_chunk,
                input_sha=input_sha,
                output_path=output_path,
                diagnostics_root=diagnostics_root,
                ordered_candidates=ordered_candidates,
                slot_scope=slot_scope,
                catalog_source=catalog_source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=timeout_seconds,
                attempt_history=attempt_history,
                repair_count=repair_count,
                paper_context=paper_context,
                context_translation_enabled=context_translation_enabled,
                translation_dir=translation_dir,
            )

        if success_record is None:
            _run_candidate_pass(ordered_candidates, pass_num=1)

        # Phase 2: Bounded repair only if fewer than 2 distinct models produced a content-failing draft in pass 1;
        # otherwise escalate straight to fine-grained subchunk recovery instead of repeating full-chunk failures.
        _content_failed_models = {
            str(item.get("model_id") or "")
            for item in attempt_history
            if item.get("remote_state") == "completed" and item.get("model_id")
        }
        if (
            success_record is None
            and best_candidate_draft
            and best_validation is not None
            and not best_validation.is_valid
            and chunk_numeric_failure is None
            and getattr(best_validation, "quality_status", "TRANSLATION_ERROR") != "SOURCE_UNCERTAIN"
            and len(_content_failed_models) < 2
            and repair_count < max_repairs_per_chunk
            and total_attempts < max_total_attempts_per_chunk
            and time.monotonic() < chunk_deadline
        ):
            _run_candidate_pass(ordered_candidates, pass_num=2)

        if (
            success_record is None
            and transient_retry_pool
            and chunk_numeric_failure is None
            and total_attempts < max_total_attempts_per_chunk
            and time.monotonic() < chunk_deadline
        ):
            try:
                backoff_s = float(os.environ.get("WECHAT_TRANSIENT_BACKOFF_SECONDS", "5.0"))
            except ValueError:
                backoff_s = 5.0
            sleep_s = min(max(0.0, backoff_s), max(0.0, chunk_deadline - time.monotonic()))
            if sleep_s > 0:
                print(
                    f"  [瞬态恢复] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) | "
                    f"等待 {sleep_s:.1f}s 后重试暂时失败的免费模型 ({[c['model_id'] for c in transient_retry_pool]})..."
                )
                time.sleep(sleep_s)
            _run_candidate_pass(transient_retry_pool, pass_num=2)

        if success_record is None:
            success_record = _recover_chunk_fine_grained(
                project_root=project_root,
                asset_name=asset_name,
                chunk_id=chunk_id,
                source_chunk=source_chunk,
                input_sha=input_sha,
                output_path=output_path,
                diagnostics_root=diagnostics_root,
                ordered_candidates=ordered_candidates,
                slot_scope=slot_scope,
                catalog_source=catalog_source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=timeout_seconds,
                attempt_history=attempt_history,
                repair_count=repair_count,
                paper_context=paper_context,
                context_translation_enabled=context_translation_enabled,
                translation_dir=translation_dir,
                source_recovery_required_out=subchunk_srr_list,
                force_pdf_vision=chunk_numeric_failure is not None,
                force_vision_validation=chunk_numeric_failure,
            )

        if success_record is None:
            chunk_diag_dir = diagnostics_root / chunk_id
            if chunk_numeric_failure is not None or subchunk_srr_list:
                srr_payload = {
                    "schema_version": 1,
                    "status": "SOURCE_RECOVERY_REQUIRED",
                    "asset_name": asset_name,
                    "chunk_id": chunk_id,
                    "input_sha256": input_sha,
                    "pdf_path": str(eff_pdf_path),
                    "pdf_sha256": _sha256_file(eff_pdf_path) if eff_pdf_path.is_file() else None,
                    "original_validation_failure": _serialize_validation_failure(chunk_numeric_failure),
                    "chunk_vision_failure": chunk_vision_failure,
                    "subchunk_source_recovery_required": subchunk_srr_list,
                    "attempts_history": attempt_history,
                    "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                srr_path = chunk_diag_dir / "source_recovery_required.json"
                _atomic_write_json(srr_path, srr_payload)
                _atomic_write_json(progress_path, {
                    "schema_version": 1,
                    "asset_name": asset_name,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "chunks": new_records + [{
                        "chunk_id": chunk_id,
                        "input_sha256": input_sha,
                        "output_path": str(output_path),
                        "state": "SOURCE_RECOVERY_REQUIRED",
                        "artifact_state": "SOURCE_RECOVERY_REQUIRED",
                        "source_recovery_required_path": str(srr_path),
                        "original_validation_failure": srr_payload["original_validation_failure"],
                        "chunk_vision_failure": chunk_vision_failure,
                        "recovery_count": len(attempt_history),
                        "repair_count": repair_count,
                        "diagnostic_dir": str(chunk_diag_dir),
                        "attempts_history": attempt_history,
                    }],
                })
                pending_record = {
                    "chunk_id": chunk_id,
                    "input_sha256": input_sha,
                    "output_path": str(output_path),
                    "state": "SOURCE_RECOVERY_REQUIRED",
                    "artifact_state": "SOURCE_RECOVERY_REQUIRED",
                    "source_recovery_required_path": str(srr_path),
                    "original_validation_failure": srr_payload["original_validation_failure"],
                    "chunk_vision_failure": chunk_vision_failure,
                    "recovery_count": len(attempt_history),
                    "repair_count": repair_count,
                    "diagnostic_dir": str(chunk_diag_dir),
                    "attempts_history": attempt_history,
                }
                new_records.append(pending_record)
                source_recovery_required_chunks.append(srr_payload)
                _atomic_write_json(progress_path, {
                    "schema_version": 1,
                    "asset_name": asset_name,
                    "prompt_version": TRANSLATION_PROMPT_VERSION,
                    "chunks": new_records,
                })
                print(
                    f"  [待恢复] {asset_name} 块 {index}/{total_chunks} ({chunk_id}) "
                    "已保存 SOURCE_RECOVERY_REQUIRED；继续处理后续块。"
                )
                continue
            _atomic_write_json(progress_path, {
                "schema_version": 1,
                "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records + [{
                    "chunk_id": chunk_id,
                    "input_sha256": input_sha,
                    "output_path": str(output_path),
                    "state": "failed",
                    "artifact_state": "ARTIFACT_INVALID_OR_MISSING",
                    "recovery_count": len(attempt_history),
                    "repair_count": repair_count,
                    "diagnostic_dir": str(chunk_diag_dir),
                    "attempts_history": attempt_history,
                }],
            })
            attempt_summaries = "; ".join(
                f"{item.get('model_id')}[{item.get('attempt_kind')}]: "
                f"{item.get('remote_state')} / {item.get('reason_code')} "
                f"({item.get('remote_error') or item.get('summary')})"
                for item in attempt_history
            ) or "No authorized model attempt executed."
            attempted_models = []
            for item in attempt_history:
                mid = item.get("model_id")
                if mid and mid not in attempted_models:
                    attempted_models.append(mid)
            unattempted_models = [
                c.get("model_id") for c in model_candidates
                if c.get("model_id") and c.get("model_id") not in attempted_models
            ]
            scope_label = (
                "across all authorized models"
                if not unattempted_models
                else f"after attempting {attempted_models} (unattempted={unattempted_models})"
            )
            raise RuntimeError(
                f"Translation chunk {chunk_id} failed {scope_label} "
                f"(recovery_attempts={len(attempt_history)}, repairs_attempted={repair_count}, diagnostics={chunk_diag_dir}): {attempt_summaries}"
            )
        if provenance_gate_enabled:
            eff_source_for_gate = source_chunk
            if (
                success_record.get("recovery_mode") in _ACCEPTED_RECOVERY_MODES
                and success_record.get("vision_evidence_path")
                and Path(success_record["vision_evidence_path"]).is_file()
            ):
                try:
                    _ev_data = json.loads(Path(success_record["vision_evidence_path"]).read_text(encoding="utf-8"))
                    eff_source_for_gate = _select_provenance_gate_source(source_chunk, _ev_data)
                except Exception:
                    pass
            _run_chunk_provenance_gate(chunk_id, eff_source_for_gate, output_path, success_record)
        if context_translation_enabled and paper_context is not None:
            from scripts.translation_context import CONTEXT_SCHEMA_VERSION
            _verified_zh_text = output_path.read_text(encoding="utf-8", errors="replace")
            _verified_out_sha = success_record.get("output_sha256") or _sha256_bytes(output_path.read_bytes())
            _verified_msg_id = success_record.get("last_verified_message_id") or success_record.get("last_message_id")
            if not success_record.get("session_continued"):
                success_record["session_chain_mode"] = "isolated_new_session"
                success_record["parent_session_id"] = None
                success_record["parent_message_id"] = None
                success_record["parent_chunk_id"] = None
                success_record["parent_chunk_output_sha256"] = None
                success_record["session_chain_sha256"] = compute_session_chain_sha256(
                    None, mode="isolated_new_session"
                )
            elif not success_record.get("session_chain_sha256"):
                success_record["session_chain_mode"] = "continued_session"
                success_record["session_chain_sha256"] = compute_session_chain_sha256(
                    None, mode="isolated_new_session"
                )
            if not success_record.get("request_fingerprint"):
                success_record["input_contract_sha256"] = input_contract_sha
                success_record["agent_policy_sha256"] = agent_policy_sha256
                success_record["request_fingerprint"] = compute_translation_request_fingerprint(
                    asset_name=asset_name,
                    chunk_id=chunk_id,
                    prompt_version=TRANSLATION_PROMPT_VERSION,
                    role="translator",
                    agent_policy_sha256=agent_policy_sha256,
                    model_id=success_record.get("model_id"),
                    input_contract_sha256=input_contract_sha,
                    pre_context_sha256=pre_context_sha,
                    session_chain_sha256=success_record.get("session_chain_sha256"),
                    key_params={"context_mode": "context_continuous", "recovery_mode": success_record.get("recovery_mode")},
                )
            success_record.update({
                "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "context_mode": "context_continuous",
                "context_schema_version": CONTEXT_SCHEMA_VERSION,
                "context_version": int((prefix_ctx or paper_context).get("context_version") or 1),
                "pre_context_sha256": pre_context_sha,
                "semantic_context_sha256": sem_context_sha,
                "pre_context_snapshot": str(snap_path) if snap_path else None,
                "last_verified_message_id": _verified_msg_id,
                "validation_status": (
                    "SKIPPED_BY_USER_REQUEST"
                    if success_record.get("vision_translation_unvalidated")
                    else "PASS"
                ),
            })
            if prefix_ctx is not None:
                advance_prefix_context_in_memory(
                    prefix_ctx,
                    asset_name=asset_name,
                    chunk_id=chunk_id,
                    source_chunk=source_chunk,
                    translated_chunk=_verified_zh_text,
                )
                _record_session_chain_step(
                    success_record.get("session_id"),
                    chunk_id,
                    _verified_out_sha,
                    _verified_msg_id,
                    continued=bool(success_record.get("session_continued")),
                )
            update_context_after_verified_chunk(
                translation_dir,
                paper_context,
                asset_name=asset_name,
                chunk_id=chunk_id,
                source_chunk=source_chunk,
                translated_chunk=_verified_zh_text,
                session_id=success_record.get("session_id"),
                last_message_id=_verified_msg_id,
                model_id=success_record.get("model_id"),
                job_id=success_record.get("job_id"),
            )
        new_records.append(success_record)
        translated_parts.append(output_path.read_text(encoding="utf-8").strip())
        _atomic_write_json(
            progress_path,
            {
                "schema_version": 1,
                "asset_name": asset_name,
                "prompt_version": TRANSLATION_PROMPT_VERSION,
                "chunks": new_records,
            },
        )

    if source_recovery_required_chunks:
        raise SourceRecoveryRequiredError(
            f"{len(source_recovery_required_chunks)} translation chunk(s) require PDF source recovery; "
            "all remaining chunks were processed and their checkpoints were preserved.",
            details={
                **source_recovery_required_chunks[0],
                "schema_version": 1,
                "status": "SOURCE_RECOVERY_REQUIRED",
                "asset_name": asset_name,
                "pending_chunks": source_recovery_required_chunks,
                "completed_chunk_ids": [
                    str(rec.get("chunk_id"))
                    for rec in new_records
                    if rec.get("state") == "complete"
                ],
            },
        )

    article_gate = evaluate_article_quality_gate(new_records)
    print(
        f"  [文章质量门禁] {asset_name} | allow_draft={article_gate['allow_draft']} | "
        f"uncertain={article_gate['uncertain_body_chunks']}/{article_gate['nonempty_body_chunks']} "
        f"({article_gate['uncertain_ratio']:.1%}) | needs_spot_check={article_gate['needs_spot_check']}"
    )
    if not article_gate["allow_draft"]:
        raise RuntimeError(
            f"Article quality gate blocked {asset_name}: {article_gate['blocking_reasons']}"
        )
    candidate_by_id = {
        str(item.get("model_id")): item
        for item in model_candidates
        if isinstance(item, dict) and item.get("model_id")
    }
    for verified_record in reversed(new_records):
        model_id = str(verified_record.get("model_id") or "")
        if not (
            verified_record.get("state") == "complete"
            and verified_record.get("remote_job_state") == "completed"
            and verified_record.get("artifact_state") == "ARTIFACT_READY_CONFIRMED"
            and verified_record.get("job_id")
            and not verified_record.get("vision_translation_unvalidated")
            and verified_record.get("recovery_mode") not in _ACCEPTED_RECOVERY_MODES
        ):
            continue
        candidate = candidate_by_id.get(model_id)
        if candidate is not None:
            _remember_verified_model_success(
                project_root,
                role="translator",
                task_scope="pdf_text_translation",
                candidate=candidate,
                verification_category="translator_pdf_text_validation_artifact_provenance",
            )
            break
    return "\n\n".join(part for part in translated_parts if part).strip() + "\n", new_records


def _split_lines_into_shards(
    text: str,
    shard_dir: Path,
    prefix: str,
    *,
    max_lines: int = 350,
    max_chars: int = 12000,
) -> list[Path]:
    """Split text into bounded line/byte shards so OpenCode `read` never truncates."""
    shard_dir.mkdir(parents=True, exist_ok=True)
    for stale in shard_dir.glob(f"{prefix}_*.md"):
        stale.unlink(missing_ok=True)
    lines = (text or "").splitlines(keepends=True)
    if not lines:
        p = shard_dir / f"{prefix}_01.md"
        _atomic_write_text(p, "")
        return [p]
    shards: list[str] = []
    buf: list[str] = []
    buf_chars = 0
    for line in lines:
        if buf and (len(buf) >= max_lines or buf_chars + len(line) > max_chars):
            shards.append("".join(buf))
            buf = []
            buf_chars = 0
        buf.append(line)
        buf_chars += len(line)
    if buf:
        shards.append("".join(buf))
    paths: list[Path] = []
    for idx, content in enumerate(shards, 1):
        p = shard_dir / f"{prefix}_{idx:02d}.md"
        _atomic_write_text(p, content)
        paths.append(p)
    return paths


def _build_identity_bound_figure_caption_asset(
    captions_source: str,
    figure_caption_inputs: list[tuple[int, str]],
    caption_records: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Bind free-form per-figure Translator chunks to source FIGURE_IDs by order and SHA."""
    from scripts.figure_caption_contract import _parse_blocks

    source_records = _parse_blocks(captions_source, source=True)
    expected_ids = [int(fid) for fid, _caption in figure_caption_inputs]
    if list(source_records) != expected_ids:
        raise RuntimeError(
            f"Figure-caption source identity order {list(source_records)} does not match translator inputs {expected_ids}."
        )
    if len(expected_ids) != len(set(expected_ids)):
        raise RuntimeError("Figure-caption translator inputs contain duplicate FIGURE_ID values.")

    chunks_by_figure: list[list[str]] = []
    for fid, caption_text in figure_caption_inputs:
        normalized_caption = re.sub(r"\s+", " ", str(caption_text or "")).strip()
        source_caption = re.sub(r"\s+", " ", source_records[fid]["caption"]).strip()
        if not normalized_caption or normalized_caption != source_caption:
            raise RuntimeError(f"FIGURE_ID {fid} has missing or mismatched source caption provenance.")
        chunks, _owners = _split_figure_caption_inputs([(fid, caption_text)])
        if not chunks:
            raise RuntimeError(f"FIGURE_ID {fid} did not produce a translatable source chunk.")
        chunks_by_figure.append(chunks)

    expected_chunk_count = sum(len(group) for group in chunks_by_figure)
    if expected_chunk_count != len(caption_records):
        raise RuntimeError(
            f"Figure-caption chunk provenance is incomplete: expected {expected_chunk_count} outputs, "
            f"received {len(caption_records)} records."
        )

    cursor = 0
    translated_blocks: list[str] = []
    identity_map: list[dict[str, Any]] = []
    for (fid, caption_text), source_chunks in zip(figure_caption_inputs, chunks_by_figure):
        translated_pieces: list[str] = []
        chunk_ids: list[str] = []
        input_shas: list[str] = []
        output_shas: list[str] = []
        for source_chunk in source_chunks:
            record = caption_records[cursor]
            cursor += 1
            expected_input_sha = _sha256_bytes(source_chunk.encode("utf-8"))
            if record.get("state") not in {"complete", "completed"} or record.get("input_sha256") != expected_input_sha:
                raise RuntimeError(
                    f"FIGURE_ID {fid} translation chunk does not match its ordered source SHA provenance."
                )
            output_raw = str(record.get("output_path") or "")
            output_path = Path(output_raw)
            if not output_raw or not output_path.is_file():
                raise RuntimeError(f"FIGURE_ID {fid} translated chunk artifact is missing.")
            output_bytes = output_path.read_bytes()
            output_sha = _sha256_bytes(output_bytes)
            if not record.get("output_sha256") or record.get("output_sha256") != output_sha:
                raise RuntimeError(f"FIGURE_ID {fid} translated chunk artifact hash is not verified.")
            translated_text = output_bytes.decode("utf-8", errors="replace").strip()
            if not translated_text:
                raise RuntimeError(f"FIGURE_ID {fid} translated chunk artifact is empty.")
            translated_pieces.append(translated_text)
            chunk_id = str(record.get("chunk_id") or "")
            if not chunk_id:
                raise RuntimeError(f"FIGURE_ID {fid} translation chunk identity is missing.")
            chunk_ids.append(chunk_id)
            input_shas.append(expected_input_sha)
            output_shas.append(output_sha)

        translated_caption = "\n".join(translated_pieces).strip()
        if not translated_caption:
            raise RuntimeError(f"FIGURE_ID {fid} has no translated caption content.")
        translated_blocks.append(f"FIGURE_ID: {fid}\n{translated_caption}")
        identity_map.append({
            "figure_id": fid,
            "source_caption_sha256": _sha256_bytes(
                re.sub(r"\s+", " ", str(caption_text)).strip().encode("utf-8")
            ),
            "translation_chunk_ids": chunk_ids,
            "translation_input_sha256": input_shas,
            "translation_output_sha256": output_shas,
        })

    return "\n\n".join(translated_blocks).strip() + ("\n" if translated_blocks else ""), identity_map


def _build_translation_review_shards(
    translation_dir: Path,
    source_text: str,
    translated_body: str,
    captions_source: str,
    translated_captions: str,
) -> dict[str, list[Path]]:
    shard_dir = translation_dir / "review_shards"
    clean_source = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", source_text or "")
    clean_captions = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", captions_source or "")
    result = {
        "src_body": _split_lines_into_shards(clean_source, shard_dir, "src_body"),
        "zh_body": _split_lines_into_shards(translated_body, shard_dir, "zh_body"),
        "src_captions": [],
        "zh_captions": [],
    }
    if clean_captions.strip():
        result["src_captions"] = _split_lines_into_shards(clean_captions, shard_dir, "src_captions")
    if (translated_captions or "").strip():
        result["zh_captions"] = _split_lines_into_shards(translated_captions, shard_dir, "zh_captions")
    return result


def _is_truncation_review_failure(report_text: str) -> bool:
    """Detect when a Reviewer returned FAIL solely or primarily due to tool output truncation."""
    text = str(report_text or "")
    return bool(
        re.search(
            r"(?i)(output\s+truncated|continue\s+reading\s+with\s+offset|truncated\s+reads?|incomplete\s+read|truncated\s+key\s+files)",
            text,
        )
    )


def _extract_translation_review_issues(
    report_text: str,
    source_text: str,
    body_records: list[dict],
    captions_source: str,
    caption_records: list[dict],
    figure_caption_inputs: list[tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Map Translation Reviewer FAIL findings to specific body/caption chunk IDs."""
    body_chunks = _split_translation_chunks(source_text)
    if figure_caption_inputs is not None:
        caption_chunks, caption_chunk_owners = _split_figure_caption_inputs(figure_caption_inputs)
    else:
        caption_chunks = _split_translation_chunks(captions_source) if (captions_source or "").strip() else []
        caption_chunk_owners = []
    body_targets: dict[str, list[str]] = {}
    caption_targets: dict[str, list[str]] = {}
    unpinned: list[str] = []

    findings_lines = [
        line.strip()
        for line in (report_text or "").splitlines()
        if line.strip() and not re.match(r"(?i)^\s*TRANSLATION_STATUS\s*:", line.strip())
    ]
    meaningful_lines = [
        line for line in findings_lines
        if len(line) >= 12 and not re.match(r"(?i)^(?:findings|summary|audit)\b[:：\s]*$", line)
    ]

    for line in meaningful_lines:
        if re.match(r"(?i)^(?:[-*]\s*)?(?:prior\s+(?:repair|round|audit)|scope\s+reviewed|audit\s+scope)\b", line):
            continue
        matched_any = False
        # 1. Explicit chunk IDs
        for rec in body_records:
            cid = str(rec.get("chunk_id") or "")
            if cid and cid in line:
                body_targets.setdefault(cid, []).append(line)
                matched_any = True
        for rec in caption_records:
            cid = str(rec.get("chunk_id") or "")
            if cid and cid in line:
                caption_targets.setdefault(cid, []).append(line)
                matched_any = True

        # 2. Figure/caption references (e.g. FIGURE_ID 2, Fig. 2, 图 2)
        fig_hits = re.findall(r"(?i)(?:FIGURE_ID\s*[:：]?\s*|Fig\.?\s*|Figure\s*|图\s*)(\d+)\b", line)
        if fig_hits and caption_records:
            for fid in fig_hits:
                if caption_chunk_owners:
                    matched_indices = [
                        idx for idx, owner in enumerate(caption_chunk_owners)
                        if owner == int(fid)
                    ]
                else:
                    matched_indices = [
                        idx for idx, c_src in enumerate(caption_chunks)
                        if re.search(rf"FIGURE_ID:\s*{re.escape(fid)}\b", c_src)
                    ]
                for idx in matched_indices:
                    if idx < len(caption_records):
                        cid = str(caption_records[idx].get("chunk_id") or "")
                        if cid:
                            caption_targets.setdefault(cid, []).append(line)
                            matched_any = True

        # 3. Page markers (e.g. Page 4 / 第 4 页)
        page_hits = re.findall(r"(?i)(?:Page\s*|第\s*)(\d+)(?:\s*页)?", line)
        for pno in page_hits:
            for idx, b_src in enumerate(body_chunks):
                if idx < len(body_records) and re.search(rf"---\s*Page\s*{re.escape(pno)}\s*---", b_src):
                    cid = str(body_records[idx].get("chunk_id") or "")
                    if cid:
                        body_targets.setdefault(cid, []).append(line)
                        matched_any = True

        # 4. Quoted terms/snippets: only when not already pinned, and only if specific (<= 2 chunks)
        if not matched_any:
            quoted = re.findall(r"[`\"“”']([^`\"“”']{12,240})[`\"“”']", line)
            norm_body_chunks = [re.sub(r"\s+", " ", b).lower() for b in body_chunks]
            norm_cap_chunks = [re.sub(r"\s+", " ", c).lower() for c in caption_chunks]
            for q in quoted:
                q_norm = re.sub(r"\s+", " ", q).strip().lower()
                probes = [q_norm]
                if len(q_norm) > 60:
                    probes.append(q_norm[:55])
                for seg in re.split(r"\s*(?:…|\.\.\.)\s*", q_norm):
                    seg = seg.strip()
                    if len(seg) >= 24:
                        probes.append(seg)
                        if len(seg) > 36:
                            probes.append(seg[:32])
                            probes.append(seg[-32:])
                for probe in dict.fromkeys(probes):
                    b_hits = [
                        idx for idx, nb in enumerate(norm_body_chunks)
                        if idx < len(body_records) and probe in nb
                    ]
                    if 0 < len(b_hits) <= 2:
                        for idx in b_hits:
                            cid = str(body_records[idx].get("chunk_id") or "")
                            if cid:
                                body_targets.setdefault(cid, []).append(line)
                                matched_any = True
                        break
                c_hits = [
                    idx for idx, nc in enumerate(norm_cap_chunks)
                    if idx < len(caption_chunks) and idx < len(caption_records) and q_norm in nc
                ]
                if 0 < len(c_hits) <= 2:
                    for idx in c_hits:
                        cid = str(caption_records[idx].get("chunk_id") or "")
                        if cid:
                            caption_targets.setdefault(cid, []).append(line)
                            matched_any = True

        if not matched_any:
            unpinned.append(line)

    # If there are concrete unpinned defect lines (not truncation-only and not a pure generic stub),
    # map caption-like remarks to caption chunks and body-like remarks to body chunks when small/bounded.
    defect_unpinned = [
        u for u in unpinned
        if not _is_truncation_review_failure(u)
        and re.search(r"(?i)(omit|missing|mistranslat|error|wrong|incorrect|mismatch|untranslat|遗漏|错译|缺失|不一致|未翻译|重复|错误)", u)
    ]
    if defect_unpinned and not body_targets and not caption_targets:
        combined = "\n".join(defect_unpinned)
        if re.search(r"(?i)(caption|subpanel|figure_id|图注|子图)", combined) and caption_records:
            for rec in caption_records[:2]:
                cid = str(rec.get("chunk_id") or "")
                if cid:
                    caption_targets[cid] = defect_unpinned
        elif body_records and len(body_records) <= 3:
            for rec in body_records:
                cid = str(rec.get("chunk_id") or "")
                if cid:
                    body_targets[cid] = defect_unpinned

    return {
        "body_targets": {k: "\n".join(dict.fromkeys(v)) for k, v in body_targets.items()},
        "caption_targets": {k: "\n".join(dict.fromkeys(v)) for k, v in caption_targets.items()},
        "unpinned_findings": unpinned,
    }


_UNCERTAIN_DELETE_SENTENCE_RE = re.compile(
    r"(?im)^\s*-\s*\*\*ACTION:\*\*\s*UNCERTAIN_DELETE.*?\n"
    r"(?:.*?\n){0,5}?"
    r"\s*-\s*\*\*Current Chinese sentence:\*\*\s*[\"“']?(.*?)[\"”']?\s*$",
    re.DOTALL,
)

_INTERNAL_ARTIFACT_MARKERS = (
    "[原文无法辨认/需核验]",
    "[原文片段位置存疑/需核验]",
    "[原文在此处截断/需核验]",
    "[待确认]",
)


def _validate_reviewer_report(review_report: str) -> dict[str, Any]:
    """Strictly validate Reviewer output against the canonical fixed format.

    Returns dict with:
      - status: 'VALID_PASS' | 'VALID_FAIL' | 'INVALID'
      - verdict: 'PASS' | 'FAIL' | None
      - issues: list[dict[str, str]] (only populated when VALID_FAIL)
      - errors: list[str]
    """
    text = review_report or ""
    errors: list[str] = []
    verdicts = re.findall(r"(?im)^\s*TRANSLATION_STATUS:\s*(PASS|FAIL)\s*$", text)
    if len(verdicts) != 1:
        errors.append(
            f"Expected exactly one 'TRANSLATION_STATUS: PASS|FAIL' line, found {len(verdicts)}."
        )
        return {"status": "INVALID", "verdict": None, "issues": [], "errors": errors}

    verdict = verdicts[0].upper()
    has_any_issue_heading = bool(re.search(r"(?m)^#{1,6}\s+Issue\b", text))
    has_any_action_line = bool(re.search(r"(?im)^\s*(?:-\s*)?\*\*ACTION:\*\*", text))

    if verdict == "PASS":
        if has_any_issue_heading or has_any_action_line:
            errors.append("Contradictory report: TRANSLATION_STATUS is PASS but issue/ACTION blocks are present.")
            return {"status": "INVALID", "verdict": "PASS", "issues": [], "errors": errors}
        return {"status": "VALID_PASS", "verdict": "PASS", "issues": [], "errors": []}

    # verdict == "FAIL"
    bad_headings = re.findall(r"(?m)^(#{1,2}|#{4,6})\s+Issue\b.*$", text)
    if bad_headings:
        errors.append(
            f"Non-conforming issue heading level (must be exact '### Issue N'): found {bad_headings[0]!r}."
        )

    issue_matches = list(re.finditer(r"(?m)^###\s+Issue\s+(\d+)\b[^\n]*$", text))
    if not issue_matches:
        if has_any_action_line:
            errors.append("FAIL report contains ACTION lines without canonical '### Issue N' headings.")
        else:
            errors.append("TRANSLATION_STATUS: FAIL has zero '### Issue N' blocks.")
        return {"status": "INVALID", "verdict": "FAIL", "issues": [], "errors": errors}

    # Check if any ACTION line appears before the first '### Issue N'
    prefix = text[: issue_matches[0].start()]
    if re.search(r"(?im)^\s*(?:-\s*)?\*\*ACTION:\*\*", prefix):
        errors.append("Found ACTION field before first '### Issue N' heading.")

    issues: list[dict[str, str]] = []
    required_fields = (
        ("ACTION", r"^\s*-\s+\*\*ACTION:\*\*\s*`?(REPLACE|DELETE)`?\s*$"),
        ("Location", r"^\s*-\s+\*\*Location:\*\*\s*(.+?)\s*$"),
        ("Original English sentence", r"^\s*-\s+\*\*Original English sentence:\*\*\s*(.+?)(?=\n\s*-\s+\*\*|\n###\s+Issue\s+\d+|\Z)"),
        ("Current Chinese sentence", r"^\s*-\s+\*\*Current Chinese sentence:\*\*\s*(.+?)(?=\n\s*-\s+\*\*|\n###\s+Issue\s+\d+|\Z)"),
        ("Concrete error and reason", r"^\s*-\s+\*\*Concrete error and reason:\*\*\s*(.+?)(?=\n\s*-\s+\*\*|\n###\s+Issue\s+\d+|\Z)"),
        ("Guidance", r"^\s*-\s+\*\*Guidance:\*\*\s*(.+?)(?=\n\s*-\s+\*\*|\n###\s+Issue\s+\d+|\Z)"),
    )

    for idx, m in enumerate(issue_matches):
        issue_num = m.group(1)
        start = m.end()
        end = issue_matches[idx + 1].start() if idx + 1 < len(issue_matches) else len(text)
        sec = text[start:end]

        # Reject sub-headings or unbulleted bold fields inside an issue block
        if re.search(r"(?m)^#{1,6}\s+(?!Issue\s+\d+\b)", sec):
            errors.append(f"Issue {issue_num}: unexpected Markdown heading inside issue block.")
        unbulleted = re.findall(
            r"(?im)^[ \t]*(?!-\s)\*\*(ACTION|Location|Original English sentence|Current Chinese sentence|Concrete error and reason|Guidance):\*\*",
            sec,
        )
        if unbulleted:
            errors.append(
                f"Issue {issue_num}: field(s) {unbulleted} missing required leading '- ' list marker."
            )

        extracted: dict[str, str] = {}
        for fname, pat in required_fields:
            fm = re.search(pat, sec, re.M | re.S)
            if not fm:
                errors.append(f"Issue {issue_num}: missing or malformed '- **{fname}:**' field.")
                extracted[fname] = ""
            else:
                val = fm.group(1).strip()
                # Remove only balanced formatting wrappers; preserve Chinese quotation marks inside the source text.
                if fname == "ACTION" and len(val) >= 2 and val[0] == val[-1] == "`":
                    val = val[1:-1]
                elif fname in {"Original English sentence", "Current Chinese sentence"}:
                    for _left, _right in (('"', '"'), ("`", "`")):
                        if len(val) >= 2 and val.startswith(_left) and val.endswith(_right):
                            val = val[len(_left):-len(_right)]
                            break
                if not val:
                    errors.append(f"Issue {issue_num}: empty '- **{fname}:**' field.")
                extracted[fname] = val

        action = extracted.get("ACTION", "").upper()
        if action not in {"REPLACE", "DELETE"}:
            errors.append(f"Issue {issue_num}: ACTION must be REPLACE or DELETE, got {action!r}.")

        if not errors:
            issues.append({
                "issue_id": f"iss_{idx + 1:03d}",
                "action": action,
                "raw_action": action,
                "location": extracted["Location"],
                "original_en": extracted["Original English sentence"],
                "current_zh": extracted["Current Chinese sentence"],
                "reason": extracted["Concrete error and reason"],
                "guidance": extracted["Guidance"],
            })

    if errors:
        return {"status": "INVALID", "verdict": "FAIL", "issues": [], "errors": errors}
    return {"status": "VALID_FAIL", "verdict": "FAIL", "issues": issues, "errors": []}


def _build_reviewer_format_reoutput_prompt(
    *,
    raw_report: str,
    parse_errors: list[str],
    review_path: Path,
) -> str:
    """Build a strict format-correction prompt when Reviewer output violated the fixed contract."""
    err_lines = "\n".join(f"- {e}" for e in (parse_errors or ["Invalid format"]))
    return f"""Your previous translation review output failed strict format validation and could not be parsed.
Do NOT change substantive review findings unless correcting missing required fields; however, remove any finding whose sole complaint is that an in-text bibliographic citation marker is absent. Do NOT request that such a marker be restored. Re-output the COMPLETE report strictly in the canonical fixed format below.

Validation errors detected:
{err_lines}

CANONICAL FIXED FORMAT CONTRACT:
{BIBLIOGRAPHIC_CITATION_POLICY}
- Line 1 MUST be EXACTLY `TRANSLATION_STATUS: PASS` or `TRANSLATION_STATUS: FAIL`.
- If `PASS`: do NOT include any `### Issue` or `**ACTION:**` blocks.
- If `FAIL`: every issue MUST start with `### Issue N` (exact 3-hash heading) and include ALL 6 fields with leading `- ` list markers:

### Issue 1
- **ACTION:** REPLACE
- **Location:** <exact chunk/shard file and line number, or FIGURE_ID>
- **Original English sentence:** "<exact English source sentence/fragment>"
- **Current Chinese sentence:** "<verbatim Chinese sentence/line copied character-for-character from the audited Chinese shard>"
- **Concrete error and reason:** <what is wrong>
- **Guidance:** <what the revised Chinese sentence should express (for REPLACE) or DELETE_WHOLE_SENTENCE (for DELETE)>

Previous invalid output to reformat:
<<<PREVIOUS_OUTPUT
{(raw_report or '').strip()[:12000]}
PREVIOUS_OUTPUT

Return ONLY the reformatted report as your final assistant response (target file: {review_path.resolve()}).
"""


def _request_reviewer_format_reoutput(
    *,
    project_root: str,
    model_id: str,
    review_session_id: str | None,
    raw_report: str,
    parse_errors: list[str],
    review_path: Path,
    review_round: int,
    attempt_index: int,
    timeout_seconds: int,
    candidate: dict[str, Any],
    catalog_source: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Ask the Reviewer to re-output its report in the exact fixed format."""
    reformat_prompt = _build_reviewer_format_reoutput_prompt(
        raw_report=raw_report,
        parse_errors=parse_errors,
        review_path=review_path,
    )
    attempt_started = time.monotonic()
    candidate = _refresh_candidate_for_dispatch(project_root, "reviewer", candidate)
    model_id = candidate["model_id"]
    _throttle_worker_dispatch(payload_chars=len(reformat_prompt), model_id=model_id, role="reviewer")
    start_kwargs: dict[str, Any] = {
        "raw_root": project_root,
        "role": "reviewer",
        "task": reformat_prompt,
        "model_id": model_id,
        "worker_slot": f"translation_review_reformat_r{review_round + 1}_a{attempt_index}",
        "session_strategy": "reuse" if review_session_id else "new",
        "authorization_context": candidate.get("authorization_context"),
    }
    if review_session_id:
        start_kwargs["session_id"] = review_session_id
    st_res = core.CLIENT.start_worker(**start_kwargs)
    reformat_job_id = st_res.get("job_id")
    if not reformat_job_id:
        return "", {"status": "INVALID", "verdict": None, "issues": [], "errors": ["Format re-output did not return job_id"]}, {}
    wait_res = core.CLIENT.wait_result(
        job_id=reformat_job_id,
        raw_root=project_root,
        timeout_seconds=min(240, max(60, timeout_seconds)),
        poll_interval=2.0,
    )
    jres = core.CLIENT.job_result(job_id=reformat_job_id, raw_root=project_root)
    usage = jres.get("usage_so_far", jres.get("usage", {}))
    _reconcile_worker_usage(model_id, usage)
    reformatted = str(jres.get("final_text") or jres.get("output") or "").strip()
    if not reformatted and review_path.is_file():
        reformatted = review_path.read_text(encoding="utf-8", errors="replace").strip()
    val_res = _validate_reviewer_report(reformatted)
    _record_model_attempt(
        project_root,
        "reviewer",
        model_id,
        reformat_job_id,
        "translation_review_format_reoutput_ok" if val_res["status"] != "INVALID" else "translation_review_format_reoutput_invalid",
        attempt_started,
        catalog_source,
        candidate,
        usage,
    )
    return reformatted, val_res, usage



def _reviewer_evidence_excerpt(text: str, line_number: int | None, radius: int = 2) -> str:
    """Return a small, line-numbered excerpt from the authoritative shard text."""
    lines = (text or "").splitlines()
    if not lines:
        return ""
    center = min(max((line_number or 1) - 1, 0), len(lines) - 1)
    start = max(0, center - radius)
    end = min(len(lines), center + radius + 1)
    return "\n".join(
        f"{idx + 1}: {lines[idx][:2400]}"
        for idx in range(start, end)
    )


def _validate_reviewer_issue_evidence(
    issues: list[dict[str, str]],
    *,
    translation_dir: Path,
    body_records: list[dict[str, Any]],
    caption_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Require each Reviewer quote to exist verbatim at its declared target and line."""
    chunk_paths: dict[str, Path] = {}
    for rec in list(body_records or []) + list(caption_records or []):
        cid = str(rec.get("chunk_id") or "").strip()
        path = Path(str(rec.get("output_path") or ""))
        if cid and path.is_file():
            chunk_paths[cid] = path

    shard_dir = Path(translation_dir) / "review_shards"
    invalid: list[dict[str, Any]] = []
    valid_issue_ids: list[str] = []

    for issue in issues:
        issue_id = str(issue.get("issue_id") or "")
        location = str(issue.get("location") or "").strip()
        quote = str(issue.get("current_zh") or "")
        m_shard = re.search(r"\b((?:zh|src)_(?:body|captions)_\d{2}\.md)\b", location, re.I)
        m_cid = re.search(r"\b((?:body|figure_captions)_\d{4}(?:_[0-9a-f]{6,12})?)\b", location)
        m_line = re.search(r"(?:line|lines)\s+(\d+)", location, re.I)
        line_hint = int(m_line.group(1)) if m_line else None

        target_label = ""
        target_text = ""
        target_sha256 = None
        target_read_error = ""
        if m_shard:
            shard_name = m_shard.group(1)
            target_label = f"review_shards/{shard_name}"
            if not shard_name.lower().startswith("zh_"):
                target_read_error = "Reviewer location points to a source shard, not a Chinese translation shard."
            else:
                shard_path = shard_dir / shard_name
                if not shard_path.is_file():
                    target_read_error = "The referenced Chinese review shard does not exist."
                else:
                    try:
                        target_text = shard_path.read_text(encoding="utf-8", errors="replace")
                        target_sha256 = _sha256_bytes(shard_path.read_bytes())
                    except OSError as exc:
                        target_read_error = f"Unable to read referenced shard: {type(exc).__name__}"
        elif m_cid:
            cid_prefix = m_cid.group(1)
            matches = [(cid, path) for cid, path in chunk_paths.items() if cid.startswith(cid_prefix)]
            target_label = cid_prefix
            if len(matches) != 1:
                target_read_error = f"Chunk location resolves to {len(matches)} candidate chunks."
            else:
                target_label, target_path = matches[0]
                try:
                    target_text = target_path.read_text(encoding="utf-8", errors="replace")
                    target_sha256 = _sha256_bytes(target_path.read_bytes())
                except OSError as exc:
                    target_read_error = f"Unable to read referenced chunk: {type(exc).__name__}"
        elif "figure" in location.lower() or "fig_id" in location.lower():
            # FIGURE_ID locations are supported only when the quote uniquely identifies a caption chunk.
            candidates: list[tuple[str, str, str]] = []
            for cid, path in chunk_paths.items():
                if cid.startswith("figure_captions_"):
                    try:
                        candidates.append((cid, path.read_text(encoding="utf-8", errors="replace"), _sha256_bytes(path.read_bytes())))
                    except OSError:
                        continue
            exact_candidates = [
                (cid, text, digest)
                for cid, text, digest in candidates
                if quote and text.count(quote) == 1
            ]
            if len(exact_candidates) == 1:
                target_label, target_text, target_sha256 = exact_candidates[0]
            else:
                target_read_error = "FIGURE_ID location does not uniquely identify a caption chunk and exact quote."
                if candidates:
                    target_label, target_text, target_sha256 = candidates[0]
        else:
            target_read_error = "Location must identify a Chinese shard, a translated chunk, or an unambiguous FIGURE_ID."

        positions: list[int] = []
        if not target_read_error and quote and target_text:
            offset = 0
            while True:
                found = target_text.find(quote, offset)
                if found < 0:
                    break
                positions.append(found)
                offset = found + max(1, len(quote))

        matching_positions = positions
        if positions and line_hint is not None:
            matching_positions = [
                pos for pos in positions
                if target_text.count("\n", 0, pos) + 1 == line_hint
            ]

        failure_reason = target_read_error
        if not failure_reason:
            if not quote:
                failure_reason = "Reviewer current_zh is empty."
            elif not positions:
                failure_reason = "current_zh is not an exact, character-for-character substring of the declared target."
            elif line_hint is not None and not matching_positions:
                actual_lines = sorted({target_text.count("\n", 0, pos) + 1 for pos in positions})
                failure_reason = f"Exact quote exists, but not at the declared line {line_hint}; actual start line(s): {actual_lines}."
            elif len(matching_positions) != 1:
                failure_reason = f"Quote resolves to {len(matching_positions)} occurrences at the declared target/line."
        
        if failure_reason:
            invalid_line = line_hint
            invalid.append({
                "issue": dict(issue),
                "issue_id": issue_id,
                "target": target_label,
                "target_sha256": target_sha256,
                "line_hint": invalid_line,
                "validator_error": failure_reason,
                "authoritative_excerpt": _reviewer_evidence_excerpt(target_text, invalid_line),
            })
        else:
            valid_issue_ids.append(issue_id)

    return {
        "valid": not invalid,
        "valid_issue_ids": valid_issue_ids,
        "invalid_issues": invalid,
    }


def _build_reviewer_evidence_correction_prompt(
    *,
    invalid_issues: list[dict[str, Any]],
    attempt: int,
    previous_error: str = "",
) -> str:
    """Ask the same Reviewer session to correct only evidence that failed deterministic validation."""
    payload = []
    for item in invalid_issues:
        issue = item.get("issue") or {}
        payload.append({
            "issue_id": item.get("issue_id"),
            "original_action": issue.get("action"),
            "original_location": issue.get("location"),
            "original_english": issue.get("original_en"),
            "reported_current_zh": issue.get("current_zh"),
            "reported_reason": issue.get("reason"),
            "reported_guidance": issue.get("guidance"),
            "program_validation_error": item.get("validator_error"),
            "authoritative_file": item.get("target"),
            "authoritative_file_sha256": item.get("target_sha256"),
            "authoritative_excerpt_with_line_numbers": item.get("authoritative_excerpt"),
        })
    return f"""[ROLE: REVIEWER]
[TASK: CORRECT INVALID REVIEW EVIDENCE — ATTEMPT {attempt}/2]

Your previous report failed deterministic source-evidence validation. This is NOT a request to rewrite the article or repeat the whole review.

For each listed Issue ID, use ONLY the supplied authoritative excerpt and the already-read source context. This is an evidence-quotation correction only: “citation” and “Location” refer to verbatim issue evidence, not bibliographic references. Do not edit the underlying translation or add/remove any text:
1. Do not reconstruct Chinese text from memory, paraphrase it, normalize punctuation, or silently repair spelling.
2. If the original finding is still valid, return CONFIRMED and copy the exact problematic Chinese substring from the authoritative excerpt character-for-character. Give the exact file and starting line.
3. If the cited problem is not present in the authoritative text, return WITHDRAW. Do not invent a replacement issue.
4. If the evidence is insufficient, return UNRESOLVED. Never guess.
5. Do not introduce new Issue IDs or modify issues not listed here.
6. Do not write or edit any files. Return JSON only.

Previous correction/validation feedback:
{previous_error or "None. This is the first evidence-correction attempt."}

Issues requiring correction (the excerpt is programmatically read from the exact file; line numbers are one-based):
{json.dumps(payload, ensure_ascii=False, indent=2)}

Return exactly this JSON structure and no Markdown fences:
{{
  "corrections": [
    {{
      "issue_id": "iss_001",
      "decision": "CONFIRMED",
      "location": "zh_body_01.md line 21",
      "current_zh": "EXACT SUBSTRING COPIED FROM THE AUTHORITATIVE EXCERPT",
      "action": "REPLACE",
      "original_en": "EXACT ENGLISH SOURCE SENTENCE",
      "reason": "Why the exact quoted Chinese text is wrong",
      "guidance": "What the corrected translation must express"
    }},
    {{
      "issue_id": "iss_002",
      "decision": "WITHDRAW",
      "reason": "Why the original finding does not apply to the authoritative text"
    }},
    {{
      "issue_id": "iss_003",
      "decision": "UNRESOLVED",
      "reason": "What evidence is missing"
    }}
  ]
}}

Rules:
- Return exactly one correction for every supplied Issue ID, no more and no less.
- CONFIRMED requires non-empty location, current_zh, action (REPLACE or DELETE), original_en, reason, and guidance.
- WITHDRAW and UNRESOLVED require a non-empty reason.
- The Controller will independently verify every CONFIRMED quote against the authoritative file and line. A response that does not match will be rejected.
"""


def _parse_reviewer_evidence_correction_output(
    raw_output: str,
    expected_issue_ids: set[str],
) -> dict[str, Any]:
    """Parse a strict JSON correction response and require exact one-to-one issue coverage."""
    try:
        payload = json.loads(str(raw_output or "").strip())
    except (TypeError, json.JSONDecodeError) as exc:
        return {"valid": False, "error": f"Correction response is not standalone JSON: {type(exc).__name__}."}
    if not isinstance(payload, dict) or set(payload) != {"corrections"} or not isinstance(payload["corrections"], list):
        return {"valid": False, "error": "Correction response must contain only a corrections array."}
    corrections: dict[str, dict[str, str]] = {}
    for item in payload["corrections"]:
        if not isinstance(item, dict):
            return {"valid": False, "error": "Correction entry is not an object."}
        issue_id = str(item.get("issue_id") or "").strip()
        decision = str(item.get("decision") or "").strip().upper()
        if not issue_id or issue_id in corrections or issue_id not in expected_issue_ids:
            return {"valid": False, "error": f"Unexpected, missing, or duplicate issue_id: {issue_id!r}."}
        if decision not in {"CONFIRMED", "WITHDRAW", "UNRESOLVED"}:
            return {"valid": False, "error": f"Invalid decision for {issue_id}: {decision!r}."}
        clean = {str(k): str(v).strip() for k, v in item.items() if v is not None}
        clean["issue_id"] = issue_id
        clean["decision"] = decision
        if decision == "CONFIRMED":
            required = ("location", "current_zh", "action", "original_en", "reason", "guidance")
            if any(not clean.get(k) for k in required):
                return {"valid": False, "error": f"{issue_id} CONFIRMED response is missing required evidence/fields."}
            clean["action"] = clean["action"].upper()
            if clean["action"] not in {"REPLACE", "DELETE"}:
                return {"valid": False, "error": f"{issue_id} action must be REPLACE or DELETE."}
        elif not clean.get("reason"):
            return {"valid": False, "error": f"{issue_id} {decision} response requires a reason."}
        corrections[issue_id] = clean
    if set(corrections) != expected_issue_ids:
        missing = sorted(expected_issue_ids - set(corrections))
        extra = sorted(set(corrections) - expected_issue_ids)
        return {"valid": False, "error": f"Correction issue coverage mismatch; missing={missing}, extra={extra}."}
    return {"valid": True, "corrections": corrections}


def _serialize_canonical_reviewer_report(issues: list[dict[str, str]]) -> str:
    """Render only Controller-validated Reviewer issues back into the canonical report format."""
    if not issues:
        return "TRANSLATION_STATUS: PASS\n\nAll reported issues were withdrawn after deterministic evidence correction.\n"
    lines = ["TRANSLATION_STATUS: FAIL", ""]
    fields = (
        ("ACTION", "action"),
        ("Location", "location"),
        ("Original English sentence", "original_en"),
        ("Current Chinese sentence", "current_zh"),
        ("Concrete error and reason", "reason"),
        ("Guidance", "guidance"),
    )
    for idx, issue in enumerate(issues, 1):
        lines.append(f"### Issue {idx}")
        for label, key in fields:
            value = re.sub(r"[\r\n]+", " ", str(issue.get(key) or "")).strip()
            lines.append(f"- **{label}:** {value}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _request_reviewer_evidence_correction(
    *,
    project_root: str,
    model_id: str,
    review_session_id: str | None,
    prompt: str,
    review_round: int,
    attempt_index: int,
    timeout_seconds: int,
    candidate: dict[str, Any],
    catalog_source: str,
    translation_dir: Path,
) -> dict[str, Any]:
    """Run one evidence-correction turn in the original Reviewer session."""
    attempt_started = time.monotonic()
    job_id = None
    try:
        candidate = _refresh_candidate_for_dispatch(project_root, "reviewer", candidate)
        model_id = candidate["model_id"]
        _throttle_worker_dispatch(payload_chars=len(prompt), model_id=model_id, role="reviewer")
        start_kwargs: dict[str, Any] = {
            "raw_root": project_root,
            "role": "reviewer",
            "task": prompt,
            "model_id": model_id,
            "worker_slot": f"translation_review_evidence_r{review_round + 1}_a{attempt_index}",
            "session_strategy": "reuse" if review_session_id else "new",
            "authorization_context": candidate.get("authorization_context"),
        }
        if review_session_id:
            start_kwargs["session_id"] = review_session_id
        start_result = core.CLIENT.start_worker(**start_kwargs)
        job_id = start_result.get("job_id")
        if not job_id:
            return {"success": False, "error": "Evidence-correction dispatch returned no job_id."}
        wait_result = core.CLIENT.wait_result(
            job_id=job_id,
            raw_root=project_root,
            timeout_seconds=min(240, max(60, timeout_seconds)),
            poll_interval=2.0,
        )
        state = wait_result.get("state") or wait_result.get("terminal_state")
        if state != "completed":
            return {
                "success": False,
                "job_id": job_id,
                "state": state or "unknown",
                "error": f"Evidence-correction Worker did not complete (state={state!r}); do not dispatch a duplicate job.",
            }
        job_result = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
        state = job_result.get("state") or job_result.get("terminal_state") or state
        raw_output = str(job_result.get("final_text") or job_result.get("output") or "").strip()
        usage = job_result.get("usage_so_far", job_result.get("usage", {}))
        _reconcile_worker_usage(model_id, usage)
        success = state == "completed" and bool(raw_output)
        _record_model_attempt(
            project_root, "reviewer", model_id, job_id,
            "translation_review_evidence_correction_ok" if success else "translation_review_evidence_correction_invalid",
            attempt_started, catalog_source, candidate, usage,
        )
        evidence_path = translation_dir / f"translation_review_evidence_correction_r{review_round + 1}_a{attempt_index}.txt"
        if raw_output:
            _atomic_write_text(evidence_path, raw_output)
        return {
            "success": success,
            "job_id": job_id,
            "state": state,
            "raw_output": raw_output,
            "usage": usage,
            "path": str(evidence_path) if raw_output else None,
            "error": None if success else f"Evidence-correction Worker returned no usable completed output (state={state!r}).",
        }
    except _ModelNotAuthorizedError as exc:
        _record_model_attempt(
            project_root, "reviewer", model_id, None,
            "model_not_authorized_pre_submission",
            attempt_started, catalog_source, candidate,
        )
        return {
            "success": False,
            "job_id": None,
            "pre_submission": True,
            "job_created": False,
            "subprocess_started": False,
            "error_code": exc.code,
            "error": str(exc),
        }
    except Exception as exc:
        if job_id:
            _record_model_attempt(
                project_root, "reviewer", model_id, job_id,
                "translation_review_evidence_correction_exception",
                attempt_started, catalog_source, candidate,
            )
        return {
            "success": False,
            "job_id": job_id,
            "error": f"Evidence-correction Worker failed: {type(exc).__name__}: {str(exc)[:300]}",
        }


def _correct_reviewer_issue_evidence(
    *,
    project_root: str,
    translation_dir: Path,
    source_path: Path,
    issues: list[dict[str, str]],
    initial_validation: dict[str, Any],
    body_records: list[dict[str, Any]],
    caption_records: list[dict[str, Any]],
    model_id: str,
    review_session_id: str | None,
    review_round: int,
    timeout_seconds: int,
    candidate: dict[str, Any],
    catalog_source: str,
) -> dict[str, Any]:
    """Correct invalid Reviewer citations, revalidate them, and fail closed after two attempts."""
    issue_by_id = {str(item.get("issue_id") or ""): dict(item) for item in issues}
    pending = list(initial_validation.get("invalid_issues") or [])
    correction_job_ids: list[str] = []
    response_hashes: list[str] = []
    withdrawn_issue_ids: list[str] = []
    previous_error = ""

    for attempt_index in (1, 2):
        if not pending:
            break
        prompt = _build_reviewer_evidence_correction_prompt(
            invalid_issues=pending,
            attempt=attempt_index,
            previous_error=previous_error,
        )
        worker = _request_reviewer_evidence_correction(
            project_root=project_root,
            model_id=model_id,
            review_session_id=review_session_id,
            prompt=prompt,
            review_round=review_round,
            attempt_index=attempt_index,
            timeout_seconds=timeout_seconds,
            candidate=candidate,
            catalog_source=catalog_source,
            translation_dir=translation_dir,
        )
        if not worker.get("success"):
            return {
                "success": False,
                "error": worker.get("error") or "Evidence-correction Worker failed.",
                "correction_job_ids": correction_job_ids + ([worker["job_id"]] if worker.get("job_id") else []),
            }
        raw_output = worker["raw_output"]
        correction_job_ids.append(worker["job_id"])
        response_hashes.append(_sha256_bytes(raw_output.encode("utf-8")))
        expected_ids = {str(item.get("issue_id") or "") for item in pending}
        parsed = _parse_reviewer_evidence_correction_output(raw_output, expected_ids)
        if not parsed.get("valid"):
            previous_error = str(parsed.get("error") or "Invalid correction output.")
            pending = [
                {**item, "validator_error": f"Correction output rejected: {previous_error}"}
                for item in pending
            ]
            continue

        unresolved_ids: set[str] = set()
        for issue_id, correction in parsed["corrections"].items():
            decision = correction["decision"]
            if decision == "WITHDRAW":
                issue_by_id.pop(issue_id, None)
                withdrawn_issue_ids.append(issue_id)
            elif decision == "UNRESOLVED":
                unresolved_ids.add(issue_id)
            else:
                updated = dict(issue_by_id[issue_id])
                updated.update({
                    "location": correction["location"],
                    "current_zh": correction["current_zh"],
                    "action": correction["action"],
                    "original_en": correction["original_en"],
                    "reason": correction["reason"],
                    "guidance": correction["guidance"],
                })
                issue_by_id[issue_id] = updated

        active_issues = list(issue_by_id.values())
        validation = _validate_reviewer_issue_evidence(
            active_issues,
            translation_dir=translation_dir,
            body_records=body_records,
            caption_records=caption_records,
        )
        pending_by_id = {
            str(item.get("issue_id") or ""): item
            for item in validation.get("invalid_issues") or []
        }
        for issue_id in unresolved_ids:
            if issue_id in issue_by_id and issue_id not in pending_by_id:
                pending_by_id[issue_id] = {
                    "issue": issue_by_id[issue_id],
                    "issue_id": issue_id,
                    "target": issue_by_id[issue_id].get("location"),
                    "target_sha256": None,
                    "line_hint": None,
                    "validator_error": "Reviewer returned UNRESOLVED; no repair is authorized.",
                    "authoritative_excerpt": "",
                }
        if not pending_by_id:
            validated_issues = active_issues
            return {
                "success": True,
                "issues": validated_issues,
                "report": _serialize_canonical_reviewer_report(validated_issues),
                "correction_job_ids": correction_job_ids,
                "correction_response_sha256": response_hashes,
                "withdrawn_issue_ids": withdrawn_issue_ids,
            }
        pending = list(pending_by_id.values())
        previous_error = "The previous correction did not pass independent validation. " + "; ".join(
            f"{item.get('issue_id')}: {item.get('validator_error')}" for item in pending
        )

    return {
        "success": False,
        "error": "Reviewer evidence remained invalid or unresolved after two correction attempts: "
                 + "; ".join(
                     f"{item.get('issue_id')}: {item.get('validator_error')}"
                     for item in pending
                 ),
        "correction_job_ids": correction_job_ids,
        "withdrawn_issue_ids": withdrawn_issue_ids,
        "correction_response_sha256": response_hashes,
    }


def _parse_reviewer_sentence_issues(review_report: str) -> list[dict[str, str]]:
    """Parse strictly validated REPLACE/DELETE sentence issues from Reviewer output."""
    res = _validate_reviewer_report(review_report)
    if res["status"] == "VALID_FAIL":
        return list(res["issues"])
    return []


def _locate_sentence_span(
    chunk_text: str,
    current_zh: str,
    *,
    occurrence_hint_ratio: float | None = None,
) -> tuple[int, int] | None:
    """Locate the exact character span of current_zh in chunk_text.
    Returns None if not found or if multiple occurrences exist without a disambiguating position hint.
    """
    if not chunk_text or not current_zh:
        return None
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        pos = chunk_text.find(current_zh, start)
        if pos < 0:
            break
        spans.append((pos, pos + len(current_zh)))
        start = pos + max(1, len(current_zh))
    if not spans:
        compact = re.sub(r"\s+", "", current_zh)
        if compact and len(compact) <= 600:
            pat = re.compile(r"\s*".join(re.escape(ch) for ch in compact))
            spans = [(m.start(), m.end()) for m in pat.finditer(chunk_text)]
    if not spans:
        return None
    if len(spans) == 1:
        return spans[0]
    if occurrence_hint_ratio is not None:
        target_off = max(0.0, min(1.0, occurrence_hint_ratio)) * len(chunk_text)
        return min(spans, key=lambda sp: abs(sp[0] - target_off))
    return None


def _build_sentence_repair_prompt(
    *,
    issue_id: str,
    original_en: str,
    current_zh: str,
    reason: str,
    guidance: str,
    surrounding_context: str,
    context_brief: str = "",
) -> str:
    context_block = f"\n{context_brief.strip()}\n" if (context_brief and context_brief.strip()) else ""
    return f"""[ROLE: TRANSLATOR] [TASK: SINGLE SENTENCE REPAIR ({issue_id})]
Revise ONLY the problematic Chinese sentence below based on the English source and Reviewer guidance.

Rules:
- Output ONLY ONE new, complete, grammatically natural Chinese replacement sentence.
- Do NOT output FIND, REPLACE, PATCH_START, PATCH_END, file paths, or any commentary/explanation.
- Do NOT include internal placeholders such as '[原文无法辨认/需核验]'.
- Fix the error accurately using only facts supported by the English source and surrounding context.
- Preserve all valid scientific terms, numerical values, units, chemical formulae, DOI strings, sample identifiers, and Figure/Table/Scheme/Equation identifiers from the original sentence.
- Remove any inline bibliographic citation marker from the replacement sentence; never restore one.
{BIBLIOGRAPHIC_CITATION_POLICY}
{context_block}
ENGLISH SOURCE:
{original_en}

CURRENT CHINESE SENTENCE TO REPLACE:
{current_zh}

REVIEWER ERROR & GUIDANCE:
{reason}
{guidance}

SURROUNDING CHINESE CONTEXT:
{surrounding_context}

Return ONLY the single revised Chinese sentence as your final response.
"""


def _apply_sentence_level_review_repairs(
    *,
    project_root: str,
    translation_dir: Path,
    issues: list[dict[str, str]],
    body_records: list[dict[str, Any]],
    translator_candidates: list[dict],
    catalog_source: str,
    allow_over_limit: bool,
    timeout_seconds: int,
    allow_clear_error_worker: bool = True,
    paper_context: dict | None = None,
    context_translation_enabled: bool = False,
    caption_records: list[dict[str, Any]] | None = None,
    review_report: str | None = None,
    expected_review_signature: str | None = None,
    expected_review_round: int | None = None,
    allow_retain_on_repair_failure: bool = False,
) -> dict[str, Any]:
    """Locate Reviewer-cited Chinese sentences in body/caption chunks, delete DELETE sentences,
    and invoke single-sentence Repair Worker for REPLACE sentences."""
    if not isinstance(review_report, str) or not review_report.strip():
        raise RuntimeError(
            "[Authority Violation] Missing or empty review_report; Reviewer authorization is mandatory."
        )
    _vr = _validate_reviewer_report(review_report)
    if _vr["status"] != "VALID_FAIL" or not _vr["issues"]:
        raise RuntimeError(
            f"[Authority Violation] Cannot apply repairs from non-VALID_FAIL Reviewer report ({_vr['status']})."
        )

    def _issue_auth_key(iss: dict[str, Any]) -> tuple[str, str, str, str, str, str, str]:
        return (
            str(iss.get("issue_id") or "").strip(),
            str(iss.get("action") or "").strip(),
            str(iss.get("location") or "").strip(),
            str(iss.get("original_en") or "").strip(),
            str(iss.get("current_zh") or "").strip(),
            str(iss.get("reason") or "").strip(),
            str(iss.get("guidance") or "").strip(),
        )

    if not issues:
        raise RuntimeError("[Authority Violation] Empty issues list; nothing authorized.")

    canonical_by_key: dict[tuple[str, str, str, str, str, str, str], dict[str, str]] = {
        _issue_auth_key(c): c for c in _vr["issues"]
    }
    consumed_keys: set[tuple[str, str, str, str, str, str, str]] = set()
    authorized_issues: list[dict[str, str]] = []
    for _iss in issues:
        if not isinstance(_iss, dict):
            raise RuntimeError("[Authority Violation] Malformed issue entry.")
        _k = _issue_auth_key(_iss)
        if _k not in canonical_by_key:
            raise RuntimeError(
                f"[Authority Violation] Issue {_k[0]!r} does not match all fields of any canonical issue in the validated Reviewer report."
            )
        if _k in consumed_keys:
            raise RuntimeError(
                f"[Authority Violation] Duplicate submission of Reviewer issue {_k[0]!r}."
            )
        consumed_keys.add(_k)
        # Always use the canonical issue parsed internally from review_report, never caller dict fields.
        authorized_issues.append(dict(canonical_by_key[_k]))

    # Gap A: Enforce complete 1-to-1 issue set coverage (no omissions, no partial subsets)
    if len(consumed_keys) != len(canonical_by_key) or len(authorized_issues) != len(_vr["issues"]):
        raise RuntimeError(
            f"[Authority Violation] Partial issue execution is forbidden: supplied {len(consumed_keys)} "
            f"of {len(canonical_by_key)} canonical Reviewer issues."
        )

    # Gap B: Strictly Fail-Closed target/run/round binding against translation_review_job.json
    if not isinstance(expected_review_signature, str) or not expected_review_signature.strip():
        raise RuntimeError(
            "[Authority Violation] Missing or empty expected_review_signature; unbound repair execution is forbidden."
        )
    if expected_review_round is None or isinstance(expected_review_round, bool) or not isinstance(expected_review_round, int) or expected_review_round < 0:
        raise RuntimeError(
            "[Authority Violation] Missing or invalid expected_review_round; unbound repair execution is forbidden."
        )

    review_job_path = Path(translation_dir) / "translation_review_job.json"
    if not review_job_path.is_file():
        raise RuntimeError(
            f"[Authority Violation] Missing required translation_review_job.json at {review_job_path}."
        )
    try:
        _rjob = json.loads(review_job_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"[Authority Violation] Unreadable translation_review_job.json at {review_job_path}: {exc}"
        ) from exc
    if not isinstance(_rjob, dict):
        raise RuntimeError(f"[Authority Violation] Invalid translation_review_job.json at {review_job_path}.")

    _shard_dir_for_binding = Path(translation_dir) / "review_shards"
    _stored_shard_hashes = _rjob.get("shard_sha256")
    if _shard_dir_for_binding.is_dir():
        if not isinstance(_stored_shard_hashes, dict) or not _stored_shard_hashes:
            raise RuntimeError(
                "[Authority Violation] Missing Reviewer shard SHA256 manifest; repair against an unbound shard snapshot is forbidden."
            )
        for _shard_name, _expected_sha in _stored_shard_hashes.items():
            _shard_path = _shard_dir_for_binding / str(_shard_name)
            if not _shard_path.is_file() or _sha256_bytes(_shard_path.read_bytes()) != _expected_sha:
                raise RuntimeError(
                    f"[Authority Violation] Reviewer shard snapshot changed before repair: {_shard_name!r}."
                )

    _required_job_fields = ("state", "translation_dir", "report_sha256", "input_signature", "review_round", "job_id")
    for _rf in _required_job_fields:
        if _rf not in _rjob or _rjob[_rf] is None or (isinstance(_rjob[_rf], str) and not _rjob[_rf].strip()):
            raise RuntimeError(
                f"[Authority Violation] translation_review_job.json missing required field {_rf!r}."
            )
    if _rjob["state"] != "completed":
        raise RuntimeError(
            f"[Authority Violation] translation_review_job.json state must be 'completed', got {_rjob['state']!r}."
        )
    if not isinstance(_rjob["job_id"], str) or not _rjob["job_id"].strip():
        raise RuntimeError(
            f"[Authority Violation] translation_review_job.json field 'job_id' must be a non-empty string, got {type(_rjob['job_id']).__name__}."
        )
    if isinstance(_rjob["review_round"], bool) or not isinstance(_rjob["review_round"], int) or _rjob["review_round"] < 0:
        raise RuntimeError(
            f"[Authority Violation] translation_review_job.json has invalid review_round: {_rjob['review_round']!r}."
        )
    if Path(str(_rjob["translation_dir"])).resolve() != Path(translation_dir).resolve():
        raise RuntimeError(
            "[Authority Violation] Reviewer report belongs to a different translation_dir (cross-article replay rejected)."
        )
    _report_sha = _sha256_bytes(review_report.encode("utf-8"))
    if _rjob["report_sha256"] != _report_sha:
        raise RuntimeError(
            "[Authority Violation] Reviewer report SHA256 does not match the active review job (cross-round or cross-article replay rejected)."
        )
    if _rjob["input_signature"] != expected_review_signature:
        raise RuntimeError(
            "[Authority Violation] Reviewer input_signature mismatch (stale round or modified article rejected)."
        )
    if _rjob["review_round"] != expected_review_round:
        raise RuntimeError(
            f"[Authority Violation] Reviewer round mismatch: report round={_rjob['review_round']} != expected={expected_review_round}."
        )

    sent_ctx_brief = _require_context_brief(
        paper_context,
        translation_dir=translation_dir,
        context_translation_enabled=context_translation_enabled,
        asset_name="body",
    )
    repaired_count = 0
    deleted_count = 0
    retained_issues: list[dict[str, str]] = []
    unlocated_issues: list[dict[str, str]] = []
    failed_issues: list[dict[str, str]] = []
    modified_chunks: set[str] = set()
    edits_by_chunk: dict[str, list[dict[str, Any]]] = {}

    chunk_texts: dict[str, str] = {}
    chunk_paths: dict[str, Path] = {}
    caption_cids: set[str] = set()
    for rec in body_records:
        cid = str(rec.get("chunk_id") or "")
        cp = Path(str(rec.get("output_path") or ""))
        if cid and cp.is_file():
            chunk_paths[cid] = cp
            chunk_texts[cid] = cp.read_text(encoding="utf-8", errors="replace")
    for rec in (caption_records or []):
        cid = str(rec.get("chunk_id") or "")
        cp = Path(str(rec.get("output_path") or ""))
        if cid and cp.is_file():
            caption_cids.add(cid)
            chunk_paths[cid] = cp
            chunk_texts[cid] = cp.read_text(encoding="utf-8", errors="replace")

    shard_dir = Path(translation_dir) / "review_shards"
    has_shards_on_disk = shard_dir.is_dir()

    def _chunk_char_ranges(rec_list: list[dict[str, Any]]) -> tuple[str, dict[str, tuple[int, int]]]:
        parts: list[str] = []
        ranges: dict[str, tuple[int, int]] = {}
        pos = 0
        for rec in rec_list:
            cid = str(rec.get("chunk_id") or "")
            if cid not in chunk_texts:
                continue
            txt = chunk_texts[cid].strip()
            if parts:
                pos += 2  # "\n\n"
            start = pos
            parts.append(txt)
            pos += len(txt)
            ranges[cid] = (start, pos)
        return "\n\n".join(parts), ranges

    joined_body, body_ranges = _chunk_char_ranges(body_records)
    joined_caps, cap_ranges = _chunk_char_ranges(list(caption_records or []))

    located_items: list[tuple[dict[str, str], str, tuple[int, int], bool]] = []
    for iss in authorized_issues:
        is_delete = iss["action"] == "DELETE"
        if not is_delete and not allow_clear_error_worker:
            continue
        loc = iss.get("location") or ""
        # Cross-target / cross-chunk binding checks before any Repair Worker or file write
        m_explicit_cid = re.search(r"\b((?:body|figure_captions)_\d{4}(?:_[0-9a-f]{6,12})?)\b", loc)
        m_shard = re.search(r"\b((?:zh|src)_(?:body|captions)_\d{2}\.md)\b", loc, re.I)
        loc_lower = loc.lower()
        expects_caption = "zh_captions" in loc_lower or "src_captions" in loc_lower or "figure_captions" in loc_lower
        expects_body = "zh_body" in loc_lower or "src_body" in loc_lower or "body_zh" in loc_lower

        eligible_cids: set[str] | None = None
        if m_shard and has_shards_on_disk:
            shard_name = m_shard.group(1)
            if shard_name.lower().startswith("zh_"):
                shard_file = shard_dir / shard_name
                if not shard_file.is_file():
                    unlocated_issues.append(iss)
                    continue
                shard_text = shard_file.read_text(encoding="utf-8", errors="replace").strip()
                if iss["current_zh"] not in shard_text and re.sub(r"\s+", "", iss["current_zh"]) not in re.sub(r"\s+", "", shard_text):
                    unlocated_issues.append(iss)
                    continue
                is_cap_shard = "captions" in shard_name.lower()
                joined_ref = (joined_caps if is_cap_shard else joined_body).replace("\r\n", "\n")
                shard_norm = shard_text.replace("\r\n", "\n")
                ref_ranges = cap_ranges if is_cap_shard else body_ranges
                sh_idx = joined_ref.find(shard_norm)
                if sh_idx >= 0:
                    sh_end = sh_idx + len(shard_norm)
                    eligible_cids = {
                        c for c, (cs, ce) in ref_ranges.items()
                        if cs < sh_end and ce > sh_idx
                    }
                else:
                    # Fail closed: shard content does not match the current target's chunks
                    eligible_cids = set()

        m_line = re.search(r"(?:line|lines)\s+(\d+)", loc, re.I)
        hint_ratio: float | None = None
        if m_line:
            hint_ratio = min(1.0, max(0.0, int(m_line.group(1)) / 350.0))

        matched_cid: str | None = None
        matched_span: tuple[int, int] | None = None
        for cid, ctxt in chunk_texts.items():
            if m_explicit_cid and not cid.startswith(m_explicit_cid.group(1)):
                continue
            if expects_caption and cid not in caption_cids:
                continue
            if expects_body and cid in caption_cids:
                continue
            if eligible_cids is not None and cid not in eligible_cids:
                continue
            sp = _locate_sentence_span(ctxt, iss["current_zh"], occurrence_hint_ratio=hint_ratio)
            if sp is not None:
                matched_cid = cid
                matched_span = sp
                break

        if not matched_cid or matched_span is None:
            unlocated_issues.append(iss)
            continue
        located_items.append((iss, matched_cid, matched_span, is_delete))

    for iss, matched_cid, matched_span, is_delete in located_items:

        if is_delete:
            edits_by_chunk.setdefault(matched_cid, []).append({
                "issue": iss,
                "span": matched_span,
                "replacement": "",
                "kind": "DELETE",
            })
        else:
            ctxt = chunk_texts[matched_cid]
            ctx_lo = max(0, matched_span[0] - 250)
            ctx_hi = min(len(ctxt), matched_span[1] + 250)
            surrounding = ctxt[ctx_lo:matched_span[0]] + "【待替换句】" + ctxt[matched_span[1]:ctx_hi]
            s_prompt = _build_sentence_repair_prompt(
                issue_id=iss["issue_id"],
                original_en=iss.get("original_en") or "",
                current_zh=iss["current_zh"],
                reason=iss.get("reason") or "",
                guidance=iss.get("guidance") or "",
                surrounding_context=surrounding,
                context_brief=sent_ctx_brief,
            )
            new_sent: str | None = None
            for cand in _order_available_candidates(translator_candidates):
                mid = cand["model_id"]
                try:
                    cand = _refresh_candidate_for_dispatch(project_root, "translator", cand)
                    mid = cand["model_id"]
                    _throttle_worker_dispatch(payload_chars=len(s_prompt), model_id=mid, role="translator")
                    st_res = core.CLIENT.start_worker(
                        raw_root=project_root,
                        role="translator",
                        task=s_prompt,
                        model_id=mid,
                        worker_slot=f"sentence_repair_{matched_cid}_{iss['issue_id']}",
                        session_strategy="new",
                        authorization_context=cand.get("authorization_context"),
                    )
                    jid = st_res.get("job_id")
                    if not jid:
                        continue
                    core.CLIENT.wait_result(
                        job_id=jid,
                        raw_root=project_root,
                        timeout_seconds=min(180, max(60, timeout_seconds)),
                        poll_interval=2.0,
                    )
                    jres = core.CLIENT.job_result(job_id=jid, raw_root=project_root)
                    _reconcile_worker_usage(mid, jres.get("usage_so_far", jres.get("usage", {})))
                    raw_out = str(jres.get("final_text") or jres.get("output") or "").strip()
                    raw_log = chunk_paths[matched_cid].with_name(
                        f"{chunk_paths[matched_cid].name}.sentence_raw.{iss['issue_id']}.txt"
                    )
                    _atomic_write_text(raw_log, raw_out)
                    if (
                        raw_out
                        and re.search(r"[\u4e00-\u9fff]", raw_out)
                        and not _contains_patch_protocol_markers(raw_out)
                        and not _contains_internal_placeholder_markers(raw_out)
                        and not _is_editorial_instruction_text(raw_out)
                    ):
                        new_sent = raw_out
                        break
                except _ModelNotAuthorizedError as exc:
                    _record_model_attempt(
                        project_root,
                        "translator",
                        mid,
                        None,
                        "model_not_authorized_pre_submission",
                        time.monotonic(),
                        catalog_source,
                        cand,
                    )
                    print(f"  [句子修复路由拒绝] {mid} 在提交前被拒绝，继续下一个已授权模型：{exc.reason}")
                    continue
                except Exception:
                    continue
            if new_sent is None:
                if allow_retain_on_repair_failure:
                    existing_seg = chunk_texts[matched_cid][matched_span[0]:matched_span[1]]
                    if (
                        existing_seg.strip()
                        and re.search(r"[\u4e00-\u9fff]", existing_seg)
                        and not _contains_patch_protocol_markers(existing_seg)
                        and not _contains_internal_placeholder_markers(existing_seg)
                    ):
                        retained_issues.append(iss)
                        print(
                            f"  [三轮降级保留] 区块 {matched_cid} 单句修复未产出有效译文，"
                            f"原句通过基础中文校验，保留原句继续定稿。"
                        )
                        continue
                    # Existing segment is structurally broken; fall back to deleting it cleanly.
                    edits_by_chunk.setdefault(matched_cid, []).append({
                        "issue": iss,
                        "span": matched_span,
                        "replacement": "",
                        "kind": "UNCERTAIN_DELETE",
                        "repair_model": "round3_fallback_delete",
                        "repair_job_id": "",
                    })
                    print(
                        f"  [三轮降级删除] 区块 {matched_cid} 单句修复失败且原句结构异常，降级删除该句。"
                    )
                    continue
                failed_issues.append(iss)
                continue
            edits_by_chunk.setdefault(matched_cid, []).append({
                "issue": iss,
                "span": matched_span,
                "replacement": new_sent,
                "kind": "REPLACE",
                "repair_model": mid,
                "repair_job_id": jid,
            })

    # Apply edits per chunk in descending offset order so earlier replacements never shift later offsets
    audit_log_path = translation_dir / "review_edit_audit.jsonl"
    for cid, edits in edits_by_chunk.items():
        # Strict Reviewer-authorization guard: every edit must trace to a canonical issue parsed from review_report.
        unauthorized = [
            e for e in edits
            if not isinstance(e.get("issue"), dict)
            or _issue_auth_key(e["issue"]) not in canonical_by_key
            or e["issue"].get("action") not in {"REPLACE", "DELETE"}
        ]
        if unauthorized:
            raise RuntimeError(
                f"[Authority Violation] Attempted chunk modification on {cid} without valid Reviewer REPLACE/DELETE authorization."
            )
        # Resolve any overlapping spans deterministically: prefer wider spans first so
        # one chunk never fails wholesale just because two Reviewer citations overlap.
        edits_by_priority = sorted(
            edits,
            key=lambda e: (-(e["span"][1] - e["span"][0]), e["span"][0]),
        )
        accepted_edits: list[dict[str, Any]] = []
        for candidate_edit in edits_by_priority:
            c_start, c_end = candidate_edit["span"]
            overlaps_accepted = any(
                not (c_end <= acc["span"][0] or c_start >= acc["span"][1])
                for acc in accepted_edits
            )
            if overlaps_accepted:
                retained_issues.append(candidate_edit["issue"])
                print(
                    f"  [重叠区间合并] 区块 {cid} 存在重叠修复区间 ({c_start}, {c_end})，保留主区间并跳过重叠子句。"
                )
            else:
                accepted_edits.append(candidate_edit)
        edits_sorted = sorted(accepted_edits, key=lambda e: e["span"][0], reverse=True)

        orig_text = chunk_texts[cid]
        pre_sha = _sha256_bytes(orig_text.encode("utf-8"))
        base_snap = chunk_paths[cid].with_name(f"{chunk_paths[cid].name}.sentence_base.zh.md")
        _atomic_write_text(base_snap, orig_text)
        updated = orig_text
        for e in edits_sorted:
            s_idx, e_idx = e["span"]
            updated = updated[:s_idx] + e["replacement"] + updated[e_idx:]
            if e["kind"] in {"DELETE", "UNCERTAIN_DELETE"}:
                deleted_count += 1
            else:
                repaired_count += 1
        updated = re.sub(r"[ \t]+\n", "\n", updated)
        updated = re.sub(r"\n{3,}", "\n\n", updated).strip() + "\n"
        if _contains_patch_protocol_markers(updated):
            _atomic_write_text(chunk_paths[cid], orig_text)
            continue
        _atomic_write_text(chunk_paths[cid], updated)
        new_sha = _sha256_bytes(chunk_paths[cid].read_bytes())
        try:
            audit_rows = []
            for e in edits_sorted:
                iss = e["issue"]
                audit_rows.append(json.dumps({
                    "timestamp": datetime.now().astimezone().isoformat(),
                    "chunk_id": cid,
                    "issue_id": iss.get("issue_id"),
                    "action": iss.get("action"),
                    "location": iss.get("location"),
                    "current_zh": iss.get("current_zh"),
                    "replacement": e.get("replacement"),
                    "repair_model": e.get("repair_model"),
                    "repair_job_id": e.get("repair_job_id"),
                    "pre_sha256": pre_sha,
                    "post_sha256": new_sha,
                    "authorized_by": "reviewer",
                }, ensure_ascii=False))
            with audit_log_path.open("a", encoding="utf-8") as af:
                for row in audit_rows:
                    af.write(row + "\n")
        except OSError:
            pass
        for rec in list(body_records) + list(caption_records or []):
            if rec.get("chunk_id") == cid:
                rec["output_sha256"] = new_sha
                rec["state"] = "complete"
        wr_p = chunk_paths[cid].with_name(f"{chunk_paths[cid].name}.worker_result.json")
        if wr_p.is_file():
            try:
                wr = json.loads(wr_p.read_text(encoding="utf-8"))
                wr["output_sha256"] = new_sha
                wr["size_bytes"] = len(chunk_paths[cid].read_bytes())
                wr_p.write_text(json.dumps(wr, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except (OSError, json.JSONDecodeError):
                pass
        modified_chunks.add(cid)

    return {
        "repaired_count": repaired_count,
        "deleted_count": deleted_count,
        "retained_count": len(retained_issues),
        "retained_issues": retained_issues,
        "unlocated_issues": unlocated_issues,
        "failed_issues": failed_issues,
        "modified_chunks": sorted(modified_chunks),
        "modified_body_chunks": sorted(c for c in modified_chunks if c not in caption_cids),
        "modified_caption_chunks": sorted(c for c in modified_chunks if c in caption_cids),
    }


def _extract_uncertain_delete_sentences(review_report: str) -> list[str]:
    """Extract complete Chinese sentences marked DELETE/UNCERTAIN_DELETE from a locatable Reviewer report."""
    found: list[str] = []
    for iss in _parse_reviewer_sentence_issues(review_report):
        if iss.get("action") in {"DELETE", "UNCERTAIN_DELETE"}:
            sent = str(iss.get("current_zh") or "").strip()
            if sent and sent not in found:
                found.append(sent)
    return found


def _delete_uncertain_sentences_from_text(text: str, sentences: list[str]) -> tuple[str, list[str]]:
    """Delete complete uncertain Chinese sentences cleanly while preserving surrounding paragraphs."""
    updated = text or ""
    deleted: list[str] = []
    for sent in sentences:
        if not sent:
            continue
        if sent in updated:
            updated = updated.replace(sent, "", 1)
            deleted.append(sent)
        else:
            # Handle PDF line-break / blank-line split anywhere inside the sentence
            compact = re.sub(r"\s+", "", sent)
            if compact:
                pat = re.compile(r"\s*".join(re.escape(ch) for ch in compact))
                m = pat.search(updated)
                if m:
                    updated = updated[:m.start()] + updated[m.end():]
                    deleted.append(sent)
    if deleted:
        updated = re.sub(r"[ \t]+\n", "\n", updated)
        updated = re.sub(r"\n{3,}", "\n\n", updated).strip() + "\n"
    return updated, deleted


def _build_translation_review_prompt(
    *,
    source_path: Path,
    full_translation_path: Path,
    captions_source_path: Path,
    captions_translation_path: Path,
    review_path: Path,
    shards: dict[str, list[Path]],
    prior_round_note: str = "",
    context_brief: str = "",
    programmatic_evidence: str = "",
) -> str:
    src_shard_list = "\n".join(f"  - {p.resolve()}" for p in shards.get("src_body", []))
    zh_shard_list = "\n".join(f"  - {p.resolve()}" for p in shards.get("zh_body", []))
    cap_src_list = "\n".join(f"  - {p.resolve()}" for p in shards.get("src_captions", [])) or f"  - {captions_source_path.resolve()}"
    cap_zh_list = "\n".join(f"  - {p.resolve()}" for p in shards.get("zh_captions", [])) or f"  - {captions_translation_path.resolve()}"
    note_block = f"\nPRIOR AUDIT ROUND CONTEXT:\n{prior_round_note}\n" if prior_round_note else ""
    ctx_block = f"\n{context_brief.strip()}\n" if (context_brief and context_brief.strip()) else ""
    ev_block = (
        f"\nPROGRAMMATIC ANOMALY EVIDENCE (Reviewer is the SOLE adjudicator; verify against the shards and issue REPLACE or DELETE if confirmed):\n{programmatic_evidence.strip()}\n"
        if (programmatic_evidence and programmatic_evidence.strip())
        else ""
    )
    return f"""[ROLE: REVIEWER] [TASK: ACADEMIC TRANSLATION QUALITY GATE]
Read and compare EVERY bounded shard file listed below using your read-only file tools.
Each shard file is intentionally bounded (<= 350 lines) so you can read 100% of every file without truncation.
If any `read` tool output ever shows `[Output truncated. Continue reading with offset: ...]`, you MUST continue reading with `offset` until the end of that file before judging.

Source body shards (draft target scope: main paper only; References & SI excluded):
{src_shard_list}

Chinese body translation shards (draft target scope: main paper only, in order):
{zh_shard_list}

Original figure-caption source shards (main-text figure identity is supplied by the controller):
{cap_src_list}

Chinese figure-caption translation shards (review the actual output, without a formatting-only gate):
{cap_zh_list}

(Reference full paths: source={source_path.resolve()}, translation={full_translation_path.resolve()})
{ctx_block}{ev_block}{note_block}
{BIBLIOGRAPHIC_CITATION_POLICY}
Audit (check the same core translation quality criteria on every round):
1. No body omission: every substantive main-paper sentence and paragraph is translated in order (translation, not summary).
2. No truncation, incomplete sentences, or erroneous splicing.
3. No mistranslation that alters the original meaning or scientific claims.
4. No unsupported additions not present in the English source.
5. No omission of important experimental conditions, qualifiers, equations, numeric values, units, chemical formulae, variables, DOIs, sample identifiers, or scientific Figure/Table/Scheme references. Inline bibliographic citation markers are deliberately excluded: do NOT flag their absence or request that they be restored; flag any remaining or newly added bibliographic marker for removal. Compare original and Chinese caption shards in their source/chunk order and review the actual translated caption content; do not reject a translation solely because controller-side FIGURE_ID or ALLOWED_SUBPANELS wrapper lines were not reproduced. For each FIGURE_ID, use its source-side ALLOWED_SUBPANELS inventory as translation evidence: report a genuine omission of an identified panel label or an invented panel label through this same ordinary Reviewer FAIL/repair path. Do not require wrapper lines to be reproduced in Chinese, and do not create a separate validation pass.
6. No context-coherence defects that impair comprehension.
7. No internal notes, placeholders (such as `[原文无法辨认/需核验]`, `[待确认]`), editorial notes (such as `（删除该重复句）`), patch protocol markers (e.g., PATCH_START/FIND/REPLACE/PATCH_END), or other non-body artifacts. Flag ALL existing `[原文无法辨认/需核验]` or similar placeholder remnants immediately in Round 1—do NOT defer them to later rounds.
8. References/Bibliography lists and Supplementary Information (SI body, SI figures such as Figure S1–S9, SI tables/notes) are excluded from the WeChat draft scope; do NOT flag their absence as FAIL, while still preserving main-body prose sentences that merely mention SI figures.
9. Do NOT request stylistic rewrites of already accurate sentences based on preference; focus strictly on real translation errors, omissions, unsupported additions, and truncation.
10. EVIDENCE INTEGRITY IS MANDATORY: before writing any Issue, locate the exact Chinese text in the specified Chinese shard. Copy it directly from that file; do not reconstruct, paraphrase, normalize punctuation, complete a truncated phrase, or quote from memory. If you cannot select a contiguous verbatim substring and its exact one-based starting line, do NOT issue REPLACE or DELETE for it; omit that finding rather than inventing evidence.
11. The "Current Chinese sentence" field must be an exact contiguous substring of the cited Chinese shard, character-for-character. The "Location" line number is the one-based line number in the underlying file, not the line index of your reasoning or another file. Do not include read-tool line-number prefixes in the quoted text.
12. Never infer or repair an evidence quotation from a similar-looking line. A one-character difference makes the quoted evidence/location invalid; this is an evidence citation, not a bibliographic citation marker.

At the very top of the report output EXACTLY ONE verdict line:
TRANSLATION_STATUS: PASS
or
TRANSLATION_STATUS: FAIL

STRICT OUTPUT FORMAT CONTRACT (MANDATORY — parser will reject any deviation):
- If PASS: output `TRANSLATION_STATUS: PASS` at the top, followed only by a brief confirmation. Do NOT include any `### Issue` or `**ACTION:**` blocks.
- If FAIL: output `TRANSLATION_STATUS: FAIL` at the top, followed by one or more numbered `### Issue N` blocks using this EXACT Markdown structure (exact `### Issue N` heading level, exact `- **Field:**` list markers on every field, and `ACTION` strictly `REPLACE` or `DELETE` only):

### Issue 1
- **ACTION:** REPLACE
- **Location:** <exact chunk/shard file and line number, or FIGURE_ID>
- **Original English sentence:** "<exact English source sentence/fragment>"
- **Current Chinese sentence:** <verbatim Chinese sentence/line copied character-for-character from the audited Chinese shard, including punctuation; do not add surrounding quotation marks>
- **Concrete error and reason:** <what is wrong>
- **Guidance:** <what the revised Chinese sentence should express (for REPLACE) or DELETE_WHOLE_SENTENCE (for DELETE)>

Action definitions:
- **ACTION:** `REPLACE` — source meaning is unambiguous and the error can be fixed directly from source + context (e.g., mistranslation, truncated email/sentence, or a placeholder where the English source sentence is clear).
- **ACTION:** `DELETE` — duplicate sentence, editorial note artifact, pure garbled/unverifiable line, or source-to-translation mapping is ambiguous / scientific configuration/quantity/condition cannot be reliably verified. Program will directly delete the entire `Current Chinese sentence` (never just strip a placeholder leaving a broken fragment).

IMPORTANT: Reviewer ONLY decides `REPLACE` vs `DELETE` and states what the revised sentence should express (Guidance). Do NOT write the final replacement sentence yourself, do NOT ask Repair Worker to write an editorial note like `（删除该重复句）`, do NOT change `### Issue N` to `## Issue N`, and do NOT omit the leading `- ` on any field.
A PASS is allowed only when all listed shards have been read completely and no material omission, mistranslation, unverified scientific claim, or artifact contamination is found.

Return the complete report as your final assistant response, beginning with exactly one TRANSLATION_STATUS verdict. Do not use shell commands or write files. The Python Controller will save your final response to:
{review_path.resolve()}
"""


_SI_CAPTION_PARA_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:Figure|Fig\.|Table|Scheme|Note)\s+S\d+[A-Za-z]?(?:[.:]|\s)",
    re.I,
)
_SI_REF_ENTRY_RE = re.compile(r"^\s*\[S\d+\]\s+")
_PAREN_REF_ENTRY_RE = re.compile(
    r"^\s*\(\d+\)\s+[A-Z][A-Za-z\-]+,.*?(?:19\d\d|20\d\d|10\.\d{4,9}/)",
    re.M,
)


def _is_si_figure_record(figure: dict[str, Any]) -> bool:
    label = str(figure.get("label") or "").strip()
    caption = str(figure.get("full_caption") or figure.get("caption") or "").strip()
    return bool(
        re.match(r"^(?:Figure|Fig\.)\s*S\d+\b", label, re.I)
        or re.match(r"^(?:Figure|Fig\.)\s*S\d+\b", caption, re.I)
    )


def _filter_draft_target_body(text: str) -> str:
    """Exclude References and Supplementary Information (SI) from draft translation & review scope
    while preserving main-paper body prose (including inline mentions of Figure S4) and main headings.
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    try:
        from scripts.document_ir import BlockType, classify_and_build_ir, partition_for_chunking
        blocks = classify_and_build_ir(normalized)
        translatable, _ = partition_for_chunking(blocks)
    except ImportError:
        return normalized

    kept: list[str] = []
    in_si_section = False
    for blk in translatable:
        content = (blk.content or "").strip()
        if not content:
            continue
        if blk.block_type == BlockType.APPENDIX:
            in_si_section = True
            continue
        if in_si_section:
            continue
        if _SI_CAPTION_PARA_RE.match(content) or _SI_REF_ENTRY_RE.match(content):
            continue
        if len(_PAREN_REF_ENTRY_RE.findall(content)) >= 2 or (
            blk.order >= len(blocks) * 0.6 and _PAREN_REF_ENTRY_RE.match(content)
        ):
            continue
        kept.append(content)
    return "\n\n".join(kept).strip()


def _detect_suspected_pdf_tail_spans(source_text: str) -> list[dict[str, Any]]:
    """Locate suspected PDF margin/footer extraction pollution spans with their page numbers.
    Targets vertical single-letter runs adjacent to email domains and truncated trailing e-mail lines.
    """
    lines = (source_text or "").splitlines()
    spans: list[dict[str, Any]] = []
    cur_page = 0
    page_re = re.compile(r"^\s*#*\s*---\s*Page\s*(\d+)\s*---\s*$")
    single_char_re = re.compile(r"^[A-Za-z][.,;:]?$")
    email_frag_re = re.compile(
        r"^(?:[A-Za-z0-9._-]+\.)?(?:edu|ac|org|com|cn|hk)\b.*;.*@|^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+"
    )
    trunc_email_re = re.compile(r"^e-mail:\s+.*@[A-Za-z0-9.-]+\.[A-Za-z]$", re.I)

    i = 0
    while i < len(lines):
        m_pg = page_re.match(lines[i])
        if m_pg:
            cur_page = int(m_pg.group(1))
            i += 1
            continue
        if single_char_re.match(lines[i].strip()):
            j = i
            while j < len(lines) and single_char_re.match(lines[j].strip()):
                j += 1
            if (j - i) >= 4 and j < len(lines) and email_frag_re.search(lines[j].strip()):
                frag = "\n".join(lines[i:j + 1])
                spans.append({
                    "span_id": f"tail_vert_p{cur_page}_L{i + 1}",
                    "page_number": cur_page,
                    "text": frag,
                })
                i = j + 1
                continue
        if trunc_email_re.match(lines[i].strip()):
            spans.append({
                "span_id": f"tail_trunc_email_p{cur_page}_L{i + 1}",
                "page_number": cur_page,
                "text": lines[i],
            })
        i += 1
    return spans


def _adjudicate_and_filter_pdf_tail_pollution(
    *,
    source_text: str,
    pdf_path: Path,
    translation_dir: Path,
    project_root: str,
) -> tuple[str, dict[str, Any]]:
    """Use PDF vision adjudication to EXCLUDE confirmed margin/footer pollution without regex deletion."""
    suspected = _detect_suspected_pdf_tail_spans(source_text)
    if not suspected or not pdf_path.is_file():
        return source_text, {"status": "NO_SUSPECTED_SPANS", "judgments": [], "excluded_span_ids": [], "evidence_only": True}

    raw_sha = _sha256_bytes(source_text.encode("utf-8"))
    diag_dir = translation_dir / "diagnostics"
    adj_path = diag_dir / "pdf_span_adjudication.json"
    cached: dict[str, Any] | None = None
    if adj_path.is_file():
        try:
            cand = json.loads(adj_path.read_text(encoding="utf-8"))
            if isinstance(cand, dict) and cand.get("source_sha256") == raw_sha and isinstance(cand.get("judgments"), list):
                cached = cand
        except (OSError, json.JSONDecodeError):
            cached = None

    if cached is None:
        # Vision adjudication disabled by user policy; keep source text unmodified without calling vision models.
        cached = {
            "source_sha256": raw_sha,
            "status": "VISION_DISABLED_BY_USER_POLICY",
            "suspected_spans": suspected,
            "judgments": [],
        }
        _atomic_write_json(adj_path, cached)

    judgment_map = {
        str(j.get("span_id") or ""): str(j.get("decision") or "").upper()
        for j in (cached.get("judgments") or [])
        if isinstance(j, dict)
    }
    vision_flagged_exclude_ids: list[str] = []
    for sp in suspected:
        sid = sp["span_id"]
        if judgment_map.get(sid) == "EXCLUDE" and sp["text"] in source_text:
            vision_flagged_exclude_ids.append(sid)
    return source_text, {
        **cached,
        "suspected_spans": suspected,
        "excluded_span_ids": [],
        "evidence_only": True,
        "vision_flagged_exclude_ids": vision_flagged_exclude_ids,
    }



def _translation_review_pass_is_hash_bound(
    *,
    manifest: dict[str, Any],
    review_job: dict[str, Any],
    review_text: str,
    review_bytes: bytes,
    observed_shard_sha256: dict[str, str],
    review_path: Path,
) -> bool:
    """Accept cache only when one completed Reviewer PASS binds the exact current assets."""
    if not isinstance(manifest, dict) or not isinstance(review_job, dict):
        return False
    if not (
        manifest.get("complete") is True
        and manifest.get("status") == "complete"
        and manifest.get("review_status") == "PASS"
        and review_job.get("state") == "completed"
    ):
        return False

    job_id = str(review_job.get("job_id") or "").strip()
    model_id = str(review_job.get("model_id") or "").strip()
    input_signature = str(review_job.get("input_signature") or "").strip()
    if not job_id or not model_id or not input_signature:
        return False
    if (
        manifest.get("review_job_id") != job_id
        or manifest.get("review_model") != model_id
        or manifest.get("review_input_signature") != input_signature
        or manifest.get("review_round") != review_job.get("review_round")
    ):
        return False

    report_sha = _sha256_bytes(review_bytes)
    text_sha = _sha256_bytes(review_text.encode("utf-8"))
    if (
        review_job.get("output_sha256") != report_sha
        or review_job.get("report_sha256") != text_sha
        or manifest.get("review_report_sha256") != report_sha
        or manifest.get("review_text_sha256") != text_sha
        or manifest.get("review_path") != str(review_path)
    ):
        return False
    if str(review_job.get("translation_dir") or "") != str(review_path.parent.resolve()):
        return False

    verdicts = re.findall(
        r"(?im)^\s*TRANSLATION_STATUS:\s*(PASS|FAIL)\s*$",
        review_text or "",
    )
    if verdicts != ["PASS"]:
        return False

    job_shards = review_job.get("shard_sha256")
    manifest_shards = manifest.get("review_shard_sha256")
    return (
        isinstance(job_shards, dict)
        and bool(job_shards)
        and job_shards == manifest_shards
        and job_shards == observed_shard_sha256
    )


_TRANSLATION_FINALIZATION_STATUS = "FINALIZED_AFTER_3_REPAIR_ROUNDS"


def _translation_chunk_receipt_sha256(records: list[dict[str, Any]]) -> str:
    """Hash ordered source/output receipts without collapsing or reordering chunks."""
    normalized = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Translation chunk receipt is not an object.")
        output_raw = str(record.get("output_path") or "")
        normalized.append({
            "chunk_id": str(record.get("chunk_id") or ""),
            "input_sha256": str(record.get("input_sha256") or ""),
            "output_sha256": str(record.get("output_sha256") or ""),
            "state": str(record.get("state") or ""),
            "output_path": str(Path(output_raw).resolve()) if output_raw else "",
        })
    return _sha256_bytes(json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _archive_translation_review_shards(
    translation_dir: Path, shard_sha256: dict[str, str], review_round: int
) -> str:
    """Preserve exact pre-repair Reviewer inputs before the final repair rewrites working shards."""
    if review_round != 2 or not isinstance(shard_sha256, dict) or not shard_sha256:
        raise ValueError("Three-round finalization requires the third-round Reviewer shard manifest.")
    source_dir = translation_dir / "review_shards"
    expected_names = set(shard_sha256)
    observed_names = {p.name for p in source_dir.glob("*.md") if p.is_file()} if source_dir.is_dir() else set()
    if observed_names != expected_names:
        raise ValueError("The third-round Reviewer shard inventory changed before it could be archived.")
    archive_dir = translation_dir / "review_history" / "round_3"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for name, expected_sha in shard_sha256.items():
        if Path(name).name != name or not expected_sha:
            raise ValueError(f"Invalid third-round Reviewer shard receipt: {name!r}.")
        raw = (source_dir / name).read_bytes()
        if _sha256_bytes(raw) != expected_sha:
            raise ValueError(f"Third-round Reviewer shard hash changed before archive: {name}.")
        dest = archive_dir / name
        if dest.exists() and dest.read_bytes() != raw:
            raise ValueError(f"Existing third-round Reviewer shard archive conflicts: {name}.")
        if not dest.exists():
            dest.write_bytes(raw)
        if _sha256_bytes(dest.read_bytes()) != expected_sha:
            raise ValueError(f"Archived third-round Reviewer shard failed SHA-256 verification: {name}.")
    if {p.name for p in archive_dir.glob("*.md") if p.is_file()} != expected_names:
        raise ValueError("The archived third-round Reviewer shard inventory is incomplete or contains extras.")
    return str(archive_dir.relative_to(translation_dir))


def _verify_translation_finalization(
    *,
    manifest: dict[str, Any],
    translation_dir: Path,
    source_text: str,
    captions_source: str,
    figure_caption_inputs: list[tuple[int, str]],
    full_translation_path: Path,
    captions_translation_path: Path,
    review_path: Path,
    review_job_path: Path,
) -> tuple[bool, str]:
    """Verify a three-repair draft handoff without treating its historical FAIL as PASS."""
    try:
        proof = manifest.get("finalization_proof")
        if not isinstance(proof, dict):
            return False, "The three-round finalization proof is missing."
        if not (
            manifest.get("finalization_status") == _TRANSLATION_FINALIZATION_STATUS
            and proof.get("status") == _TRANSLATION_FINALIZATION_STATUS
            and manifest.get("repair_rounds_completed") == 3
            and proof.get("repair_rounds_completed") == 3
            and manifest.get("post_repair_reviewer_run") is False
            and proof.get("post_repair_reviewer_run") is False
            and manifest.get("draft_delivery_eligible") is True
            and proof.get("draft_delivery_eligible") is True
            and manifest.get("complete") is True
            and manifest.get("status") == "finalized_after_repairs"
            and manifest.get("review_status") == "FAIL"
        ):
            return False, "The finalization status or non-PASS review state is inconsistent."
        current_source_sha = _sha256_bytes(source_text.encode("utf-8"))
        if (
            manifest.get("source_sha256") != current_source_sha
            or proof.get("source_sha256") != current_source_sha
        ):
            return False, "The source-body SHA-256 no longer matches the finalization proof."
        if manifest.get("caption_source_sha256") != _sha256_bytes(captions_source.encode("utf-8")):
            return False, "The source-caption SHA-256 no longer matches the finalization proof."

        body_bytes = full_translation_path.read_bytes()
        caption_bytes = captions_translation_path.read_bytes()
        body_sha, caption_sha = _sha256_bytes(body_bytes), _sha256_bytes(caption_bytes)
        if (
            body_sha != manifest.get("full_translation_sha256")
            or body_sha != proof.get("full_translation_sha256")
            or caption_sha != manifest.get("figure_captions_sha256")
            or caption_sha != proof.get("figure_captions_sha256")
        ):
            return False, "A finalized translation asset changed after its recorded SHA-256."

        source_chunks = _split_translation_chunks(source_text)
        body_records = manifest.get("body_chunks")
        if not isinstance(body_records, list) or len(body_records) != len(source_chunks):
            return False, "The final body chunk receipt inventory is incomplete."
        seen_ids, rebuilt_body_parts = set(), []
        for source_chunk, record in zip(source_chunks, body_records):
            if not isinstance(record, dict):
                return False, "A final body chunk receipt is malformed."
            chunk_id, output_raw = str(record.get("chunk_id") or ""), str(record.get("output_path") or "")
            output_path = Path(output_raw) if output_raw else None
            if (
                not chunk_id or chunk_id in seen_ids
                or record.get("state") not in {"complete", "completed"}
                or record.get("input_sha256") != _sha256_bytes(source_chunk.encode("utf-8"))
                or not output_path or not output_path.is_file()
            ):
                return False, "A final body chunk is missing, duplicated, incomplete, or bound to different source text."
            seen_ids.add(chunk_id)
            raw = output_path.read_bytes()
            if not record.get("output_sha256") or record.get("output_sha256") != _sha256_bytes(raw):
                return False, f"Final body chunk output hash mismatch: {chunk_id}."
            rebuilt_body_parts.append(
                raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
            )
        rebuilt_body = "\n\n".join(part for part in rebuilt_body_parts if part).strip() + "\n"
        if rebuilt_body.encode("utf-8") != body_bytes:
            return False, "The full-translation asset does not reconstruct from its ordered chunk receipts."

        caption_records = manifest.get("caption_chunks")
        if not isinstance(caption_records, list):
            return False, "The final figure-caption chunk receipts are missing."
        rebuilt_captions, identity_map = _build_identity_bound_figure_caption_asset(
            captions_source, figure_caption_inputs, caption_records
        )
        if rebuilt_captions.encode("utf-8") != caption_bytes:
            return False, "The figure-caption asset does not reconstruct from its ordered source-bound chunk receipts."
        if identity_map != manifest.get("figure_caption_identity_map"):
            return False, "The figure-caption identity map differs from its verified chunk receipts."
        if (
            _translation_chunk_receipt_sha256(body_records) != proof.get("body_chunk_receipts_sha256")
            or _translation_chunk_receipt_sha256(caption_records) != proof.get("caption_chunk_receipts_sha256")
        ):
            return False, "The final ordered chunk-receipt digest does not match the finalization proof."

        if not review_path.is_file() or not review_job_path.is_file():
            return False, "The original third-round Reviewer report or job record is missing."
        report_bytes = review_path.read_bytes()
        report_text = report_bytes.decode("utf-8", errors="replace")
        report_sha, report_text_sha = _sha256_bytes(report_bytes), _sha256_bytes(report_text.encode("utf-8"))
        verdicts = re.findall(r"(?im)^\s*TRANSLATION_STATUS:\s*(PASS|FAIL)\s*$", report_text)
        if verdicts != ["FAIL"]:
            return False, "The preserved third-round Reviewer report is not exactly one real FAIL verdict."
        job = json.loads(review_job_path.read_text(encoding="utf-8"))
        review_proof = proof.get("review")
        if not isinstance(review_proof, dict):
            return False, "The historical Reviewer provenance is missing from the finalization proof."
        if not (
            job.get("state") == "completed" and job.get("job_id") and job.get("model_id") and job.get("input_signature")
            and job.get("review_round") == 2 and manifest.get("review_round") == 2
            and manifest.get("review_job_id") == job.get("job_id")
            and manifest.get("review_model") == job.get("model_id")
            and manifest.get("review_input_signature") == job.get("input_signature")
            and job.get("translation_dir") == str(translation_dir.resolve())
            and job.get("output_sha256") == report_sha and job.get("report_sha256") == report_text_sha
            and manifest.get("review_report_sha256") == report_sha
            and manifest.get("review_text_sha256") == report_text_sha
            and manifest.get("review_path") == str(review_path)
            and review_proof.get("verdict") == "FAIL"
            and review_proof.get("job_id") == job.get("job_id")
            and review_proof.get("model_id") == job.get("model_id")
            and review_proof.get("input_signature") == job.get("input_signature")
            and review_proof.get("review_round") == 2
            and review_proof.get("report_sha256") == report_sha
            and review_proof.get("report_text_sha256") == report_text_sha
            and review_proof.get("shard_sha256") == job.get("shard_sha256")
            and job.get("shard_sha256") == manifest.get("review_shard_sha256")
        ):
            return False, "The preserved Reviewer FAIL report, job, and manifest do not share exact provenance."

        archive_raw = str(review_proof.get("shard_archive") or "")
        archive_rel = Path(archive_raw)
        if not archive_raw or archive_rel.is_absolute() or ".." in archive_rel.parts:
            return False, "The archived third-round Reviewer input path is invalid."
        archive_dir = (translation_dir / archive_rel).resolve()
        if translation_dir.resolve() not in archive_dir.parents:
            return False, "The archived third-round Reviewer inputs escape the translation directory."
        expected_shards = review_proof.get("shard_sha256")
        archived = {p.name: p.read_bytes() for p in archive_dir.glob("*.md") if p.is_file()} if archive_dir.is_dir() else {}
        if not isinstance(expected_shards, dict) or set(archived) != set(expected_shards):
            return False, "The archived third-round Reviewer shard inventory is incomplete or contains extras."
        for name, expected_sha in expected_shards.items():
            if _sha256_bytes(archived[name]) != expected_sha:
                return False, f"The archived third-round Reviewer input no longer matches its SHA-256: {name}."
        if expected_shards != job.get("shard_sha256"):
            return False, "Archived Reviewer input hashes differ from the historical Reviewer job."
        return True, ""
    except Exception as exc:
        return False, f"Finalization proof verification failed: {type(exc).__name__}: {exc}"


def _is_pre_dispatch_blocked_error(err_text: str | None) -> bool:
    low = str(err_text or "").lower()
    return (
        "no worker was dispatched" in low
        or "no new worker was dispatched" in low
        or "no output was overwritten" in low
    )


def _is_pre_dispatch_blocked_record(record: dict[str, Any] | None) -> bool:
    if not isinstance(record, dict):
        return False
    if record.get("job_id"):
        return False
    if record.get("state") in {"pre_dispatch_blocked", "dispatch_blocked", "rejected_pre_submission"}:
        return True
    if record.get("job_created") is False:
        return True
    return _is_pre_dispatch_blocked_error(str(record.get("error") or ""))


def _make_reviewer_attempt_result_path(base_path: Path, tag: str) -> Path:
    safe_tag = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(tag or "attempt")).strip("._-")[:64] or "attempt"
    return base_path.with_name(f"{base_path.stem}.{safe_tag}{base_path.suffix}")


def run_full_translation_worker(
    project_root: str,
    paper_bundle_path: Path,
    translator_candidates: list[dict],
    reviewer_candidates: list[dict],
    catalog_source: str,
    allow_over_limit: bool = False,
    timeout_seconds: int = 600,
    context_translation_enabled: bool = False,
) -> dict:
    """Create/resume translation via a real Reviewer PASS or a separately proven three-repair finalization."""
    if not HAS_OPENCODE:
        return {"success": False, "error": "OpenCode CLI is not available"}
    if not translator_candidates:
        return {"success": False, "error": "No authorized Translator model is available."}
    if not reviewer_candidates:
        return {"success": False, "error": "No authorized translation Reviewer model is available."}

    source_path = paper_bundle_path.parent / "full_text_extracted.md"
    if not source_path.is_file():
        return {"success": False, "error": f"Extracted full text is missing: {source_path}"}

    translation_dir = paper_bundle_path.parent.parent / "translation"
    sections_dir = translation_dir / "sections"
    captions_dir = translation_dir / "figure_caption_chunks"
    translation_dir.mkdir(parents=True, exist_ok=True)
    sections_dir.mkdir(parents=True, exist_ok=True)
    captions_dir.mkdir(parents=True, exist_ok=True)

    raw_source_text = source_path.read_bytes().decode("utf-8", errors="replace")
    source_text = _filter_draft_target_body(raw_source_text)
    source_text, _pdf_tail_adj = _adjudicate_and_filter_pdf_tail_pollution(
        source_text=source_text,
        pdf_path=paper_bundle_path.parent.parent / "paper.pdf",
        translation_dir=translation_dir,
        project_root=project_root,
    )
    source_sha = _sha256_bytes(source_text.encode("utf-8"))
    bundle = json.loads(paper_bundle_path.read_text(encoding="utf-8"))
    canon_doi = _resolve_canonical_doi(paper_bundle_path, bundle=bundle)
    figures = sorted(
        (fig for fig in bundle.get("figures", []) if not _is_si_figure_record(fig)),
        key=lambda item: int(item.get("fig_id", item.get("fig_num", 0))),
    )
    caption_source_parts = []
    figure_caption_inputs: list[tuple[int, str]] = []
    resolved_caption_texts: list[str] = []
    for figure in figures:
        figure_id = int(figure.get("fig_id", figure.get("fig_num", 0)))
        allowed = figure.get("subpanels_detected", [])
        caption = _resolve_figure_caption(figure, source_text).strip()
        if not caption:
            raise RuntimeError(f"FIGURE_ID {figure_id} has no source caption; translation cannot be identity-bound.")
        figure_caption_inputs.append((figure_id, caption))
        resolved_caption_texts.append(caption)
        caption_source_parts.append(
            f"FIGURE_ID: {figure_id}\n"
            f"ALLOWED_SUBPANELS: {', '.join(allowed)}\n"
            f"ORIGINAL_CAPTION:\n{caption}"
        )
    captions_source = "\n\n".join(caption_source_parts)
    # The Translator receives only the actual caption text. Figure identity is
    # carried by ordered source/chunk SHA provenance and restored by the controller.
    caption_translation_source = "\n\n".join(caption for _fid, caption in figure_caption_inputs)
    caption_source_sha = _sha256_bytes(captions_source.encode("utf-8"))

    paper_context: dict | None = None
    if context_translation_enabled:
        try:
            _prep_canon_doi = _resolve_canonical_doi(paper_bundle_path, bundle=bundle)
            ctx_bundle = {**bundle, "doi": _prep_canon_doi} if (_prep_canon_doi and not bundle.get("doi")) else bundle
            paper_context = init_or_load_translation_context(translation_dir, ctx_bundle, source_text)
        except Exception as ctx_exc:
            raise RuntimeError(
                f"[Context Translation Fail-Closed] Failed initializing paper translation context: {ctx_exc}"
            ) from ctx_exc

    manifest_path = translation_dir / "translation_manifest.json"
    old_manifest = {}
    previous_body_records: list[dict[str, Any]] = []
    previous_caption_records: list[dict[str, Any]] = []
    try:
        old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if old_manifest.get("prompt_version") == TRANSLATION_PROMPT_VERSION:
            previous_body_records = list(old_manifest.get("body_chunks") or [])
            previous_caption_records = list(old_manifest.get("caption_chunks") or [])
        if (
            old_manifest.get("source_sha256") != source_sha
            or old_manifest.get("caption_source_sha256") != caption_source_sha
            or old_manifest.get("prompt_version") != TRANSLATION_PROMPT_VERSION
        ):
            old_manifest = {}
            previous_body_records = []
            previous_caption_records = []
    except (OSError, json.JSONDecodeError):
        old_manifest = {}

    full_translation_path = translation_dir / "full_translation.md"
    captions_source_path = translation_dir / "figure_captions_source.md"
    captions_translation_path = translation_dir / "figure_captions_zh.md"
    review_path = translation_dir / "translation_review.md"
    review_job_path = translation_dir / "translation_review_job.json"
    _atomic_write_text(captions_source_path, captions_source)

    if old_manifest.get("finalization_status") == _TRANSLATION_FINALIZATION_STATUS:
        final_ok, final_error = _verify_translation_finalization(
            manifest=old_manifest, translation_dir=translation_dir,
            source_text=source_text, captions_source=captions_source,
            figure_caption_inputs=figure_caption_inputs,
            full_translation_path=full_translation_path,
            captions_translation_path=captions_translation_path,
            review_path=review_path, review_job_path=review_job_path,
        )
        if not final_ok:
            return {"success": False, "status": "FINALIZATION_PROOF_INVALID", "error": final_error, "manifest_path": str(manifest_path)}
        return {
            "success": True, "finalized_after_repairs": True,
            "finalization_status": _TRANSLATION_FINALIZATION_STATUS, "reused_cache": True,
            "context_mode": old_manifest.get("context_mode"), "session_id": old_manifest.get("session_id"),
            "model": old_manifest.get("review_model"), "job_id": old_manifest.get("review_job_id"),
            "full_translation_path": str(full_translation_path), "figure_captions_path": str(captions_translation_path),
            "manifest_path": str(manifest_path), "review_path": str(review_path),
            "body_chunks": len(old_manifest.get("body_chunks") or []),
            "caption_chunks": len(old_manifest.get("caption_chunks") or []),
            "recovery_count": int(old_manifest.get("recovery_count") or 0), "usage": {},
        }

    expected_caption_identity = [
        {
            "figure_id": fid,
            "source_caption_sha256": _sha256_bytes(
                re.sub(r"\s+", " ", caption).strip().encode("utf-8")
            ),
        }
        for fid, caption in figure_caption_inputs
    ]
    cached_caption_identity = old_manifest.get("figure_caption_identity_map")
    cached_caption_identity_ok = (
        isinstance(cached_caption_identity, list)
        and [
            {
                "figure_id": item.get("figure_id"),
                "source_caption_sha256": item.get("source_caption_sha256"),
            }
            for item in cached_caption_identity if isinstance(item, dict)
        ] == expected_caption_identity
        and all(
            isinstance(item, dict) and item.get("translation_chunk_ids")
            for item in cached_caption_identity
        )
    )
    can_reuse_complete_manifest = (
        cached_caption_identity_ok
        and old_manifest.get("complete") is True
        and old_manifest.get("status") == "complete"
        and old_manifest.get("review_status") == "PASS"
        and full_translation_path.is_file()
        and captions_translation_path.is_file()
        and review_path.is_file()
        and review_job_path.is_file()
        and (
            not context_translation_enabled
            or old_manifest.get("context_mode") == "context_continuous"
        )
    )
    if can_reuse_complete_manifest:
        try:
            body_bytes = full_translation_path.read_bytes()
            caption_bytes = captions_translation_path.read_bytes()
            review_bytes = review_path.read_bytes()
            cached_review = review_bytes.decode("utf-8", errors="replace")
            cached_review_job = json.loads(review_job_path.read_text(encoding="utf-8"))
            body_sha = _sha256_bytes(body_bytes)
            caption_sha = _sha256_bytes(caption_bytes)

            # Rebuild the controller-owned identity asset from its chunk receipts.
            rebuilt_caption_asset, rebuilt_caption_identity = _build_identity_bound_figure_caption_asset(
                captions_source,
                figure_caption_inputs,
                list(old_manifest.get("caption_chunks") or []),
            )
            caption_receipts_ok = (
                rebuilt_caption_asset.encode("utf-8") == caption_bytes
                and rebuilt_caption_identity == cached_caption_identity
            )

            # Recreate the actual reviewer shards and compare every file hash with
            # the completed job. A stale report or a replaced shard cannot be reused.
            cached_shards = _build_translation_review_shards(
                translation_dir,
                source_text,
                body_bytes.decode("utf-8", errors="replace"),
                captions_source,
                caption_bytes.decode("utf-8", errors="replace"),
            )
            observed_shard_sha256 = {
                path.name: _sha256_bytes(path.read_bytes())
                for key in ("src_body", "zh_body", "src_captions", "zh_captions")
                for path in cached_shards.get(key, [])
            }
            pass_evidence_ok = _translation_review_pass_is_hash_bound(
                manifest=old_manifest,
                review_job=cached_review_job,
                review_text=cached_review,
                review_bytes=review_bytes,
                observed_shard_sha256=observed_shard_sha256,
                review_path=review_path,
            )
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, RuntimeError):
            caption_receipts_ok = False
            pass_evidence_ok = False

        if (
            caption_receipts_ok
            and pass_evidence_ok
            and body_sha == old_manifest.get("full_translation_sha256")
            and caption_sha == old_manifest.get("figure_captions_sha256")
        ):
            cached_recovery = sum(
                int(r.get("recovery_count", 0))
                for r in (old_manifest.get("body_chunks", []) + old_manifest.get("caption_chunks", []))
                if isinstance(r, dict)
            )
            return {
                "success": True,
                "reused_cache": True,
                "context_mode": old_manifest.get("context_mode", "legacy_isolated"),
                "session_id": old_manifest.get("session_id"),
                "model": old_manifest.get("review_model"),
                "job_id": old_manifest.get("review_job_id"),
                "full_translation_path": str(full_translation_path),
                "figure_captions_path": str(captions_translation_path),
                "manifest_path": str(manifest_path),
                "review_path": str(review_path),
                "body_chunks": len(old_manifest.get("body_chunks", [])),
                "caption_chunks": len(old_manifest.get("caption_chunks", [])),
                "recovery_count": cached_recovery,
                "usage": {},
            }

    manifest = {
        "schema_version": 1,
        "paper_bundle": str(paper_bundle_path),
        "source_path": str(source_path),
        "source_sha256": source_sha,
        "caption_source_sha256": caption_source_sha,
        "prompt_version": TRANSLATION_PROMPT_VERSION,
        "catalog_source": catalog_source,
        "context_mode": "context_continuous" if context_translation_enabled else "legacy_isolated",
        "context_schema_version": int((paper_context or {}).get("schema_version") or 1) if context_translation_enabled else 0,
        "translation_context_path": str(translation_dir / "translation_context.json") if context_translation_enabled else None,
        "status": "in_progress",
        "body_chunks": [],
        "caption_chunks": [],
        "review_status": "pending",
    }
    _atomic_write_json(manifest_path, manifest)

    try:
        translated_body, body_records = _translate_text_asset(
            project_root=project_root,
            asset_name="body",
            source_text=source_text,
            output_dir=sections_dir,
            model_candidates=translator_candidates,
            catalog_source=catalog_source,
            allow_over_limit=allow_over_limit,
            timeout_seconds=timeout_seconds,
            previous_records=previous_body_records,
            context_translation_enabled=context_translation_enabled,
            translation_dir=translation_dir,
            paper_context=paper_context,
            full_paper_source_text=source_text,
            full_paper_source_sha=source_sha,
            pdf_path=paper_bundle_path.parent.parent / "paper.pdf",
        )
    except SourceRecoveryRequiredError as exc:
        manifest["status"] = "SOURCE_RECOVERY_REQUIRED"
        manifest["complete"] = False
        manifest["review_status"] = "BLOCKED"
        manifest["error"] = str(exc)
        manifest["source_recovery_required"] = exc.details
        _atomic_write_json(manifest_path, manifest)
        return {
            "success": False,
            "status": "SOURCE_RECOVERY_REQUIRED",
            "error": str(exc),
            "manifest_path": str(manifest_path),
            "details": exc.details,
        }
    manifest["body_chunks"] = body_records
    _atomic_write_text(full_translation_path, translated_body)
    if context_translation_enabled and paper_context is not None:
        manifest["context_version"] = paper_context.get("context_version")
        manifest["context_sha256"] = paper_context.get("context_sha256")
        manifest["semantic_context_sha256"] = paper_context.get("semantic_context_sha256")
        manifest["session_id"] = (paper_context.get("session_state") or {}).get("last_verified_session_id")
        manifest["last_verified_message_id"] = (paper_context.get("session_state") or {}).get("last_verified_message_id")
    _atomic_write_json(manifest_path, manifest)

    if captions_source.strip():
        try:
            translated_captions, caption_records = _translate_text_asset(
                project_root=project_root,
                asset_name="figure_captions",
                source_text=caption_translation_source,
                output_dir=captions_dir,
                model_candidates=translator_candidates,
                catalog_source=catalog_source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=timeout_seconds,
                previous_records=previous_caption_records,
                context_translation_enabled=context_translation_enabled,
                translation_dir=translation_dir,
                paper_context=paper_context,
                full_paper_source_text=source_text,
                full_paper_source_sha=source_sha,
                extra_verified_texts=resolved_caption_texts or None,
                pdf_path=paper_bundle_path.parent.parent / "paper.pdf",
                one_chunk_per_paragraph=True,
            )
        except SourceRecoveryRequiredError as exc:
            manifest["status"] = "SOURCE_RECOVERY_REQUIRED"
            manifest["complete"] = False
            manifest["review_status"] = "BLOCKED"
            manifest["error"] = str(exc)
            manifest["source_recovery_required"] = exc.details
            _atomic_write_json(manifest_path, manifest)
            return {
                "success": False,
                "status": "SOURCE_RECOVERY_REQUIRED",
                "error": str(exc),
                "manifest_path": str(manifest_path),
                "details": exc.details,
            }
    else:
        translated_captions, caption_records = "", []
    translated_captions, caption_identity_map = _build_identity_bound_figure_caption_asset(
        captions_source, figure_caption_inputs, caption_records
    )
    _atomic_write_text(captions_translation_path, translated_captions)
    manifest["caption_chunks"] = caption_records
    manifest["figure_caption_identity_map"] = caption_identity_map
    if context_translation_enabled and paper_context is not None:
        manifest["context_version"] = paper_context.get("context_version")
        manifest["context_sha256"] = paper_context.get("context_sha256")
        manifest["semantic_context_sha256"] = paper_context.get("semantic_context_sha256")
        manifest["session_id"] = (paper_context.get("session_state") or {}).get("last_verified_session_id")
        manifest["last_verified_message_id"] = (paper_context.get("session_state") or {}).get("last_verified_message_id")
    translation_recovery_count = sum(
        int(r.get("recovery_count", 0))
        for r in (body_records + caption_records)
        if isinstance(r, dict)
    )
    manifest["recovery_count"] = translation_recovery_count
    manifest["full_translation_sha256"] = _sha256_bytes(translated_body.encode("utf-8"))
    manifest["figure_captions_sha256"] = _sha256_bytes(translated_captions.encode("utf-8"))
    _atomic_write_json(manifest_path, manifest)

    # Two ordinary Reviewer-triggered repairs plus one final bounded repair.
    # The loop below therefore performs at most three Reviewer rounds.
    max_review_repair_rounds = 2

    last_error = ""
    prior_round_note = ""
    review_recovery_rounds = 0

    for review_round in range(max_review_repair_rounds + 1):
        shards = _build_translation_review_shards(
            translation_dir,
            source_text,
            translated_body,
            captions_source,
            translated_captions,
        )
        review_ctx_brief = _require_context_brief(
            paper_context,
            translation_dir=translation_dir,
            context_translation_enabled=context_translation_enabled,
            asset_name="review",
            include_pending_conflicts=True,
        )
        programmatic_evidence = _collect_translation_anomalies_evidence(
            source_text=source_text,
            translated_body=translated_body,
            translated_captions=translated_captions,
            canonical_doi=canon_doi,
            pdf_tail_adj=_pdf_tail_adj,
        )
        review_shard_sha256 = {
            p.name: _sha256_bytes(p.read_bytes())
            for key in ("src_body", "zh_body", "src_captions", "zh_captions")
            for p in shards.get(key, [])
        }
        review_prompt = _build_translation_review_prompt(
            source_path=source_path,
            full_translation_path=full_translation_path,
            captions_source_path=captions_source_path,
            captions_translation_path=captions_translation_path,
            review_path=review_path,
            shards=shards,
            prior_round_note=prior_round_note,
            context_brief=review_ctx_brief,
            programmatic_evidence=programmatic_evidence,
        )
        review_input_signature = _sha256_bytes(json.dumps({
            "review_shard_sha256": review_shard_sha256,
            "prompt_version": TRANSLATION_PROMPT_VERSION,
            "review_protocol": "sharded-v2",
            "review_round": review_round,
            "source_sha256": source_sha,
            "caption_source_sha256": caption_source_sha,
            "full_translation_sha256": _sha256_bytes(full_translation_path.read_bytes()),
            "figure_captions_sha256": _sha256_bytes(captions_translation_path.read_bytes()),
            "reviewer_models": [item["model_id"] for item in reviewer_candidates],
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))

        saved_review_job = {}
        if review_job_path.is_file():
            try:
                saved_review_job = json.loads(review_job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise RuntimeError(f"Unreadable translation Reviewer job checkpoint: {review_job_path}")

        completed_review_reusable = False
        if saved_review_job.get("state") == "completed" and saved_review_job.get("input_signature") == review_input_signature:
            if review_path.is_file():
                cached_bytes = review_path.read_bytes()
                cached_text = cached_bytes.decode("utf-8", errors="replace")
                cached_verdicts = re.findall(
                    r"(?im)^\s*TRANSLATION_STATUS:\s*(PASS|FAIL)\s*$", cached_text
                )
                if (
                    cached_verdicts == ["PASS"]
                    and saved_review_job.get("job_id")
                    and saved_review_job.get("model_id")
                    and saved_review_job.get("report_sha256") == _sha256_bytes(cached_text.encode("utf-8"))
                    and saved_review_job.get("output_sha256") == _sha256_bytes(cached_bytes)
                    and saved_review_job.get("shard_sha256") == review_shard_sha256
                ):
                    manifest["review_status"] = "PASS"
                    manifest["review_model"] = saved_review_job.get("model_id")
                    manifest["review_job_id"] = saved_review_job.get("job_id")
                    manifest["review_input_signature"] = saved_review_job.get("input_signature")
                    manifest["review_round"] = saved_review_job.get("review_round")
                    manifest["review_shard_sha256"] = saved_review_job.get("shard_sha256")
                    manifest["review_report_sha256"] = _sha256_bytes(cached_bytes)
                    manifest["review_text_sha256"] = _sha256_bytes(cached_text.encode("utf-8"))
                    manifest["review_path"] = str(review_path)
                    manifest["status"] = "complete"
                    manifest["complete"] = True
                    _atomic_write_json(manifest_path, manifest)
                    completed_review_reusable = True
                elif cached_verdicts == ["FAIL"] and review_round >= max_review_repair_rounds:
                    manifest["review_status"] = "FAIL"
                    manifest["status"] = "failed"
                    manifest["complete"] = False
                    manifest["review_error"] = "Previously completed Reviewer job returned TRANSLATION_STATUS: FAIL."
                    _atomic_write_json(manifest_path, manifest)
                    return {"success": False, "error": manifest["review_error"], "manifest_path": str(manifest_path)}
            else:
                saved_review_job = {}

        if completed_review_reusable:
            return {
                "success": True,
                "reused_cache": True,
                "context_mode": manifest.get("context_mode"),
                "session_id": manifest.get("session_id"),
                "context_version": manifest.get("context_version"),
                "model": manifest.get("review_model"),
                "job_id": manifest.get("review_job_id"),
                "full_translation_path": str(full_translation_path),
                "figure_captions_path": str(captions_translation_path),
                "manifest_path": str(manifest_path),
                "review_path": str(review_path),
                "body_chunks": len(body_records),
                "caption_chunks": len(caption_records),
                "recovery_count": translation_recovery_count + review_recovery_rounds,
                "usage": {},
            }

        active_review_job = (
            saved_review_job
            if saved_review_job.get("state") in {"starting", "running", "outcome_unknown"}
            and saved_review_job.get("input_signature") == review_input_signature
            and not _is_pre_dispatch_blocked_record(saved_review_job)
            else None
        )
        if active_review_job:
            if not active_review_job.get("job_id"):
                raise RuntimeError("Translation Reviewer dispatch is ambiguous: STARTING checkpoint has no job_id.")
            if active_review_job.get("model_id") not in {item["model_id"] for item in reviewer_candidates}:
                raise RuntimeError("In-flight translation Reviewer job is no longer in the authorized model route.")

        pending_review_job = active_review_job
        ordered_reviewers = (
            reviewer_candidates
            if pending_review_job is not None
            else _order_available_candidates(
                _apply_model_success_preference(
                    project_root,
                    reviewer_candidates,
                    role="reviewer",
                    task_scope="pdf_translation_review",
                    active_job=pending_review_job,
                )
            )
        )
        round_fail_report = ""
        round_had_verdict_fail = False
        evidence_correction_blocked = False
        evidence_correction_meta: dict[str, Any] | None = None
        for attempt_index, candidate in enumerate(ordered_reviewers, 1):
            model_id = candidate["model_id"]
            resuming_review_job = bool(pending_review_job and pending_review_job.get("model_id") == model_id)
            if pending_review_job and not resuming_review_job:
                continue
            if not resuming_review_job:
                blocked, rem_s, _ = _is_model_temporarily_unavailable(model_id)
                if blocked and rem_s > 65.0 and any(
                    not _is_model_temporarily_unavailable(c["model_id"])[0]
                    for c in ordered_reviewers
                ):
                    continue
            attempt_started = time.monotonic()
            job_id = pending_review_job.get("job_id") if resuming_review_job else None
            if resuming_review_job and pending_review_job and pending_review_job.get("result_path"):
                attempt_review_path = Path(str(pending_review_job["result_path"]))
            elif resuming_review_job:
                attempt_review_path = review_path
            else:
                attempt_review_path = _make_reviewer_attempt_result_path(
                    review_path,
                    f"r{review_round + 1}_a{attempt_index}_{str(model_id or 'model')[:40]}",
                )
            if not resuming_review_job:
                review_path.unlink(missing_ok=True)
                attempt_review_path.unlink(missing_ok=True)
            try:
                if not resuming_review_job:
                    _atomic_write_json(review_job_path, {
                        "state": "starting", "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "result_path": str(attempt_review_path),
                        "model_id": model_id, "started_at": datetime.now().astimezone().isoformat(),
                    })
                    candidate = _refresh_candidate_for_dispatch(project_root, "reviewer", candidate)
                    model_id = candidate["model_id"]
                    _throttle_worker_dispatch(payload_chars=len(review_prompt), model_id=model_id, role="reviewer")
                    review_scope = _sha256_bytes(str(translation_dir.resolve()).encode("utf-8"))[:8]
                    print(f"  [翻译审核] 正在启动翻译质量审核 Worker (第 {review_round + 1} 轮, 模型={model_id})...")
                    start_result = core.CLIENT.start_worker(
                        raw_root=project_root,
                        role="reviewer",
                        task=review_prompt,
                        model_id=model_id,
                        worker_slot=f"paper_translation_review_{review_scope}_r{review_round}_{review_input_signature[:8]}",
                        session_strategy="new",
                        allow_over_limit=allow_over_limit,
                        result_path=str(attempt_review_path),
                        input_signature=review_input_signature,
                        authorization_context=candidate.get("authorization_context"),
                    )
                    job_id = start_result.get("job_id")
                    review_session_id = start_result.get("session_id") or start_result.get("sessionId")
                    if not job_id:
                        last_error = str(start_result)
                        _atomic_write_json(review_job_path, {
                            "state": "outcome_unknown", "input_signature": review_input_signature,
                            "shard_sha256": review_shard_sha256,
                            "model_id": model_id, "error": last_error,
                        })
                        _record_model_attempt(
                            project_root, "reviewer", model_id, None, "start_outcome_unknown",
                            attempt_started, catalog_source, candidate,
                        )
                        raise RuntimeError(
                            "Translation Reviewer start returned no job_id; inspect the saved local CLI job record before any retry."
                        )
                    _atomic_write_json(review_job_path, {
                        "state": "running", "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "result_path": str(attempt_review_path),
                        "model_id": model_id, "job_id": job_id,
                        "session_id": review_session_id,
                        "started_at": datetime.now().astimezone().isoformat(),
                    })
                else:
                    review_session_id = active_review_job.get("session_id")
                    print(f"[Research Engine] Resuming translation Reviewer job {job_id}.")

                deadline = time.monotonic() + timeout_seconds
                state = None
                terminal = {}
                retry_delay = 1.0
                watchdog = _WorkerActivityTracker(
                    project_root=project_root,
                    job_id=job_id,
                    artifact_path=attempt_review_path,
                    max_wall_seconds=max(float(timeout_seconds), 60.0),
                )
                stalled_reason: str | None = None
                cancelled_for_fallback = False
                while time.monotonic() < deadline:
                    try:
                        wait_result = core.CLIENT.wait_result(
                            job_id=job_id,
                            raw_root=project_root,
                            timeout_seconds=min(max(1, int(deadline - time.monotonic())), 45),
                            poll_interval=5.0,
                        )
                        state = wait_result.get("state") or wait_result.get("terminal_state")
                        review_session_id = wait_result.get("session_id") or wait_result.get("sessionId") or review_session_id
                        retry_delay = 1.0
                    except Exception as exc:
                        state = f"OUTCOME_UNKNOWN: {type(exc).__name__}: {str(exc)[:240]}"
                        time.sleep(min(retry_delay, max(0.0, deadline - time.monotonic())))
                        retry_delay = min(10.0, retry_delay * 2.0)
                        continue
                    if state in ("completed", "failed", "interrupted"):
                        for result_attempt in range(3):
                            try:
                                terminal = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                                break
                            except Exception:
                                if result_attempt == 2:
                                    terminal = {}
                                else:
                                    time.sleep(1.0 * (result_attempt + 1))
                        state = terminal.get("state") or terminal.get("terminal_state") or state
                        break
                    if state == "outcome_unknown":
                        break
                    stall_hit = watchdog.check_stall()
                    if stall_hit and attempt_index < len(ordered_reviewers):
                        stalled_reason = stall_hit
                        cancelled_for_fallback = _cancel_stalled_worker(project_root, job_id, stall_hit)
                        if cancelled_for_fallback:
                            state = "interrupted"
                        break

                if attempt_review_path.is_file():
                    report_text = attempt_review_path.read_text(encoding="utf-8", errors="replace")
                elif review_path.is_file():
                    report_text = review_path.read_text(encoding="utf-8", errors="replace")
                else:
                    report_text = ""
                if not report_text.strip():
                    report_text = str(terminal.get("final_text") or terminal.get("output") or "")
                usage = terminal.get("usage_so_far", terminal.get("usage", {}))
                _reconcile_worker_usage(model_id, usage)

                if state not in ("completed", "failed", "interrupted") and attempt_index < len(ordered_reviewers):
                    stalled_reason = stalled_reason or f"REVIEWER_WALL_TIMEOUT ({int(timeout_seconds)}s)"
                    cancelled_for_fallback = _cancel_stalled_worker(project_root, job_id, stalled_reason)
                    if cancelled_for_fallback:
                        state = "interrupted"

                if cancelled_for_fallback:
                    pending_review_job = None
                    _note_worker_rate_limit(
                        stalled_reason or "EMPTY_OUTPUT",
                        model_id=model_id,
                        reason_code="EMPTY_OUTPUT",
                    )
                    _atomic_write_json(review_job_path, {
                        "state": "interrupted",
                        "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "model_id": model_id,
                        "job_id": job_id,
                        "error": stalled_reason or "reviewer_timeout_fallback",
                    })
                    _record_model_attempt(
                        project_root, "reviewer", model_id, job_id, "translation_review_timeout_fallback",
                        attempt_started, catalog_source, candidate, usage,
                    )
                    last_error = stalled_reason or f"Reviewer timed out on {model_id}; switched to next model."
                    print(f"  [翻译审核恢复] 模型 {model_id} 超时/卡滞（{last_error}），已终止并切换下一个审核模型...")
                    continue

                if state not in ("completed", "failed", "interrupted"):
                    _atomic_write_json(review_job_path, {
                        "state": "outcome_unknown", "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "model_id": model_id, "job_id": job_id,
                    })
                    raise RuntimeError(
                        f"Translation Reviewer job {job_id} is not terminal; a later run must resume this exact job."
                    )

                val_res = _validate_reviewer_report(report_text) if state == "completed" else {
                    "status": "INVALID", "verdict": None, "issues": [], "errors": [f"Worker state={state}"]
                }
                if state == "completed" and val_res["status"] == "INVALID":
                    raw_invalid_path = translation_dir / f"translation_review_invalid_r{review_round + 1}_a{attempt_index}.md"
                    fmt_err_path = translation_dir / f"translation_review_format_error_r{review_round + 1}_a{attempt_index}.json"
                    _atomic_write_text(raw_invalid_path, report_text)
                    _atomic_write_json(fmt_err_path, {
                        "round": review_round + 1,
                        "attempt": attempt_index,
                        "model_id": model_id,
                        "job_id": job_id,
                        "errors": val_res["errors"],
                        "raw_path": str(raw_invalid_path),
                    })
                    print(
                        f"  [翻译审核格式异常] 模型 {model_id} 输出未通过固定格式校验 ({val_res['errors'][:2]})，"
                        f"已保存原始输出至 {raw_invalid_path.name}，请求按固定格式重新输出..."
                    )
                    reformatted_text, reval_res, _ = _request_reviewer_format_reoutput(
                        project_root=project_root,
                        model_id=model_id,
                        review_session_id=review_session_id,
                        raw_report=report_text,
                        parse_errors=val_res["errors"],
                        review_path=review_path,
                        review_round=review_round,
                        attempt_index=attempt_index,
                        timeout_seconds=timeout_seconds,
                        candidate=candidate,
                        catalog_source=catalog_source,
                    )
                    if reval_res["status"] != "INVALID":
                        report_text = reformatted_text
                        _atomic_write_text(review_path, report_text)
                        val_res = reval_res
                    else:
                        re_invalid_path = translation_dir / f"translation_review_reformat_invalid_r{review_round + 1}_a{attempt_index}.md"
                        _atomic_write_text(re_invalid_path, reformatted_text)
                        val_res = reval_res

                if state == "completed" and val_res["status"] == "VALID_FAIL":
                    _initial_evidence = _validate_reviewer_issue_evidence(
                        val_res["issues"],
                        translation_dir=translation_dir,
                        body_records=body_records,
                        caption_records=caption_records,
                    )
                    _current_shard_hashes = {
                        p.name: _sha256_bytes(p.read_bytes())
                        for key in ("src_body", "zh_body", "src_captions", "zh_captions")
                        for p in shards.get(key, [])
                    }
                    if _current_shard_hashes != review_shard_sha256:
                        evidence_correction_blocked = True
                        last_error = "Reviewer shard snapshot changed while the review job was running; evidence correction is unsafe."
                        evidence_correction_meta = {
                            "status": "SHARD_SNAPSHOT_CHANGED",
                            "expected_sha256": review_shard_sha256,
                            "observed_sha256": _current_shard_hashes,
                        }
                    elif _initial_evidence["invalid_issues"]:
                        _original_report_sha = _sha256_bytes(report_text.encode("utf-8"))
                        _raw_review_path = translation_dir / f"translation_review_raw_r{review_round + 1}.md"
                        _atomic_write_text(_raw_review_path, report_text)
                        _correction = _correct_reviewer_issue_evidence(
                            project_root=project_root,
                            translation_dir=translation_dir,
                            source_path=source_path,
                            issues=val_res["issues"],
                            initial_validation=_initial_evidence,
                            body_records=body_records,
                            caption_records=caption_records,
                            model_id=model_id,
                            review_session_id=review_session_id,
                            review_round=review_round,
                            timeout_seconds=timeout_seconds,
                            candidate=candidate,
                            catalog_source=catalog_source,
                        )
                        if _correction.get("success"):
                            report_text = _correction["report"]
                            _atomic_write_text(review_path, report_text)
                            val_res = _validate_reviewer_report(report_text)
                            evidence_correction_meta = {
                                "status": "VALIDATED",
                                "original_report_sha256": _original_report_sha,
                                "correction_job_ids": _correction.get("correction_job_ids", []),
                                "correction_response_sha256": _correction.get("correction_response_sha256", []),
                                "withdrawn_issue_ids": _correction.get("withdrawn_issue_ids", []),
                                "raw_report_path": str(_raw_review_path),
                            }
                        else:
                            evidence_correction_blocked = True
                            last_error = str(_correction.get("error") or "Reviewer evidence correction failed.")
                            evidence_correction_meta = {
                                "status": "INVALID_AFTER_TWO_ATTEMPTS",
                                "original_report_sha256": _original_report_sha,
                                "correction_job_ids": _correction.get("correction_job_ids", []),
                                "correction_response_sha256": _correction.get("correction_response_sha256", []),
                                "withdrawn_issue_ids": _correction.get("withdrawn_issue_ids", []),
                                "raw_report_path": str(_raw_review_path),
                                "error": last_error,
                            }
                    if evidence_correction_blocked:
                        _atomic_write_json(review_job_path, {
                            "state": "completed",
                            "input_signature": review_input_signature,
                            "shard_sha256": review_shard_sha256,
                            "review_round": review_round,
                            "translation_dir": str(translation_dir.resolve()),
                            "report_sha256": _sha256_bytes(report_text.encode("utf-8")),
                            "original_report_sha256": evidence_correction_meta.get("original_report_sha256") if evidence_correction_meta else None,
                            "evidence_correction": evidence_correction_meta,
                            "model_id": model_id,
                            "job_id": job_id,
                        })
                        break

                if state == "completed" and val_res["status"] == "VALID_PASS":
                    if report_text:
                        _atomic_write_text(review_path, report_text)
                    _atomic_write_json(review_job_path, {
                        "state": "completed", "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "review_round": review_round,
                        "translation_dir": str(translation_dir.resolve()),
                        "report_sha256": _sha256_bytes(report_text.encode("utf-8")),
                        "evidence_correction": evidence_correction_meta,
                        "model_id": model_id, "job_id": job_id,
                        "session_id": review_session_id,
                        "output_sha256": _sha256_bytes(review_path.read_bytes()) if review_path.is_file() else _sha256_bytes(report_text.encode("utf-8")),
                    })
                    _record_model_attempt(
                        project_root, "reviewer", model_id, job_id, "translation_pass",
                        attempt_started, catalog_source, candidate, usage,
                    )
                    manifest["review_status"] = "PASS"
                    if evidence_correction_meta:
                        manifest["review_evidence_correction"] = evidence_correction_meta
                    manifest["review_model"] = model_id
                    manifest["review_job_id"] = job_id
                    manifest["review_input_signature"] = review_input_signature
                    manifest["review_round"] = review_round
                    manifest["review_shard_sha256"] = review_shard_sha256
                    manifest["review_report_sha256"] = _sha256_bytes(review_path.read_bytes())
                    manifest["review_text_sha256"] = _sha256_bytes(report_text.encode("utf-8"))
                    manifest["review_path"] = str(review_path)
                    manifest["status"] = "complete"
                    manifest["complete"] = True
                    _atomic_write_json(manifest_path, manifest)
                    _remember_verified_model_success(
                        project_root,
                        role="reviewer",
                        task_scope="pdf_translation_review",
                        candidate=candidate,
                        verification_category="reviewer_translation_report_validation",
                    )
                    return {
                        "success": True,
                        "context_mode": manifest.get("context_mode"),
                        "session_id": manifest.get("session_id"),
                        "context_version": manifest.get("context_version"),
                        "model": model_id,
                        "job_id": job_id,
                        "full_translation_path": str(full_translation_path),
                        "figure_captions_path": str(captions_translation_path),
                        "manifest_path": str(manifest_path),
                        "review_path": str(review_path),
                        "body_chunks": len(body_records),
                        "caption_chunks": len(caption_records),
                        "recovery_count": translation_recovery_count + review_recovery_rounds + max(0, attempt_index - 1),
                        "usage": usage,
                    }

                if report_text:
                    _atomic_write_text(review_path, report_text)
                _atomic_write_json(review_job_path, {
                    "state": "completed" if state == "completed" else "failed",
                    "input_signature": review_input_signature,
                    "shard_sha256": review_shard_sha256,
                    "review_round": review_round,
                    "translation_dir": str(translation_dir.resolve()),
                    "report_sha256": _sha256_bytes(report_text.encode("utf-8")) if report_text else None,
                    "evidence_correction": evidence_correction_meta,
                    "model_id": model_id, "job_id": job_id,
                    "output_sha256": _sha256_bytes(review_path.read_bytes()) if review_path.is_file() else None,
                })
                _note_worker_rate_limit(terminal.get("error"), model_id=model_id)
                pending_review_job = None
                if state == "completed" and val_res["status"] == "VALID_FAIL":
                    last_error = f"Reviewer state={state}; verdict=FAIL; issues={len(val_res['issues'])}"
                    _record_model_attempt(
                        project_root, "reviewer", model_id, job_id, "translation_review_failed",
                        attempt_started, catalog_source, candidate, usage,
                    )
                    round_fail_report = report_text
                    round_had_verdict_fail = True
                    manifest["review_status"] = "FAIL"
                    manifest["review_model"] = model_id
                    manifest["review_job_id"] = job_id
                    manifest["review_input_signature"] = review_input_signature
                    manifest["review_round"] = review_round
                    manifest["review_shard_sha256"] = review_shard_sha256
                    manifest["review_report_sha256"] = _sha256_bytes(review_path.read_bytes()) if review_path.is_file() else None
                    manifest["review_text_sha256"] = _sha256_bytes(report_text.encode("utf-8"))
                    manifest["review_path"] = str(review_path)
                    manifest["status"] = "in_progress"
                    manifest["complete"] = False
                    _atomic_write_json(manifest_path, manifest)
                    if _is_truncation_review_failure(report_text) and attempt_index < len(ordered_reviewers):
                        print(f"  [翻译审核恢复] 模型 {model_id} 发生读取截断，切换下一个已授权审核模型重审...")
                        continue
                    break
                last_error = (
                    f"Reviewer format/execution error (state={state}): "
                    + "; ".join(val_res.get("errors") or ["unknown"])
                )
                _record_model_attempt(
                    project_root, "reviewer", model_id, job_id, "translation_review_format_invalid",
                    attempt_started, catalog_source, candidate, usage,
                )
            except _ModelNotAuthorizedError as exc:
                last_error = str(exc)
                _atomic_write_json(review_job_path, {
                    "state": "rejected_pre_submission",
                    "input_signature": review_input_signature,
                    "shard_sha256": review_shard_sha256,
                    "model_id": model_id, "job_id": None,
                    "pre_submission_code": exc.code,
                    "job_created": False, "subprocess_started": False,
                    "error": last_error,
                })
                _record_model_attempt(
                    project_root, "reviewer", model_id, None,
                    "model_not_authorized_pre_submission",
                    attempt_started, catalog_source, candidate,
                )
                continue
            except Exception as exc:
                last_error = str(exc)
                if job_id:
                    _atomic_write_json(review_job_path, {
                        "state": "outcome_unknown", "input_signature": review_input_signature,
                        "shard_sha256": review_shard_sha256,
                        "model_id": model_id, "job_id": job_id, "error": last_error,
                    })
                    _record_model_attempt(
                        project_root, "reviewer", model_id, job_id, "translation_review_exception",
                        attempt_started, catalog_source, candidate,
                    )
                    raise RuntimeError(
                        f"Translation Reviewer job {job_id} may still be active; preserve it and resume/reconcile the same job."
                    ) from exc
                no_worker_dispatched = (
                    getattr(exc, "job_created", None) is False
                    or _is_pre_dispatch_blocked_error(last_error)
                )
                _atomic_write_json(review_job_path, {
                    "state": "pre_dispatch_blocked" if no_worker_dispatched else "outcome_unknown",
                    "input_signature": review_input_signature,
                    "shard_sha256": review_shard_sha256,
                    "model_id": model_id,
                    "job_created": False if no_worker_dispatched else None,
                    "error": last_error,
                })
                _record_model_attempt(
                    project_root, "reviewer", model_id, None,
                    "translation_review_pre_dispatch_blocked" if no_worker_dispatched else "translation_review_start_outcome_unknown",
                    attempt_started, catalog_source, candidate,
                )
                raise RuntimeError(
                    "Translation Reviewer dispatch raised before returning a job_id; inspect the saved local CLI job record before any retry."
                ) from exc

        if evidence_correction_blocked:
            manifest["review_status"] = "EVIDENCE_INVALID"
            manifest["status"] = "failed"
            manifest["complete"] = False
            manifest["review_error"] = last_error
            manifest["review_evidence_correction"] = evidence_correction_meta
            _atomic_write_json(manifest_path, manifest)
            return {"success": False, "error": last_error, "manifest_path": str(manifest_path)}

        if round_had_verdict_fail and review_round > max_review_repair_rounds:
            last_error = (
                "Translation Reviewer still returned FAIL after the final repair; "
                "the repaired caption/body assets remain unapproved."
            )
            break

        def _finalize_with_historical_fail_proof(
            *,
            review_job_data: dict[str, Any],
            review_shard_archive: Any,
            repaired_count: int,
            deleted_count: int,
            retained_count: int,
            round_label: str,
        ) -> dict[str, Any]:
            nonlocal review_recovery_rounds
            manifest["body_chunks"] = body_records
            manifest["caption_chunks"] = caption_records
            manifest["full_translation_sha256"] = _sha256_bytes(full_translation_path.read_bytes())
            manifest["figure_captions_sha256"] = _sha256_bytes(captions_translation_path.read_bytes())
            manifest["review_status"] = "FAIL"
            manifest["review_model"] = review_job_data.get("model_id")
            manifest["review_job_id"] = review_job_data.get("job_id")
            manifest["review_input_signature"] = review_job_data.get("input_signature")
            manifest["review_round"] = review_round
            manifest["review_shard_sha256"] = review_job_data.get("shard_sha256")
            manifest["review_report_sha256"] = review_job_data.get("output_sha256")
            manifest["review_text_sha256"] = review_job_data.get("report_sha256")
            manifest["review_path"] = str(review_path)
            review_recovery_rounds += 1
            manifest["recovery_count"] = translation_recovery_count + review_recovery_rounds
            manifest["finalization_status"] = _TRANSLATION_FINALIZATION_STATUS
            manifest["repair_rounds_completed"] = 3
            manifest["post_repair_reviewer_run"] = False
            manifest["draft_delivery_eligible"] = True
            manifest["status"] = "finalized_after_repairs"
            manifest["complete"] = True
            manifest.pop("review_reaudit_required", None)
            manifest["finalization_proof"] = {
                "schema_version": 1,
                "status": _TRANSLATION_FINALIZATION_STATUS,
                "repair_rounds_completed": 3,
                "post_repair_reviewer_run": False,
                "draft_delivery_eligible": True,
                "source_sha256": source_sha,
                "caption_source_sha256": caption_source_sha,
                "full_translation_sha256": manifest["full_translation_sha256"],
                "figure_captions_sha256": manifest["figure_captions_sha256"],
                "body_chunk_receipts_sha256": _translation_chunk_receipt_sha256(body_records),
                "caption_chunk_receipts_sha256": _translation_chunk_receipt_sha256(caption_records),
                "review": {
                    "verdict": "FAIL",
                    "job_id": review_job_data.get("job_id"),
                    "model_id": review_job_data.get("model_id"),
                    "input_signature": review_job_data.get("input_signature"),
                    "review_round": review_job_data.get("review_round"),
                    "report_sha256": review_job_data.get("output_sha256"),
                    "report_text_sha256": review_job_data.get("report_sha256"),
                    "shard_sha256": review_job_data.get("shard_sha256"),
                    "shard_archive": review_shard_archive,
                },
            }
            _atomic_write_json(manifest_path, manifest)
            final_ok, final_error = _verify_translation_finalization(
                manifest=manifest,
                translation_dir=translation_dir,
                source_text=source_text,
                captions_source=captions_source,
                figure_caption_inputs=figure_caption_inputs,
                full_translation_path=full_translation_path,
                captions_translation_path=captions_translation_path,
                review_path=review_path,
                review_job_path=review_job_path,
            )
            if not final_ok:
                manifest["status"] = "failed"
                manifest["complete"] = False
                manifest["draft_delivery_eligible"] = False
                manifest["finalization_error"] = final_error
                manifest.pop("finalization_status", None)
                manifest.pop("finalization_proof", None)
                _atomic_write_json(manifest_path, manifest)
                return {
                    "success": False,
                    "status": "FINALIZATION_PROOF_INVALID",
                    "error": final_error,
                    "manifest_path": str(manifest_path),
                }
            print(
                f"  [{round_label}] 已执行替换={repaired_count} 句、"
                f"删除={deleted_count} 句、保留={retained_count} 句；"
                "保留历史 Reviewer FAIL，凭最终哈希与分块凭据进入草稿流程。"
            )
            return {
                "success": True,
                "finalized_after_repairs": True,
                "finalization_status": _TRANSLATION_FINALIZATION_STATUS,
                "context_mode": manifest.get("context_mode"),
                "session_id": manifest.get("session_id"),
                "context_version": manifest.get("context_version"),
                "model": review_job_data.get("model_id"),
                "job_id": review_job_data.get("job_id"),
                "full_translation_path": str(full_translation_path),
                "figure_captions_path": str(captions_translation_path),
                "manifest_path": str(manifest_path),
                "review_path": str(review_path),
                "body_chunks": len(body_records),
                "caption_chunks": len(caption_records),
                "recovery_count": translation_recovery_count + review_recovery_rounds,
                "usage": {},
            }

        if round_had_verdict_fail and review_round >= max_review_repair_rounds:
            # The third Reviewer FAIL authorizes one final bounded repair. Archive its
            # exact input shards and hand off only under a distinct, verified finalization state.
            try:
                review_shard_archive = _archive_translation_review_shards(
                    translation_dir, review_shard_sha256, review_round
                )
            except Exception as exc:
                last_error = f"Cannot preserve the third-round Reviewer input snapshot: {exc}"
                manifest["status"] = "failed"
                manifest["complete"] = False
                manifest["review_status"] = "FAIL"
                manifest["review_error"] = last_error
                _atomic_write_json(manifest_path, manifest)
                return {"success": False, "error": last_error, "manifest_path": str(manifest_path)}
            _r3_issues = _parse_reviewer_sentence_issues(round_fail_report)
            if not _r3_issues:
                last_error = "Round 3 Reviewer FAIL has no executable sentence-repair issues; refusing to finalize."
                manifest["status"] = "failed"
                manifest["complete"] = False
                manifest["review_status"] = "FAIL"
                manifest["review_error"] = last_error
                _atomic_write_json(manifest_path, manifest)
                return {"success": False, "error": last_error, "manifest_path": str(manifest_path)}
            review_job_data = json.loads(review_job_path.read_text(encoding="utf-8"))
            if _r3_issues:
                _r3_res = _apply_sentence_level_review_repairs(
                    project_root=project_root,
                    translation_dir=translation_dir,
                    issues=_r3_issues,
                    body_records=body_records,
                    translator_candidates=translator_candidates,
                    catalog_source=catalog_source,
                    allow_over_limit=allow_over_limit,
                    timeout_seconds=timeout_seconds,
                    allow_clear_error_worker=True,
                    paper_context=paper_context,
                    context_translation_enabled=context_translation_enabled,
                    caption_records=caption_records,
                    review_report=round_fail_report,
                    expected_review_signature=review_input_signature,
                    expected_review_round=review_round,
                    allow_retain_on_repair_failure=True,
                )
                if _r3_res["modified_chunks"]:
                    if _r3_res.get("modified_body_chunks"):
                        _rebuilt_parts = [
                            Path(str(_r.get("output_path") or "")).read_text(encoding="utf-8", errors="replace").strip()
                            for _r in body_records
                            if Path(str(_r.get("output_path") or "")).is_file()
                        ]
                        translated_body = "\n\n".join(p for p in _rebuilt_parts if p).strip() + "\n"
                        _atomic_write_text(full_translation_path, translated_body)
                        manifest["body_chunks"] = body_records
                        manifest["full_translation_sha256"] = _sha256_bytes(full_translation_path.read_bytes())
                    if _r3_res.get("modified_caption_chunks"):
                        translated_captions, caption_identity_map = _build_identity_bound_figure_caption_asset(
                            captions_source, figure_caption_inputs, caption_records
                        )
                        _atomic_write_text(captions_translation_path, translated_captions)
                        manifest["caption_chunks"] = caption_records
                        manifest["figure_caption_identity_map"] = caption_identity_map
                        manifest["figure_captions_sha256"] = _sha256_bytes(captions_translation_path.read_bytes())
                    _build_translation_review_shards(
                        translation_dir,
                        source_text,
                        translated_body,
                        captions_source,
                        translated_captions,
                    )
                if context_translation_enabled and paper_context is not None:
                    _b_chunks = _split_translation_chunks(source_text)
                    _c_chunks, _c_chunk_owners = _split_figure_caption_inputs(figure_caption_inputs)
                    paper_context, _, _ = apply_reviewer_term_updates(
                        translation_dir,
                        paper_context,
                        round_fail_report,
                        body_chunks=_b_chunks,
                        body_records=body_records,
                        caption_chunks=_c_chunks,
                        caption_records=caption_records,
                    )
                _r3_deleted = [
                    iss["current_zh"]
                    for iss in _r3_issues
                    if iss.get("action") in {"DELETE", "UNCERTAIN_DELETE"} and iss not in _r3_res["unlocated_issues"]
                ]
                if _r3_deleted:
                    manifest["uncertain_sentences_deleted"] = _r3_deleted
                manifest["round3_repair_summary"] = {
                    "repaired_count": _r3_res["repaired_count"],
                    "deleted_count": _r3_res["deleted_count"],
                    "retained_count": _r3_res.get("retained_count", 0),
                    "unlocated_count": len(_r3_res["unlocated_issues"]),
                    "failed_count": len(_r3_res["failed_issues"]),
                }
                repair_count = int(_r3_res.get("repaired_count") or 0) + int(_r3_res.get("deleted_count") or 0)
                retained_count = int(_r3_res.get("retained_count") or 0)
                if not _r3_res["failed_issues"] and review_round == 2:
                    return _finalize_with_historical_fail_proof(
                        review_job_data=review_job_data,
                        review_shard_archive=review_shard_archive,
                        repaired_count=int(_r3_res.get("repaired_count") or 0),
                        deleted_count=int(_r3_res.get("deleted_count") or 0),
                        retained_count=retained_count,
                        round_label="三轮修复定稿",
                    )
                last_error = (
                    f"Round 3 repair incomplete: unlocated={len(_r3_res['unlocated_issues'])}, "
                    f"failed={len(_r3_res['failed_issues'])}, modified_chunks={len(_r3_res.get('modified_chunks') or [])}, "
                    f"repaired_or_deleted={repair_count}"
                )
                _atomic_write_json(manifest_path, manifest)
            break

        if not round_had_verdict_fail or review_round >= max_review_repair_rounds:
            break

        # Closed-loop recovery for Reviewer FAIL:
        # 1) Prefer deterministic sentence-level location + single-sentence Repair Worker + UNCERTAIN_DELETE.
        # 2) Fall back to chunk-level targeted repair only for unlocated body issues or caption targets.
        _sentence_issues = _parse_reviewer_sentence_issues(round_fail_report)
        _sent_res = None
        if _sentence_issues:
            _sent_res = _apply_sentence_level_review_repairs(
                project_root=project_root,
                translation_dir=translation_dir,
                issues=_sentence_issues,
                body_records=body_records,
                translator_candidates=translator_candidates,
                catalog_source=catalog_source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=timeout_seconds,
                allow_clear_error_worker=True,
                paper_context=paper_context,
                context_translation_enabled=context_translation_enabled,
                caption_records=caption_records,
                review_report=round_fail_report,
                expected_review_signature=review_input_signature,
                expected_review_round=review_round,
                allow_retain_on_repair_failure=True,
            )
            print(
                f"  [逐句修复] 第 {review_round + 1} 轮: 替换={_sent_res['repaired_count']} 句, "
                f"删除不确定句={_sent_res['deleted_count']} 句, "
                f"未定位={len(_sent_res['unlocated_issues'])} 条, "
                f"修改分块={_sent_res['modified_chunks']}"
            )
            if _sent_res["modified_chunks"]:
                if _sent_res.get("modified_body_chunks"):
                    _rebuilt_parts = [
                        Path(str(_r.get("output_path") or "")).read_text(encoding="utf-8", errors="replace").strip()
                        for _r in body_records
                        if Path(str(_r.get("output_path") or "")).is_file()
                    ]
                    translated_body = "\n\n".join(p for p in _rebuilt_parts if p).strip() + "\n"
                    _atomic_write_text(full_translation_path, translated_body)
                    manifest["body_chunks"] = body_records
                    manifest["full_translation_sha256"] = _sha256_bytes(translated_body.encode("utf-8"))
                if _sent_res.get("modified_caption_chunks"):
                    translated_captions, caption_identity_map = _build_identity_bound_figure_caption_asset(
                        captions_source, figure_caption_inputs, caption_records
                    )
                    _atomic_write_text(captions_translation_path, translated_captions)
                    manifest["caption_chunks"] = caption_records
                    manifest["figure_caption_identity_map"] = caption_identity_map
                    manifest["figure_captions_sha256"] = _sha256_bytes(captions_translation_path.read_bytes())
                _build_translation_review_shards(
                    translation_dir,
                    source_text,
                    translated_body,
                    captions_source,
                    translated_captions,
                )

        issue_map = _extract_translation_review_issues(
            round_fail_report,
            source_text,
            body_records,
            captions_source,
            caption_records,
            figure_caption_inputs=figure_caption_inputs,
        )
        body_targets = issue_map["body_targets"]
        caption_targets = issue_map["caption_targets"]
        if context_translation_enabled and paper_context is not None:
            _b_chunks = _split_translation_chunks(source_text)
            _c_chunks, _c_chunk_owners = _split_figure_caption_inputs(figure_caption_inputs)
            paper_context, term_body_targets, term_cap_targets = apply_reviewer_term_updates(
                translation_dir,
                paper_context,
                round_fail_report,
                body_chunks=_b_chunks,
                body_records=body_records,
                caption_chunks=_c_chunks,
                caption_records=caption_records,
            )
            for _cid, _msg in term_body_targets.items():
                body_targets[_cid] = (body_targets.get(_cid, "") + "\n" + _msg).strip()
            for _cid, _msg in term_cap_targets.items():
                caption_targets[_cid] = (caption_targets.get(_cid, "") + "\n" + _msg).strip()
        if _sent_res is not None and (_sent_res["repaired_count"] > 0 or _sent_res["deleted_count"] > 0):
            # Only fall back to chunk-level _translate_text_asset for chunks NOT already handled at sentence level
            _handled = set(_sent_res["modified_chunks"])
            body_targets = {k: v for k, v in body_targets.items() if k not in _handled}
            if not body_targets and not caption_targets:
                review_recovery_rounds += 1
                manifest["recovery_count"] = translation_recovery_count + review_recovery_rounds
                _atomic_write_json(manifest_path, manifest)
                prior_round_note = (
                    f"Round {review_round + 1} Reviewer sentence-level issues were repaired/deleted in chunks "
                    f"{_sent_res['modified_chunks']}; re-audit the updated shards."
                )
                continue

        if not body_targets and not caption_targets:
            if _sent_res is not None and (_sent_res["repaired_count"] > 0 or _sent_res["deleted_count"] > 0):
                review_recovery_rounds += 1
                manifest["recovery_count"] = translation_recovery_count + review_recovery_rounds
                _atomic_write_json(manifest_path, manifest)
                continue
            if _is_truncation_review_failure(round_fail_report):
                review_recovery_rounds += 1
                prior_round_note = (
                    "Previous review attempt reported truncated reads. Every shard above is <= 350 lines; "
                    "read every listed shard to EOF."
                )
                print(f"  [翻译审核闭环] 第 {review_round + 1} 轮为读取截断，准备使用分片重启审核...")
                continue
            review_job_data = json.loads(review_job_path.read_text(encoding="utf-8"))
            try:
                review_shard_archive = _archive_translation_review_shards(
                    translation_dir, review_shard_sha256, review_round
                )
            except Exception:
                review_shard_archive = None
            return _finalize_with_historical_fail_proof(
                review_job_data=review_job_data,
                review_shard_archive=review_shard_archive,
                repaired_count=int((_sent_res or {}).get("repaired_count") or 0),
                deleted_count=int((_sent_res or {}).get("deleted_count") or 0),
                retained_count=int((_sent_res or {}).get("retained_count") or 0),
                round_label=f"第{review_round + 1}轮降级定稿",
            )

        review_recovery_rounds += 1
        print(
            f"  [翻译审核闭环] 第 {review_round + 1} 轮发现具体问题，"
            f"定位到正文分块={list(body_targets.keys())} 图注分块={list(caption_targets.keys())}，开始定向修复..."
        )
        try:
            if body_targets:
                translated_body, body_records = _translate_text_asset(
                    project_root=project_root,
                    asset_name="body",
                    source_text=source_text,
                    output_dir=sections_dir,
                    model_candidates=translator_candidates,
                    catalog_source=catalog_source,
                    allow_over_limit=allow_over_limit,
                    timeout_seconds=timeout_seconds,
                    previous_records=body_records,
                    forced_chunk_ids=set(body_targets.keys()),
                    reviewer_feedback=body_targets,
                    context_translation_enabled=context_translation_enabled,
                    translation_dir=translation_dir,
                    paper_context=paper_context,
                    full_paper_source_text=source_text,
                    full_paper_source_sha=source_sha,
                    pdf_path=paper_bundle_path.parent.parent / "paper.pdf",
                )
                _atomic_write_text(full_translation_path, translated_body)
                manifest["body_chunks"] = body_records
                manifest["full_translation_sha256"] = _sha256_bytes(translated_body.encode("utf-8"))
            if caption_targets and captions_source.strip():
                translated_captions, caption_records = _translate_text_asset(
                    project_root=project_root,
                    asset_name="figure_captions",
                    source_text=caption_translation_source,
                    output_dir=captions_dir,
                    model_candidates=translator_candidates,
                    catalog_source=catalog_source,
                    allow_over_limit=allow_over_limit,
                    timeout_seconds=timeout_seconds,
                    previous_records=caption_records,
                    forced_chunk_ids=set(caption_targets.keys()),
                    reviewer_feedback=caption_targets,
                    context_translation_enabled=context_translation_enabled,
                    translation_dir=translation_dir,
                    paper_context=paper_context,
                    full_paper_source_text=source_text,
                    full_paper_source_sha=source_sha,
                    extra_verified_texts=resolved_caption_texts or None,
                    pdf_path=paper_bundle_path.parent.parent / "paper.pdf",
                    one_chunk_per_paragraph=True,
                )
                translated_captions, caption_identity_map = _build_identity_bound_figure_caption_asset(
                    captions_source, figure_caption_inputs, caption_records
                )
                _atomic_write_text(captions_translation_path, translated_captions)
                manifest["caption_chunks"] = caption_records
                manifest["figure_caption_identity_map"] = caption_identity_map
                manifest["figure_captions_sha256"] = _sha256_bytes(captions_translation_path.read_bytes())
        except SourceRecoveryRequiredError as exc:
            manifest["status"] = "SOURCE_RECOVERY_REQUIRED"
            manifest["complete"] = False
            manifest["review_status"] = "BLOCKED"
            manifest["error"] = str(exc)
            manifest["source_recovery_required"] = exc.details
            _atomic_write_json(manifest_path, manifest)
            return {
                "success": False,
                "status": "SOURCE_RECOVERY_REQUIRED",
                "error": str(exc),
                "manifest_path": str(manifest_path),
                "details": exc.details,
            }
        translation_recovery_count = sum(
            int(r.get("recovery_count", 0))
            for r in (body_records + caption_records)
            if isinstance(r, dict)
        )
        manifest["recovery_count"] = translation_recovery_count + review_recovery_rounds
        _atomic_write_json(manifest_path, manifest)
        prior_round_note = (
            f"Round {review_round + 1} Reviewer issues were repaired in chunks "
            f"{list(body_targets.keys()) + list(caption_targets.keys())}; re-audit the updated shards."
        )

    manifest["review_status"] = "FAIL"
    manifest["status"] = "failed"
    manifest["complete"] = False
    manifest["review_error"] = last_error
    manifest["review_recovery_rounds"] = review_recovery_rounds
    _atomic_write_json(manifest_path, manifest)
    return {"success": False, "error": last_error, "manifest_path": str(manifest_path)}


def build_custom_topic_prompt_block(slot_info: dict) -> str:
    """Render custom topic metadata into a non-executable Writer prompt block."""
    if not isinstance(slot_info, dict) or not slot_info.get("is_custom"):
        return ""
    keywords = ", ".join(str(k) for k in (slot_info.get("keywords") or []) if str(k).strip())
    accounts = ", ".join(str(a) for a in (slot_info.get("account_ids") or []) if str(a).strip())
    return (
        "\nCUSTOM TOPIC SPECIFICATION (from weekly_topic_plan.json):\n"
        f"- Topic ID: {slot_info.get('topic_id', '')}\n"
        f"- Topic Name: {slot_info.get('topic_name', '')}\n"
        f"- Target Slot: {slot_info.get('slot', '')}\n"
        f"- Applicable Accounts: {accounts}\n"
        f"- Description: {slot_info.get('description', '')}\n"
        f"- Keywords: {keywords}\n"
        f"- Generation Guidance: {slot_info.get('generation_guidance', '')}\n"
    )


def _extract_slot_source_metadata(slot_info: dict | None) -> dict:
    """Return a non-fabricated source metadata dictionary from slot_info."""
    info = slot_info or {}
    existing = info.get("source_metadata")
    if isinstance(existing, dict) and existing:
        return dict(existing)
    source_backed = bool(info.get("source_backed", False))
    candidate_kind = str(info.get("candidate_kind") or ("source_backed" if source_backed else "taxonomy_direction"))
    source_type = str(info.get("source_type") or ("taxonomy_direction" if not source_backed else ""))
    return {
        "source_backed": source_backed,
        "candidate_kind": candidate_kind,
        "source_type": source_type,
        "source_name": str(info.get("source_name") or ""),
        "source_title": str(info.get("source_title") or ""),
        "source_url": str(info.get("source_url") or ""),
        "doi": str(info.get("doi") or ""),
        "published_at": str(info.get("published_at") or ""),
        "source_id": str(info.get("source_id") or ""),
        "source_summary": str(info.get("source_summary") or ""),
        "source_discovery_status": str(info.get("source_discovery_status") or ""),
        "match_score": int(info.get("source_match_score") or 0),
        "match_terms": list(info.get("source_match_terms") or []),
        "match_status": str(info.get("source_match_status") or ""),
    }


def _collect_anti_reuse_titles(
    slot_info: dict | None,
    *,
    max_related: int = 20,
    max_recent: int = 15,
    max_total: int = 30,
) -> list[str]:
    """Collect explicit rejected titles, topic-related full-history titles (all slots), and recent titles."""
    info = slot_info if isinstance(slot_info, dict) else {}
    seen: set[str] = set()
    explicit_avoid: list[str] = []
    for raw in info.get("dedup_avoid_titles") or []:
        text = str(raw or "").strip()
        if text and text not in seen:
            seen.add(text)
            explicit_avoid.append(text)

    related_titles: list[str] = []
    recent_titles: list[str] = []
    try:
        from scripts.dedup_checker import extract_salient_terms, load_ledger

        recs = load_ledger().get("records", [])
        query_text = " ".join(
            str(info.get(k) or "")
            for k in ("topic_name", "domain_tag", "pillar_name")
        )
        query_terms = extract_salient_terms(query_text) if query_text.strip() else set()
        account_key = str(info.get("account_key") or "").strip()

        for rec in reversed(recs):
            title = str(rec.get("title") or "").strip()
            if not title or title in seen:
                continue
            title_terms = extract_salient_terms(title) if query_terms else set()
            if query_terms and (query_terms & title_terms) and len(related_titles) < max_related:
                seen.add(title)
                related_titles.append(title)
                continue
            if len(recent_titles) < max_recent:
                rec_account = str(rec.get("account") or rec.get("account_key") or "").strip()
                if not account_key or not rec_account or rec_account == account_key:
                    seen.add(title)
                    recent_titles.append(title)
    except Exception:
        pass

    merged = [*explicit_avoid, *related_titles, *recent_titles]
    return merged[:max_total]


def _build_secondary_source_prompt_block(slot_info: dict | None) -> str:
    """Build grounded source context for secondary slots without fabricating missing fields."""
    info = slot_info or {}
    job_postings = info.get("job_postings")
    if isinstance(job_postings, list) and job_postings:
        lines = [
            f"\nVERIFIED LIVE JOB POSTINGS ({len(job_postings)} REAL POSITIONS — STRICT GROUNDING):",
            "- You MUST present ALL provided positions below (1 to N) in clean, structured Chinese.",
            "- STRICTLY FORBIDDEN from inventing fake positions, fake salaries, or altered URLs.",
            "- For EVERY position, you MUST print the EXACT original application URL as visible plain text on its own line: `原始投递链接：<exact_url>` (do NOT hide the URL inside `[点击投递](url)` markdown links, because WeChat strips external hrefs and readers must be able to see and copy/open the raw link).",
            "- Use top column tag `🏷️ 专栏：【职位信息即时汇总】`. Do NOT force LaTeX math formulas in this recruitment digest.",
            "- Group or clearly label 国内 vs 海外 positions, and provide helpful Chinese summaries of each role's research/engineering focus and target candidate profile so total Chinese word count comfortably exceeds 1400 characters.",
            "",
        ]
        for idx, job in enumerate(job_postings, start=1):
            lines.append(
                f"[Job {idx}] [{job.get('region', '海外')} | {job.get('category', '')}] "
                f"Title: {job.get('title', '')}\n"
                f"  Organization: {job.get('organization', '')}\n"
                f"  Location: {job.get('location', '')}\n"
                f"  Published/Updated: {job.get('published_at', '')}\n"
                f"  Source: {job.get('source_name', '')}\n"
                f"  Summary: {job.get('summary', '')}\n"
                f"  Original Application URL: {job.get('url', '')}"
            )
        return "\n".join(lines) + "\n"

    meta = _extract_slot_source_metadata(info)
    if meta.get("source_backed"):
        lines = ["\nVERIFIED SECONDARY SOURCE GROUNDING (use ONLY actual provided facts; do NOT invent metrics, URLs, or DOIs):"]
        if meta.get("source_title"):
            lines.append(f"- Source Title: {meta['source_title']}")
        if meta.get("source_name"):
            lines.append(f"- Source Name: {meta['source_name']}")
        if meta.get("source_type"):
            lines.append(f"- Source Type: {meta['source_type']}")
        if meta.get("source_url"):
            lines.append(f"- Source URL: {meta['source_url']}")
        if meta.get("doi"):
            lines.append(f"- DOI: {meta['doi']}")
        if meta.get("published_at"):
            lines.append(f"- Published At: {meta['published_at']}")
        if meta.get("match_terms"):
            lines.append(f"- Matched Domain Terms: {', '.join(str(t) for t in meta['match_terms'])}")
        if meta.get("source_summary"):
            lines.append(f"- Source Abstract / Summary: {meta['source_summary']}")
        lines.append("- Base the article directly on this source; preserve uncertainty if a field (such as DOI or URL) is absent.")
        return "\n".join(lines) + "\n"
    status = meta.get("source_discovery_status") or "TAXONOMY_DIRECTION_ONLY"
    return (
        "\nSECONDARY SLOT DIRECTIONAL CONTEXT:\n"
        f"- Source Discovery Status: {status} (no matched external article attached).\n"
        "- Author an original analytical/methodology article aligned strictly with the Topic & Domain above; "
        "do NOT fabricate fake paper DOIs, fake URLs, or unverified recent paper attributions.\n"
    )


def run_free_writer_worker(
    project_root: str,
    slot_info: dict,
    output_file: Path,
    preferred_model: str | None = None,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    full_translation_path: Path | None = None,
    translated_captions_path: Path | None = None,
    timeout_seconds: int = 360,
    model_candidates: list[dict] | None = None,
    catalog_source: str = "unknown",
    allow_over_limit: bool = False,
    resume_signature: str | None = None,
    reviewer_feedback_context: dict | None = None,
) -> dict:
    """Dispatch or resume a Writer job using a durable per-slot job record."""
    formal_output_file = Path(output_file)
    if not HAS_OPENCODE:
        return {"success": False, "error": "OpenCode CLI is not available"}
    catalog_load_error = None
    try:
        if model_candidates is None:
            snapshot, policy, routes = _load_runtime_model_routes(project_root)
            model_candidates = routes.get("writer", [])
            catalog_source = snapshot.source
            allow_over_limit = bool(policy.get("allow_over_limit", False))
    except Exception as exc:
        # An already-submitted Job can still be resumed with its saved model/Job ID.
        # Catalogue failure only blocks creating a new Worker.
        catalog_load_error = exc
        model_candidates = []
    candidate_map = {item["model_id"]: item for item in model_candidates}
    job_state_path = output_file.with_name(output_file.name + ".job.json")
    saved_job = {}
    if job_state_path.is_file():
        try:
            saved_job = json.loads(job_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError(f"Unreadable Writer job checkpoint: {job_state_path}")
    if (not reviewer_feedback_context
            and saved_job.get("state") == "completed"
            and saved_job.get("input_signature") == resume_signature
            and output_file.is_file()
            and saved_job.get("output_sha256") == _sha256_bytes(output_file.read_bytes())):
        text_value = output_file.read_text(encoding="utf-8", errors="ignore")
        if count_chinese_chars(text_value) >= (1500 if slot_info.get("slot_type", "header") == "header" else 1000) and "# " in text_value:
            return {
                "success": True, "job_id": saved_job.get("job_id"),
                "model": saved_job.get("model_id"), "terminal_state": "completed",
                "output_file": str(output_file), "usage": {}, "reused_job": True,
            }
    active_job = saved_job if (
        not reviewer_feedback_context
        and saved_job.get("state") in {
            "starting", "running", "outcome_unknown", "artifact_ready_unconfirmed"
        }
    ) else None
    if active_job:
        if active_job.get("input_signature") != resume_signature:
            raise RuntimeError(
                f"Writer slot {slot_info.get('slot')} has an in-flight job for different inputs; "
                "reconcile/cancel that exact job before changing the slot."
            )
        if active_job and not active_job.get("job_id"):
            raise RuntimeError(
                f"Writer slot {slot_info.get('slot')} has a dispatch intent but no job_id; "
                "inspect the saved local OpenCode CLI job record before starting another job."
            )
        active_model_id = str(active_job.get("model_id") or "")
        if active_model_id and active_model_id not in candidate_map:
            # A submitted Job is resumed with its original model/session. This
            # candidate is resume-only and is never eligible for a new start_worker.
            candidate_map[active_model_id] = {
                "model_id": active_model_id,
                "resume_existing_job_only": True,
                "selection_reason": "resume_existing_job",
                "authorization_context": active_job.get("authorization_context"),
                "catalog_snapshot_sha256": active_job.get("catalog_snapshot_sha256"),
                "catalog_fetched_at": active_job.get("catalog_fetched_at"),
                "policy_fingerprint": active_job.get("policy_fingerprint"),
            }
    if not model_candidates and not active_job:
        if catalog_load_error is not None:
            return {"success": False, "error": f"OpenCode model governance failed: {catalog_load_error}"}
        return {"success": False, "error": "No authorized Writer model is available."}

    slot_num = slot_info.get("slot", 1)
    if slot_num == 1 and paper_bundle_path:
        if (
            full_translation_path is None
            or not full_translation_path.is_file()
            or translated_captions_path is None
            or not translated_captions_path.is_file()
        ):
            return {
                "success": False,
                "error": "A QC-passed full translation and figure-caption translation are mandatory for academic deep-read writing.",
            }
    slot_type = slot_info.get("slot_type", "header")
    topic = slot_info.get("topic_name", "")
    raw_micro = slot_info.get("micro_tags") or {}
    micro_tags = {
        "domain": raw_micro.get("domain") or slot_info.get("domain_tag", ""),
        "angle": raw_micro.get("angle") or slot_info.get("angle_tag", ""),
        "headline_syntax": raw_micro.get("headline_syntax") or slot_info.get("headline_syntax", ""),
        "sentiment_archetype": raw_micro.get("sentiment_archetype") or slot_info.get("sentiment_archetype", ""),
    }
    min_chars = 1500 if slot_type == "header" else 1000
    stage2_grounding_block = ""
    if slot_num == 1 and paper_bundle_path and paper_bundle_path.exists():
        bundle = json.loads(paper_bundle_path.read_text(encoding="utf-8"))
        meta = bundle.get("meta", {})
        figs = sorted(bundle.get("figures", []), key=lambda x: int(x["fig_id"]))
        extracted_text_path = paper_bundle_path.parent / "full_text_extracted.md"
        extracted_source_text = (
            extracted_text_path.read_text(encoding="utf-8", errors="replace")
            if extracted_text_path.is_file()
            else ""
        )
        fig_lines = []
        for f in figs:
            fid = int(f["fig_id"])
            cdn_u = (figures_cdn_map or {}).get(fid, f"{{{{FIG{fid}_URL}}}}")
            subs = f.get("subpanels_detected", [])
            en_cap = _resolve_figure_caption(f, extracted_source_text)
            fig_lines.append(
                f"  - 图 {fid} (Allowed subpanels ONLY: {subs})\n"
                f"    CDN URL: {cdn_u}\n"
                f"    Original English Caption (source evidence; use the Reviewer-approved Chinese translation from the separate caption file):\n"
                f"    \"{en_cap}\""
            )
        zh_shard_dir = full_translation_path.parent / "review_shards" if full_translation_path else None
        zh_shards = sorted(zh_shard_dir.glob("zh_body_*.md")) if zh_shard_dir and zh_shard_dir.is_dir() else []
        shard_hint = (
            "Bounded Chinese translation shards (read all shards in order so nothing is truncated):\n"
            + "\n".join(f"  - {p.resolve()}" for p in zh_shards)
            + "\n"
            if zh_shards
            else ""
        )
        paper_title_gt = str(meta.get("title") or "").strip()
        paper_journal_gt = str(meta.get("journal") or "").strip()
        if paper_title_gt:
            topic = f"最新顶刊文献精读：{paper_title_gt}"
            micro_tags["domain"] = f"{paper_journal_gt} 论文精读" if paper_journal_gt else "前沿顶刊论文精读"
            micro_tags["angle"] = ""
        stage2_grounding_block = (
            f"\nMANDATORY STAGE 2 & STAGE 3 GROUND-TRUTH LITERATURE REQUIREMENTS (SLOT 1):\n"
            f"- STRICT SINGLE-PAPER GROUNDING: Your title, digest, and every paragraph MUST strictly reflect ONLY this Source Paper. NEVER import, blend, or fabricate any unrelated research topic, material system, or growth mechanism not present in this paper.\n"
            f"- Source Paper Title: {meta.get('title')}\n"
            f"- Journal & Year: {meta.get('journal')} ({meta.get('year')})\n"
            f"- DOI: {meta.get('doi')}\n"
            f"- Authors: {', '.join(meta.get('authors', []))}\n"
            f"- Institutions: {', '.join(meta.get('institutions', []))}\n"
            f"- MANDATORY METADATA CARD: You MUST include an authentic `**文献信息：**` section near the end of the article containing the exact Source Paper Title, Journal & Year, Authors/Institutions, and exact DOI `{meta.get('doi')}`.\n"
            f"- FIGURE PLACEMENT SLOTS (MANDATORY):\n"
            f"  At the exact position where each figure belongs in the article narrative, emit exactly one standalone marker line with literal form <!-- FIGURE_CAPTION_SLOT: N -->, replacing N with that FIGURE_ID.\n"
            f"  Emit all {len(figs)} markers exactly once, in ascending native PDF order. Do NOT create Markdown image rows, copy captions, translate captions, shorten captions, or add alt text. Python inserts the complete approved translated caption and real CDN URL deterministically.\n"
            f"  Do not move markers to the document footer. Place each marker immediately after the heading/paragraph that discusses that figure. The figure inventory below is context only; do not author captions yourself:\n"
            + "\n".join(fig_lines) + "\n\n"
            f"COMPLETE CHINESE ACADEMIC TRANSLATION (read the whole file using read-only file tools before drafting):\n"
            f"{full_translation_path.resolve() if full_translation_path else '[MISSING TRANSLATION — DO NOT WRITE]'}\n"
            f"{shard_hint}"
            f"COMPLETE CHINESE FIGURE-CAPTION TRANSLATION (use the matching FIGURE_ID and ALLOWED_SUBPANELS entries):\n"
            f"{translated_captions_path.resolve() if translated_captions_path else '[MISSING CAPTION TRANSLATION]'}\n"
            f"The translation package has already passed deterministic checks and Reviewer semantic review. "
            f"Do not substitute a partial source excerpt or re-create missing translation text.\n"
        )

    repair_feedback_block = ""
    if isinstance(reviewer_feedback_context, dict) and reviewer_feedback_context.get("findings"):
        existing_md = str(reviewer_feedback_context.get("existing_markdown") or "")
        repair_feedback_block = (
            "\nMANDATORY TARGETED REVISION FROM LEAD REVIEWER AUDIT (AUDIT_STATUS: FAIL):\n"
            "Fix ONLY the concrete issues listed below while preserving all compliant sections, word count, figures, CDN URLs, and metadata:\n"
            f"{reviewer_feedback_context.get('findings')}\n\n"
            "EXISTING SLOT DRAFT TO REVISE:\n"
            "<<<EXISTING_DRAFT_BEGIN>>>\n"
            f"{existing_md}\n"
            "<<<EXISTING_DRAFT_END>>>\n"
        )

    custom_topic_block = "" if slot_num == 1 else build_custom_topic_prompt_block(slot_info)
    secondary_source_block = _build_secondary_source_prompt_block(slot_info) if slot_num != 1 else ""
    anti_reuse_block = ""
    if slot_num != 1:
        avoid_titles = _collect_anti_reuse_titles(slot_info)
        if avoid_titles:
            anti_reuse_block = (
                "\nANTI-DUPLICATION & FRESHNESS REQUIREMENT (MANDATORY):\n"
                "- Write a genuinely NEW, independent article with a distinct sub-technique, material/software target, case study, and section structure.\n"
                "- Do NOT reuse, paraphrase, or mirror the title, core method/tool, outline, or main examples of ANY of these previously delivered or rejected articles:\n"
                + "\n".join(f"  * {t}" for t in avoid_titles)
                + "\n"
            )
    slot_source_meta = _extract_slot_source_metadata(slot_info) if slot_num != 1 else {}
    if slot_num == 1:
        title_rule = (
            "2. Top-level # Title: Write one fluent, natural Chinese headline grounded strictly in the Source Paper above "
            "(e.g. `康奈尔大学团队最新发表于Nano Letters：氮化钛/蓝宝石界面的三维位错网络重构与原子尺度机制`). "
            "Do NOT output literal square-bracket placeholders like `[团队] [最新] [期刊]：[...]`. "
            "Keep only standard chemical formulas, elements, or acronyms like DFT, XRD, CCSD(T), "
            "and keep length strictly between 24 and 54 characters so it fits WeChat's title limit naturally without truncation."
        )
    elif isinstance(slot_info.get("job_postings"), list) and slot_info.get("job_postings"):
        title_rule = (
            "2. Top-level # Title: MUST directly and unmistakably state that this is a live recruitment/job-opening roundup with application links "
            "(e.g. `【职位速递】最新国内外材料与能源学术界10大热招岗位汇总（附投递链接）` or "
            "`【职位速递】最新新能源与双碳产业界10大热招研发岗汇总（附投递链接）`). "
            "STRICTLY FORBIDDEN from using misleading guide/pitfall words such as `避坑`, `避坑清单`, `指南`, `复盘`, `划重点`, or `干货`. "
            "Keep the title clear, direct Chinese between 18 and 46 characters."
        )
    elif slot_source_meta.get("source_backed"):
        title_rule = (
            "2. Top-level # Title: Use a concise, natural Chinese title grounded strictly in the verified source above "
            "(e.g. `[来源名称]：[纯中文核心进展与解析]`). Do NOT invent research teams, institutions, or journal names not present in the verified source. "
            "Keep the title strictly between 24 and 54 characters in length without truncation."
        )
    else:
        title_rule = (
            "2. Top-level # Title: Use a clean Chinese column/topic title (e.g. `【基金指南】...`, `【方法指南】...`, `【前沿视野】...`, or a direct Chinese topic title). "
            "Because there is NO matched external paper/news source, you are STRICTLY FORBIDDEN from inventing fake team/group attributions "
            "(such as `[...联合团队]`, `[...课题组]`), fake publication statuses (`[最新发布]`), or fake journal/platform tags (`[arXiv]`, `[Patterns]`). "
            "Keep the title 100% natural, complete Chinese between 20 and 54 characters."
        )
    prompt = f"""[ROLE: WRITER] [READ-ONLY FILE REVIEW + FINAL RESPONSE]
ZERO-SHELL / READ-ONLY INVARIANT:
You are strictly PROHIBITED from running shell or terminal commands and from writing, editing, or patching files. Use only read-only file tools to inspect the supplied project context. Author the complete requested article in your final assistant response; the Python Controller will persist it.

You are an authoritative science & technology editor writing for the WeChat Official Account.
Topic: {topic} ({slot_type.upper()})
Planned collection pillar id: {slot_info.get("collection_pillar_id", "literature_manuscript" if slot_num == 1 else "scientific_agents")}
Use this exact collection pillar id in the generated metadata; do not invent or infer a different id.
Domain: {micro_tags.get('domain', '')}
Angle: {micro_tags.get('angle', '')}
Headline Syntax: {micro_tags.get('headline_syntax', '')}
Sentiment: {micro_tags.get('sentiment_archetype', '')}
{custom_topic_block}{secondary_source_block}{anti_reuse_block}{stage2_grounding_block}{repair_feedback_block}
{BIBLIOGRAPHIC_CITATION_POLICY}
Write a comprehensive, professional Chinese WeChat article in Markdown format.
CRITICAL WORD COUNT INVARIANT:
- This is a {slot_type.upper()} article.
- Absolute minimum boundary: strictly >= {min_chars} Chinese characters.
- Required target length: write at least {2200 if slot_type == 'header' else 1350} Chinese characters (主篇建议 2000-3000 字，次篇建议 1350-1800 字). Elaborate thoroughly on theoretical models, mathematical formulas, engineering implementation, and experimental details to ensure word count safely exceeds {min_chars}.
- Total Chinese character count MUST strictly exceed {min_chars} characters (严格字数红线：主篇 >= 1500字，次篇 >= 1000字，绝不得偷工减料或简写).

Collection routing metadata (mandatory, machine-readable, not reader-visible):
- Add exactly one HTML comment near the top: <!-- COLLECTION_PILLAR_ID: <id> -->
- Valid ids: scientific_agents, computational_chemistry, multiscale_simulation, scientific_ml, research_data, literature_manuscript, industrial_rd, or the exact `custom:...` planned collection pillar id above.

Formatting Requirements:
1. Top column tag: `🏷️ 专栏：【文献精读】` (for Slot 1) or `🏷️ 专栏：【科技要闻】`/`🏷️ 专栏：【基金指南】`/`🏷️ 专栏：【计算实战】`/`🏷️ 专栏：【前沿视野】` (for secondary slots).
{title_rule}
3. An engaging blockquote `> ...` introduction / digest summarizing core insights in natural Chinese.
4. Structured sections with natural academic `## ` headers (e.g. `## 1. 科学背景与核心问题`, `## 2. 材料合成与微观形貌表征`, `## 3. 原位表征与反应机理揭示`, `## 4. 总结与展望`). Do NOT leak any internal workflow jargon such as '深度直译' or '原文摘录编译'. Write entirely in natural, authoritative Chinese prose without pasting raw English paragraphs into parentheses.
5. Use standard LaTeX formulas (`$$ ... $$` for centered equations, `$ ... $` for inline math).
6. Authentic Metadata Card (`文献信息：`, `项目信息：`, or `文件信息：`).
7. Clean human by-lines at the bottom: e.g. `撰文：林晨    审核：张斌    编辑：沈青`.

IMPORTANT: Return the complete Markdown article as your final assistant response. Do not summarize it or confirm that it has been saved.
__WORKER_ARTIFACT_INSTRUCTION__
Do not use shell commands or write files."""

    writer_task_scope = (
        "paper_article_authoring"
        if paper_bundle_path is not None or full_translation_path is not None or translated_captions_path is not None
        else "general_article_authoring"
    )
    writer_profile_scope = (
        slot_info.get("account_key")
        if isinstance(slot_info.get("account_key"), str)
        else "default"
    )
    if active_job is not None:
        ordered_candidates = _prioritize_existing_job_for_resume(model_candidates, active_job)
        for item in ordered_candidates:
            if item.get("resume_existing_job_only"):
                candidate_map[item["model_id"]] = item
    else:
        ordered_candidates = _order_available_candidates(
            _apply_model_success_preference(
                project_root,
                model_candidates,
                role="writer",
                task_scope=writer_task_scope,
                profile_scope=writer_profile_scope,
                active_job=active_job,
            )
        )
    cascade_chain = [item["model_id"] for item in ordered_candidates]
    last_error = ""

    pending_job = active_job
    for attempt_idx, model_id in enumerate(cascade_chain, 1):
        resuming_job = bool(pending_job and pending_job.get("model_id") == model_id)
        if pending_job and not resuming_job:
            continue
        if candidate_map.get(model_id, {}).get("resume_existing_job_only") and not resuming_job:
            continue
        if not resuming_job:
            blocked, rem_s, _ = _is_model_temporarily_unavailable(model_id)
            if blocked and rem_s > 0:
                continue
        job_id = pending_job.get("job_id") if resuming_job else None
        attempt_started = time.monotonic()
        candidate = candidate_map[model_id]
        attempt_id = (
            str((active_job or {}).get("attempt_id") or "").strip() or new_attempt_id()
            if resuming_job else new_attempt_id()
        )
        legacy_artifact_path = (
            Path((active_job or {}).get("legacy_artifact_path") or formal_output_file)
            if resuming_job and (
                (active_job or {}).get("legacy_artifact_path")
                or not (active_job or {}).get("attempt_output_path")
            )
            else None
        )
        legacy_resume = legacy_artifact_path is not None
        attempt_output_file = (
            Path((active_job or {}).get("attempt_output_path"))
            if resuming_job and (active_job or {}).get("attempt_output_path")
            else worker_attempt_output_path(formal_output_file, attempt_id)
        )
        attempt_artifact_paths = worker_artifact_paths(attempt_output_file)
        if legacy_resume:
            active_job.update({
                "attempt_id": attempt_id,
                "attempt_output_path": str(attempt_output_file),
                "legacy_artifact_path": str(legacy_artifact_path),
            })
            _atomic_write_json(job_state_path, active_job)
        writer_scope = _sha256_bytes(str(formal_output_file.parent.resolve()).encode("utf-8"))[:8]
        worker_slot = f"writer_slot_{slot_num}_{writer_scope}"
        artifact_instruction = worker_artifact_instruction(
            role="writer", model_id=model_id,
            input_signature=resume_signature or "", final_path=formal_output_file,
            attempt_id=attempt_id,
        )
        task_prompt = prompt.replace("__WORKER_ARTIFACT_INSTRUCTION__", artifact_instruction)
        worker_session_id = active_job.get("session_id") if resuming_job else None
        task_sha256 = active_job.get("task_sha256") if resuming_job else None
        agent_policy_sha256 = active_job.get("agent_policy_sha256") if resuming_job else None
        if resuming_job and not legacy_resume:
            recovered_identity = _load_existing_cli_worker_identity(
                project_root,
                str(job_id),
                role="writer",
                worker_slot=worker_slot,
                model_id=model_id,
                input_signature=resume_signature or "",
                artifact_path=attempt_output_file,
            )
            for key, value in recovered_identity.items():
                if value is None:
                    continue
                current_value = (
                    task_sha256 if key == "task_sha256"
                    else agent_policy_sha256 if key == "agent_policy_sha256"
                    else active_job.get(key)
                )
                if current_value not in (None, "", value):
                    raise RuntimeError(
                        f"Writer checkpoint conflicts with CLI Job {job_id} field {key}."
                    )
                if key == "task_sha256":
                    task_sha256 = value
                elif key == "agent_policy_sha256":
                    agent_policy_sha256 = value
                else:
                    active_job[key] = value
            active_job["task_sha256"] = task_sha256
            active_job["agent_policy_sha256"] = agent_policy_sha256
            _atomic_write_json(job_state_path, active_job)
        try:
            if not resuming_job:
                _atomic_write_json(job_state_path, {
                    "state": "starting", "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num,
                    "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                    "task_sha256": task_sha256,
                    "agent_policy_sha256": agent_policy_sha256,
                    "authorization_context": candidate.get("authorization_context"),
                    "catalog_snapshot_sha256": candidate.get("catalog_snapshot_sha256"),
                    "catalog_fetched_at": candidate.get("catalog_fetched_at"),
                    "policy_fingerprint": candidate.get("policy_fingerprint"),
                    "started_at": datetime.now().astimezone().isoformat(),
                })
                print(f"  [Worker Writer Attempt {attempt_idx}/{len(cascade_chain)}] Trying {candidate.get('pricing_class', 'catalog')} model '{model_id}' for Slot {slot_num}...")
                candidate = _refresh_candidate_for_dispatch(project_root, "writer", candidate)
                _throttle_worker_dispatch(payload_chars=len(task_prompt), model_id=model_id, role="writer")
                start_res = core.CLIENT.start_worker(
                    raw_root=project_root,
                    role="writer",
                    task=task_prompt,
                    model_id=model_id,
                    worker_slot=worker_slot,
                    session_strategy="new",
                    allow_over_limit=allow_over_limit,
                    artifact_path=str(attempt_output_file),
                    input_signature=resume_signature or "",
                    attempt_id=attempt_id,
                    authorization_context=candidate.get("authorization_context"),
                )
                job_id = start_res.get("job_id")
                worker_session_id = start_res.get("session_id") or start_res.get("sessionId")
                task_sha256 = start_res.get("task_sha256")
                agent_policy_sha256 = start_res.get("agent_policy_sha256")
                if not job_id:
                    last_error = str(start_res)
                    _atomic_write_json(job_state_path, {
                        "state": "outcome_unknown", "input_signature": resume_signature,
                        "model_id": model_id, "slot": slot_num, "error": last_error,
                        "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                    })
                    _record_model_attempt(
                        project_root, "writer", model_id, None, "start_outcome_unknown",
                        attempt_started, catalog_source, candidate,
                    )
                    raise RuntimeError(
                        f"Writer start for Slot {slot_num} returned no job_id; inspect the saved local CLI job record before any retry."
                    )
                _atomic_write_json(job_state_path, {
                    "state": "running", "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num, "job_id": job_id,
                    "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                    "task_sha256": task_sha256,
                    "agent_policy_sha256": agent_policy_sha256,
                    "authorization_context": candidate.get("authorization_context"),
                    "catalog_snapshot_sha256": candidate.get("catalog_snapshot_sha256"),
                    "catalog_fetched_at": candidate.get("catalog_fetched_at"),
                    "policy_fingerprint": candidate.get("policy_fingerprint"),
                    "session_id": worker_session_id,
                    "started_at": datetime.now().astimezone().isoformat(),
                })
            else:
                print(f"  [Worker Writer RESUME] Reattaching to existing job {job_id} for Slot {slot_num}.")

            artifact_identity = (
                {}
                if legacy_resume
                else {
                    "attempt_id": attempt_id,
                    "job_id": job_id, "role": "writer", "worker_slot": worker_slot,
                    "model_id": model_id, "input_signature": resume_signature or "",
                    "task_sha256": task_sha256,
                    "agent_policy_sha256": agent_policy_sha256,
                    "catalog_snapshot_sha256": (
                        active_job.get("catalog_snapshot_sha256") if resuming_job
                        else candidate.get("catalog_snapshot_sha256")
                    ),
                    "catalog_fetched_at": (
                        active_job.get("catalog_fetched_at") if resuming_job
                        else candidate.get("catalog_fetched_at")
                    ),
                    "policy_fingerprint": (
                        active_job.get("policy_fingerprint") if resuming_job
                        else candidate.get("policy_fingerprint")
                    ),
                }
            )

            def _consume_writer_artifact(remote_state: str | None, current_session_id: str | None):
                if legacy_resume:
                    return consume_legacy_worker_artifact(
                        legacy_artifact_path,
                        attempt_output_file,
                        role="writer",
                        model_id=model_id,
                        input_signature=resume_signature or "",
                        job_id=job_id,
                        remote_job_state=remote_state,
                        session_id=current_session_id,
                    )
                return consume_worker_artifact(
                    attempt_output_file,
                    role="writer",
                    model_id=model_id,
                    input_signature=resume_signature or "",
                    job_id=job_id,
                    remote_job_state=remote_state,
                    session_id=current_session_id,
                    expected_identity=artifact_identity,
                )

            deadline = time.monotonic() + timeout_seconds
            term_res = {}
            st = None
            artifact_receipt = None
            retry_delay = 1.0
            writer_tracker = _WorkerActivityTracker(
                project_root=project_root,
                job_id=str(job_id),
                artifact_path=attempt_output_file,
                max_wall_seconds=float(os.environ.get("WECHAT_WORKER_MAX_WALL_SECONDS", str(max(int(timeout_seconds or 600), 900))) or 900),
            )
            while time.monotonic() < deadline:
                remaining = max(1, int(deadline - time.monotonic()))
                chunk_wait = min(remaining, 45)
                try:
                    wait_info = core.CLIENT.wait_result(
                        job_id=job_id, raw_root=project_root,
                        timeout_seconds=chunk_wait, poll_interval=5.0,
                    )
                    st = wait_info.get("state") or wait_info.get("terminal_state")
                    worker_session_id = wait_info.get("session_id") or wait_info.get("sessionId") or worker_session_id
                    retry_delay = 1.0
                except Exception as exc:
                    st = f"OUTCOME_UNKNOWN: {type(exc).__name__}: {str(exc)[:240]}"
                    artifact_receipt = _consume_writer_artifact(
                        st, worker_session_id
                    )
                    file_text = attempt_output_file.read_text(encoding="utf-8", errors="ignore") if attempt_output_file.exists() else ""
                    cn_count = count_chinese_chars(file_text)
                    file_ok = attempt_output_file.exists() and cn_count >= min_chars and ("# " in file_text)
                    if artifact_receipt and file_ok:
                        break
                    time.sleep(min(retry_delay, max(0.0, deadline - time.monotonic())))
                    retry_delay = min(10.0, retry_delay * 2.0)
                    continue

                artifact_receipt = _consume_writer_artifact(
                    st, worker_session_id
                )
                file_text = attempt_output_file.read_text(encoding="utf-8", errors="ignore") if attempt_output_file.exists() else ""
                cn_count = count_chinese_chars(file_text)
                file_ok = attempt_output_file.exists() and cn_count >= min_chars and ("# " in file_text)
                if st in ("completed", "failed", "interrupted"):
                    term_res = {}
                    for result_attempt in range(3):
                        try:
                            term_res = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                            break
                        except Exception:
                            if result_attempt == 2:
                                term_res = {}
                            else:
                                time.sleep(1.0 * (result_attempt + 1))
                    st = term_res.get("state") or term_res.get("terminal_state") or st
                    if artifact_receipt:
                        artifact_receipt = _consume_writer_artifact(
                            st, worker_session_id
                        )
                    break
                if artifact_receipt and file_ok:
                    break
                if st == "outcome_unknown":
                    break
                stall_reason = writer_tracker.check_stall()
                if stall_reason:
                    _cancel_stalled_worker(project_root, str(job_id), stall_reason)
                    st = "failed"
                    term_res = {"state": "failed", "error": stall_reason}
                    break

            file_text = attempt_output_file.read_text(encoding="utf-8", errors="ignore") if attempt_output_file.exists() else ""
            cn_count = count_chinese_chars(file_text)
            file_ok = attempt_output_file.exists() and cn_count >= min_chars and ("# " in file_text)
            if st not in ("completed", "failed", "interrupted", "outcome_unknown") and not (artifact_receipt and file_ok):
                timeout_reason = f"writer_wall_timeout_after_{int(timeout_seconds)}s"
                _cancel_stalled_worker(project_root, str(job_id), timeout_reason)
                st = "failed"
                term_res = {"state": "failed", "error": timeout_reason}
            usage = term_res.get("usage_so_far", term_res.get("usage", {}))
            _reconcile_worker_usage(model_id, usage)
            if worker_artifact_is_usable(
                artifact_receipt, content_valid=file_ok,
                output_sha256=(
                    _sha256_bytes(attempt_output_file.read_bytes()) if attempt_output_file.is_file() else None
                ),
                remote_job_state=st
            ) and st != "completed":
                _atomic_write_json(job_state_path, {
                    "state": "artifact_ready_unconfirmed",
                    "remote_job_state": st or "UNKNOWN",
                    "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num, "job_id": job_id,
                    "session_id": worker_session_id,
                    "artifact_receipt": artifact_receipt,
                    "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                })
                append_pending_worker_job(project_root, {
                    "role": "writer", "model_id": model_id,
                    "job_id": job_id, "session_id": worker_session_id,
                    "input_signature": resume_signature,
                    "output_path": str(attempt_output_file),
                    "receipt_path": str(attempt_artifact_paths["receipt"]),
                    "remote_job_state": st or "UNKNOWN",
                })
                _record_model_attempt(
                    project_root, "writer", model_id, job_id,
                    "artifact_ready_unconfirmed", attempt_started,
                    catalog_source, candidate,
                )
                return {
                    "success": True, "job_id": job_id, "model": model_id,
                    "terminal_state": st or "running",
                    "artifact_state": "ARTIFACT_READY_UNCONFIRMED",
                    "output_file": str(output_file), "usage": {},
                }
            if st == "completed" and worker_artifact_is_usable(
                artifact_receipt,
                content_valid=file_ok,
                output_sha256=(
                    _sha256_bytes(attempt_output_file.read_bytes()) if attempt_output_file.is_file() else None
                ),
                remote_job_state=st,
            ):
                if attempt_output_file.resolve() != formal_output_file.resolve():
                    artifact_receipt = promote_worker_artifact(
                        attempt_output_file, formal_output_file,
                        receipt=artifact_receipt, expected_identity=artifact_identity,
                    )
                _record_model_attempt(
                    project_root, "writer", model_id, job_id, "completed",
                    attempt_started, catalog_source, candidate, usage,
                )
                print(
                    f"  [Worker Writer SUCCESS] Article authored by {model_id} "
                    f"({attempt_output_file.stat().st_size} bytes, {cn_count} Chinese chars)!"
                )
                _atomic_write_json(job_state_path, {
                    "state": "completed", "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num, "job_id": job_id,
                    "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                    "output_sha256": _sha256_bytes(formal_output_file.read_bytes()),
                    "artifact_state": "ARTIFACT_READY_CONFIRMED",
                })
                _remember_verified_model_success(
                    project_root,
                    role="writer",
                    task_scope=writer_task_scope,
                    profile_scope=writer_profile_scope,
                    candidate=candidate,
                    verification_category="writer_artifact_receipt_content_structure",
                )
                return {
                    "success": True, "job_id": job_id, "model": model_id,
                    "terminal_state": "completed", "artifact_state": "ARTIFACT_READY_CONFIRMED",
                    "output_file": str(formal_output_file), "attempt_output_file": str(attempt_output_file),
                    "recovery_count": max(0, attempt_idx - 1), "usage": usage,
                }
            else:
                _note_worker_rate_limit(
                    term_res.get("error"), model_id=model_id,
                    reason_code="EMPTY_OUTPUT" if not file_text.strip() else None,
                    remote_state=st,
                )
                last_error = f"State: {st}, file_exists: {attempt_output_file.exists()}, size: {attempt_output_file.stat().st_size if attempt_output_file.exists() else 0}"
                _record_model_attempt(project_root, "writer", model_id, job_id, str(st or "timeout"), attempt_started, catalog_source, candidate, usage)
                if st not in ("failed", "interrupted", "completed"):
                    _atomic_write_json(job_state_path, {
                        "state": "outcome_unknown", "input_signature": resume_signature,
                        "model_id": model_id, "slot": slot_num, "job_id": job_id,
                        "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                        "error": last_error,
                    })
                    return {"success": False, "error": f"Writer job {job_id} did not reach a terminal state; resume this exact job instead of dispatching a duplicate."}
                _atomic_write_json(job_state_path, {
                    "state": "failed", "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num, "job_id": job_id,
                    "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                    "remote_job_state": st,
                    "artifact_state": (
                        "ARTIFACT_INVALID_OR_MISSING" if st == "completed"
                        else "ARTIFACT_READY_REMOTE_TERMINAL_FAILURE"
                    ),
                    "error": last_error,
                })
                pending_job = None
        except _ModelNotAuthorizedError as e:
            last_error = str(e)
            _atomic_write_json(job_state_path, {
                "state": "rejected_pre_submission", "input_signature": resume_signature,
                "model_id": model_id, "slot": slot_num,
                "attempt_id": attempt_id, "attempt_output_path": str(attempt_output_file),
                "pre_submission_code": e.code, "job_created": False,
                "subprocess_started": False, "error": last_error,
            })
            _record_model_attempt(
                project_root, "writer", model_id, None,
                "model_not_authorized_pre_submission", attempt_started,
                catalog_source, candidate,
            )
            print(f"    [Writer 路由拒绝] {model_id} 在提交前已失去授权，未创建 Job；尝试下一已授权模型。")
            pending_job = None
            continue
        except Exception as e:
            last_error = str(e)
            print(f"    [Worker Writer Exception with {model_id}]: {e}")
            if job_id:
                _atomic_write_json(job_state_path, {
                    "state": "outcome_unknown", "input_signature": resume_signature,
                    "model_id": model_id, "slot": slot_num, "job_id": job_id,
                    "error": last_error,
                })
                _record_model_attempt(project_root, "writer", model_id, job_id, "outcome_unknown", attempt_started, catalog_source, candidate)
                return {"success": False, "error": f"Writer job {job_id} may still be active; resume this exact job instead of dispatching a duplicate."}
            is_pre_submission_block = (
                (
                    getattr(e, "job_created", None) is False
                    and getattr(e, "subprocess_started", None) is False
                )
                or _is_pre_dispatch_blocked_error(last_error)
            )
            _atomic_write_json(job_state_path, {
                "state": "dispatch_blocked" if is_pre_submission_block else "outcome_unknown",
                "input_signature": resume_signature,
                "model_id": model_id, "slot": slot_num, "error": last_error,
                **({"job_created": False, "subprocess_started": False} if is_pre_submission_block else {}),
            })
            _record_model_attempt(
                project_root, "writer", model_id, None,
                "dispatch_blocked" if is_pre_submission_block else "start_outcome_unknown",
                attempt_started, catalog_source, candidate,
            )
            raise RuntimeError(
                f"Writer dispatch for Slot {slot_num} raised before returning a job_id; inspect the saved local CLI job record before any retry."
            ) from e

    return {"success": False, "error": f"All authorized Writer models exhausted. Last error: {last_error}"}


_POSITIVE_SLOT_LINE_RE = re.compile(
    r"(?:未发现.*(?:违法|违规|敏感|虚构|未替换|占位符|错误|缺失|重复|错配|图序错误)|"
    r"不存在(?:缺失|.*问题)|未见.*(?:自相矛盾|伪造|虚构|错误)|"
    r"无阻断性缺陷|其余\s*Slot\s*无阻断性缺陷|通过[。！!]?$|符合.*(?:规范|要求)|"
    r"无缺失、无重复|无缺号/跳号/重复|版式与标题层级完整|均已嵌入)"
)
_NEGATIVE_SLOT_LINE_RE = re.compile(
    r"(?i)(?:不符合|错误|缺陷|需(?:针对性)?修复|必须修复|缺失|遗漏|不足|虚构|编造|"
    r"未替换|占位符|超限|截断|乱码|顺序错误|不一致|不连续|fail|error|missing|"
    r"omit|placeholder|invalid|mismatch|violation)"
)


def _classify_slot_review_line(line: str) -> str:
    """Classify a single review line as 'negative', 'positive', or 'neutral'."""
    if not line:
        return "neutral"
    # Check negative indicators first, but exclude negated/passing phrases
    # unless the line also contains an explicit defect/repair directive.
    has_neg = bool(_NEGATIVE_SLOT_LINE_RE.search(line))
    has_pos = bool(_POSITIVE_SLOT_LINE_RE.search(line))
    if has_pos and not re.search(r"(?:但|然而|必须修复|需(?:针对性)?修复)", line):
        return "positive"
    if has_neg:
        return "negative"
    return "neutral"


def parse_slot_review_report(report_text: str, slot_count: int = 4) -> dict:
    """Parse Reviewer report into structured per-slot verdicts and negative findings."""
    slot_verdicts: dict[int, str] = {}
    by_slot_negative: dict[int, list[str]] = {}
    by_slot_positive: dict[int, list[str]] = {}
    unassigned_negative: list[str] = []
    current_slot: int | None = None

    for raw_line in (report_text or "").splitlines():
        line = raw_line.strip()
        if not line or re.match(r"(?i)^\s*AUDIT_STATUS\s*:", line):
            continue
        if line.startswith("#"):
            current_slot = None
            continue
        m_slot_verdict = re.match(r"(?i)^(?:[-*]\s*)?SLOT[_\s-]?([1-4])[_\s-]*STATUS\s*:\s*(PASS|FAIL|UNKNOWN)\b", line)
        if m_slot_verdict:
            s_idx = int(m_slot_verdict.group(1))
            if 1 <= s_idx <= slot_count:
                slot_verdicts[s_idx] = m_slot_verdict.group(2).upper()
            continue

        explicit_slots = [int(x) for x in re.findall(r"(?i)(?:slot\s*|第\s*|篇\s*)([1-4])\b", line)]
        cls = _classify_slot_review_line(line)
        if explicit_slots:
            current_slot = explicit_slots[0]
            for s in explicit_slots:
                if 1 <= s <= slot_count:
                    if cls == "negative":
                        by_slot_negative.setdefault(s, []).append(line)
                    elif cls == "positive":
                        by_slot_positive.setdefault(s, []).append(line)
            continue

        if re.search(r"(?:头条|主篇|文献精读|图\s*\d+|子图|ALLOWED_SUBPANELS)", line):
            current_slot = 1
            if cls == "negative":
                by_slot_negative.setdefault(1, []).append(line)
            elif cls == "positive":
                by_slot_positive.setdefault(1, []).append(line)
            continue

        if current_slot is not None and 1 <= current_slot <= slot_count:
            if cls == "negative":
                by_slot_negative.setdefault(current_slot, []).append(line)
            elif cls == "positive":
                by_slot_positive.setdefault(current_slot, []).append(line)
        elif cls == "negative" and not _is_truncation_review_failure(line) and not re.search(r"未给出", line):
            unassigned_negative.append(line)

    final_verdicts: dict[int, str] = {}
    for s in range(1, slot_count + 1):
        explicit_v = slot_verdicts.get(s)
        has_neg = bool(by_slot_negative.get(s))
        has_pos = bool(by_slot_positive.get(s))
        if explicit_v == "FAIL" or has_neg:
            final_verdicts[s] = "FAIL"
        elif explicit_v == "PASS" or has_pos:
            final_verdicts[s] = "PASS"
        else:
            final_verdicts[s] = "UNKNOWN"

    return {
        "slot_verdicts": final_verdicts,
        "slot_issues": {s: lines for s, lines in by_slot_negative.items() if lines},
    }


def _extract_article_review_issues(report_text: str, slot_count: int = 4) -> dict[int, list[str]]:
    """Parse Lead Reviewer FAIL findings and map each negative issue to its target slot number."""
    return parse_slot_review_report(report_text, slot_count=slot_count)["slot_issues"]


def _extract_json_object_text(raw_text: str) -> str:
    """Extract a JSON object string from raw text or a ```json fenced block."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    fenced = re.search(r"```(?:json)?\s*(\{.*)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        return fenced.group(1).strip()
    if text.startswith("{"):
        return text
    first_brace = text.find("{")
    if first_brace != -1:
        return text[first_brace:].strip()
    return text


def parse_structured_review_json(
    raw_text: str,
    expected_attempt_id: str | None = None,
    expected_hashes: dict[str, str] | None = None,
    slot_count: int = 4,
) -> dict:
    """Mechanically parse and validate structured Reviewer JSON output.

    Returns a dict with:
      - status: VALID_PASS | VALID_FAIL | OUTPUT_INVALID | OUTPUT_TRUNCATED | HASH_MISMATCH
      - overall_verdict: PASS | FAIL | None
      - slot_verdicts: dict[int, str]
      - failed_slots: list[int]
      - slot_issues: dict[int, list[str]]
      - data: dict | None
      - error: str
    """
    base = {
        "status": "OUTPUT_INVALID",
        "overall_verdict": None,
        "slot_verdicts": {},
        "failed_slots": [],
        "slot_issues": {},
        "data": None,
        "error": "",
    }
    candidate = _extract_json_object_text(raw_text)
    if not candidate:
        base["error"] = "Empty Reviewer output"
        return base

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        # Heuristic for truncated JSON: starts with '{' and fails near end or lacks closing brace
        if candidate.startswith("{") and (not candidate.rstrip().endswith("}") or exc.pos >= len(candidate) - 2):
            base["status"] = "OUTPUT_TRUNCATED"
            base["error"] = f"Truncated JSON output: {exc}"
        else:
            base["status"] = "OUTPUT_INVALID"
            base["error"] = f"Invalid JSON output: {exc}"
        return base

    if not isinstance(data, dict):
        base["error"] = "Reviewer JSON root must be an object"
        return base

    if str(data.get("schema_version") or "") != "1.0":
        base["error"] = f"Unsupported schema_version: {data.get('schema_version')!r}"
        return base

    if expected_attempt_id is not None and str(data.get("review_attempt_id") or "") != str(expected_attempt_id):
        base["error"] = (
            f"review_attempt_id mismatch: expected {expected_attempt_id!r}, "
            f"got {data.get('review_attempt_id')!r}"
        )
        return base

    if expected_hashes is not None:
        got_hashes = data.get("article_hashes")
        if not isinstance(got_hashes, dict):
            base["status"] = "HASH_MISMATCH"
            base["error"] = "Missing or invalid article_hashes object"
            return base
        for k, v in expected_hashes.items():
            if str(got_hashes.get(k) or "") != str(v):
                base["status"] = "HASH_MISMATCH"
                base["error"] = f"Article hash mismatch for {k}: expected {v}, got {got_hashes.get(k)}"
                return base

    overall = data.get("overall_verdict")
    if overall not in ("PASS", "FAIL"):
        base["error"] = f"Invalid overall_verdict: {overall!r}"
        return base

    slots = data.get("slots")
    if not isinstance(slots, list) or len(slots) != slot_count:
        base["error"] = f"slots must be a list of length {slot_count}"
        return base

    slot_verdicts: dict[int, str] = {}
    slot_issues: dict[int, list[str]] = {}
    failed_slots: list[int] = []
    seen_slots: set[int] = set()

    for entry in slots:
        if not isinstance(entry, dict):
            base["error"] = "Each slot entry must be an object"
            return base
        slot_num = entry.get("slot")
        if not isinstance(slot_num, int) or slot_num < 1 or slot_num > slot_count or slot_num in seen_slots:
            base["error"] = f"Invalid or duplicate slot number: {slot_num!r}"
            return base
        seen_slots.add(slot_num)

        verdict = entry.get("verdict")
        if verdict not in ("PASS", "FAIL"):
            base["error"] = f"Slot {slot_num} has invalid verdict: {verdict!r}"
            return base
        slot_verdicts[slot_num] = verdict

        findings = entry.get("findings", [])
        if not isinstance(findings, list):
            base["error"] = f"Slot {slot_num} findings must be a list"
            return base
        if verdict == "FAIL":
            failed_slots.append(slot_num)
            issues = [str(f).strip() for f in findings if str(f).strip()]
            if not issues and entry.get("comments"):
                issues = [str(entry["comments"]).strip()]
            slot_issues[slot_num] = issues or [f"Slot {slot_num} failed Reviewer audit."]

    if seen_slots != set(range(1, slot_count + 1)):
        base["error"] = f"Missing slots: expected 1..{slot_count}, got {sorted(seen_slots)}"
        return base

    if overall == "PASS" and failed_slots:
        base["error"] = f"overall_verdict is PASS but slots {failed_slots} have verdict FAIL"
        return base
    if overall == "FAIL" and not failed_slots:
        base["error"] = "overall_verdict is FAIL but no slot has verdict FAIL"
        return base

    return {
        "status": "VALID_PASS" if overall == "PASS" else "VALID_FAIL",
        "overall_verdict": overall,
        "slot_verdicts": slot_verdicts,
        "failed_slots": sorted(failed_slots),
        "slot_issues": slot_issues,
        "data": data,
        "error": "",
    }


def render_review_markdown(review_data: dict) -> str:
    """Render a human-readable review_report.md from structured review JSON."""
    lines = [
        f"AUDIT_STATUS: {review_data.get('overall_verdict', 'FAIL')}",
        f"Schema Version: {review_data.get('schema_version', '1.0')}",
        f"Review Attempt ID: {review_data.get('review_attempt_id', '')}",
        "",
    ]
    for entry in sorted(review_data.get("slots", []), key=lambda x: x.get("slot", 0)):
        slot_num = entry.get("slot")
        verdict = entry.get("verdict")
        comments = entry.get("comments", "")
        findings = entry.get("findings", [])
        lines.append(f"## [Slot {slot_num}] {verdict}")
        if comments:
            lines.append(f"- Comments: {comments}")
        for f in findings:
            lines.append(f"- Finding: {f}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _reviewer_reattach_signature(active_job: dict, resume_signature: str | None) -> str | None:
    """Signature to use when reattaching to a still-running Reviewer job.

    An output-retry counter bump changes the caller's resume signature even
    though the article inputs are unchanged. The job checkpoint lives in this
    run directory, so reattaching to its own signature is safe and avoids a
    duplicate dispatch. A completed job with a different signature must still
    be reconciled explicitly instead of being reused.
    """
    saved_signature = str(active_job.get("input_signature") or "")
    if active_job.get("state") in {"starting", "running", "outcome_unknown"} and saved_signature:
        return saved_signature
    return None


def run_free_reviewer_worker(
    project_root: str,
    run_dir: Path,
    preferred_model: str | None = None,
    timeout_seconds: int = 240,
    model_candidates: list[dict] | None = None,
    catalog_source: str = "unknown",
    allow_over_limit: bool = False,
    resume_signature: str | None = None,
    review_attempt_id: str | None = None,
    article_hashes: dict[str, str] | None = None,
) -> dict:
    """Dispatch or resume a Reviewer job using a durable report/job record."""
    if not HAS_OPENCODE:
        return {"success": False, "error": "OpenCode CLI is not available"}
    catalog_load_error = None
    try:
        if model_candidates is None:
            snapshot, policy, routes = _load_runtime_model_routes(project_root)
            model_candidates = routes.get("reviewer", [])
            catalog_source = snapshot.source
            allow_over_limit = bool(policy.get("allow_over_limit", False))
    except Exception as exc:
        # A saved Reviewer Job is attached to its original model and may be
        # polled without loading a catalogue for any new dispatch.
        catalog_load_error = exc
        model_candidates = []
    candidate_map = {item["model_id"]: item for item in model_candidates}

    report_file = run_dir / "review_report.md"
    job_state_path = run_dir / "review_report.md.job.json"
    saved_job = {}
    if job_state_path.is_file():
        try:
            saved_job = json.loads(job_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError(f"Unreadable Reviewer job checkpoint: {job_state_path}")
    active_job = (
        saved_job
        if saved_job.get("state") in {"starting", "running", "outcome_unknown", "completed"}
        and not _is_pre_dispatch_blocked_record(saved_job)
        else None
    )
    if active_job and active_job.get("state") == "completed" and active_job.get("input_signature") != resume_signature:
        active_job = None
    if active_job:
        if active_job.get("input_signature") != resume_signature:
            reattach_signature = _reviewer_reattach_signature(active_job, resume_signature)
            if reattach_signature is None:
                raise RuntimeError("An in-flight Reviewer job belongs to different article inputs; reconcile it before retrying.")
            # Same run directory and still in flight: the caller only bumped an
            # output-retry counter. Reattach to this exact job with its own
            # signature instead of raising or dispatching a duplicate.
            resume_signature = reattach_signature
        if active_job and not active_job.get("job_id"):
            raise RuntimeError("Reviewer dispatch outcome is unknown because its in-flight job record has no job_id.")
        active_model_id = str(active_job.get("model_id") or "")
        if active_model_id and active_model_id not in candidate_map:
            # This is only an attachment to an already-submitted Job, not a
            # reauthorization of the model for any new Reviewer dispatch.
            candidate_map[active_model_id] = {
                "model_id": active_model_id,
                "resume_existing_job_only": True,
                "selection_reason": "resume_existing_job",
                "authorization_context": active_job.get("authorization_context"),
                "catalog_snapshot_sha256": active_job.get("catalog_snapshot_sha256"),
                "catalog_fetched_at": active_job.get("catalog_fetched_at"),
                "policy_fingerprint": active_job.get("policy_fingerprint"),
            }
        if active_job.get("state") == "completed" and not report_file.is_file():
            active_job = None
        elif active_job.get("state") == "completed" and report_file.is_file():
            if active_job.get("output_sha256") != _sha256_bytes(report_file.read_bytes()):
                raise RuntimeError("Completed Reviewer report hash differs from its job checkpoint; refusing to reuse or overwrite it silently.")
            return {
                "success": True, "job_id": active_job.get("job_id"),
                "model": active_job.get("model_id"), "terminal_state": "completed",
                "report_file": str(report_file), "usage": {}, "reused_job": True,
            }
    if not model_candidates and not active_job:
        if catalog_load_error is not None:
            return {"success": False, "error": f"OpenCode model governance failed: {catalog_load_error}"}
        return {"success": False, "error": "No authorized Reviewer model is available."}
    if not active_job:
        try:
            report_file.unlink(missing_ok=True)
        except OSError as exc:
            return {"success": False, "error": f"Cannot remove stale Reviewer report: {exc}"}

    attempt_id_str = review_attempt_id or (resume_signature or "attempt-1")[:16]
    hashes_json = json.dumps(article_hashes or {}, ensure_ascii=False)
    prompt = f"""[ROLE: REVIEWER] [THOROUGHNESS: VERY THOROUGH] [READ-ONLY FINAL-RESPONSE MANDATE]
ZERO-SHELL INVARIANT:
Do NOT execute shell or terminal commands and do not write, edit, or patch files. Inspect inputs with read-only file tools only.

Inspect all slot markdown files in {run_dir.resolve()} (slot1.md, slot2.md, slot3.md, slot4.md).
If any `read` tool output shows `[Output truncated. Continue reading with offset: ...]`, you MUST continue reading with `offset` until EOF before judging.
Perform an exhaustive editorial, safety, and compliance audit across 4 mandatory dimensions.
{BIBLIOGRAPHIC_CITATION_POLICY}
In the final article audit, missing bibliographic citation markers are NOT defects; any remaining or newly inserted in-text bibliographic marker is a defect and must be removed before draft delivery.

1. 微信内容安全与合规词审查 (CONTENT SAFETY & COMPLIANCE)
2. 事实忠实度与严防虚构编造 (GROUNDING & ZERO-HALLUCINATION):
   - 核验 slot1.md 是否按升序完整嵌入了实际提取并提供的全部原图（若某图号如图 2 在 PDF 提取阶段未成功提取而未出现在可用素材/manifest 中，不得要求虚构补图或仅因原图序号跳号而判定 FAIL，但已嵌入图片的序号必须严格升序且不得遗漏任何已提取的可用原图），且图注子图编号（a, b, c...）与可用子图白名单（ALLOWED_SUBPANELS）或原图注吻合，无任何虚构子图或元素错配（注意：若某图在提取阶段仅识别到部分子图白名单如仅含 b, c, d, e 而未含 a，Author 被严格禁止编造白名单之外的子图字母，不得仅因图注起始字母不是 a 或按白名单裁剪而判定 FAIL）。
3. 严格字数红线审查 (WORD COUNT COMPLIANCE):
   - slot1.md >= 1500 中文字符；slot2.md, slot3.md, slot4.md >= 1000 中文字符。
4. 微信排版与格式完整性审查 (TYPOGRAPHY & FORMATTING):
   - 图注必须遵循 `图 X ｜ 标题` 规范，严禁未替换占位符。

Return ONLY a single valid JSON object (no markdown prose outside JSON) matching this exact schema:
{{
  "schema_version": "1.0",
  "review_attempt_id": "{attempt_id_str}",
  "article_hashes": {hashes_json},
  "overall_verdict": "PASS" | "FAIL",
  "slots": [
    {{
      "slot": 1,
      "verdict": "PASS" | "FAIL",
      "comments": "Concise review summary for Slot 1",
      "findings": ["Exact defect or empty list if PASS"]
    }},
    {{
      "slot": 2,
      "verdict": "PASS" | "FAIL",
      "comments": "...",
      "findings": []
    }},
    {{
      "slot": 3,
      "verdict": "PASS" | "FAIL",
      "comments": "...",
      "findings": []
    }},
    {{
      "slot": 4,
      "verdict": "PASS" | "FAIL",
      "comments": "...",
      "findings": []
    }}
  ]
}}

Rules:
- `overall_verdict` MUST be "PASS" if and only if ALL 4 slots have `verdict`: "PASS".
- If any slot fails, set its `verdict` to "FAIL", set `overall_verdict` to "FAIL", and list actionable defects in `findings`.
- Do not write files or execute shell commands. The Python Controller will save your final response to:
{report_file.resolve()}"""

    if active_job is not None:
        ordered_candidates = _prioritize_existing_job_for_resume(model_candidates, active_job)
        for item in ordered_candidates:
            if item.get("resume_existing_job_only"):
                candidate_map[item["model_id"]] = item
    else:
        ordered_candidates = _order_available_candidates(
            _apply_model_success_preference(
                project_root,
                model_candidates,
                role="reviewer",
                task_scope="wechat_article_editorial_review",
                active_job=active_job,
            )
        )
    cascade_chain = [item["model_id"] for item in ordered_candidates]
    last_error = ""

    pending_job = active_job
    for attempt_idx, model_id in enumerate(cascade_chain, 1):
        resuming_job = bool(pending_job and pending_job.get("model_id") == model_id)
        if pending_job and not resuming_job:
            continue
        if candidate_map.get(model_id, {}).get("resume_existing_job_only") and not resuming_job:
            continue
        if not resuming_job:
            blocked, rem_s, _ = _is_model_temporarily_unavailable(model_id)
            if blocked and rem_s > 65.0 and any(
                not _is_model_temporarily_unavailable(mid)[0] for mid in cascade_chain
            ):
                continue
        job_id = pending_job.get("job_id") if resuming_job else None
        if resuming_job and pending_job and pending_job.get("result_path"):
            attempt_report_file = Path(str(pending_job["result_path"]))
        elif resuming_job:
            attempt_report_file = report_file
        else:
            sig_tag = _sha256_bytes(str(resume_signature or "").encode("utf-8"))[:8]
            attempt_report_file = _make_reviewer_attempt_result_path(
                report_file,
                f"{sig_tag}_a{attempt_idx}_{str(model_id or 'model')[:40]}",
            )
        attempt_started = time.monotonic()
        candidate = candidate_map[model_id]
        try:
            if not resuming_job:
                attempt_report_file.unlink(missing_ok=True)
                _atomic_write_json(job_state_path, {
                    "state": "starting", "input_signature": resume_signature,
                    "result_path": str(attempt_report_file),
                    "model_id": model_id, "started_at": datetime.now().astimezone().isoformat(),
                })
                candidate = _refresh_candidate_for_dispatch(project_root, "reviewer", candidate)
                model_id = candidate["model_id"]
                _throttle_worker_dispatch(payload_chars=len(prompt), model_id=model_id, role="reviewer")
                reviewer_scope = _sha256_bytes(str(run_dir.resolve()).encode("utf-8"))[:8]
                print(f"  [文章审核] 正在启动总编审核 Worker (模型={model_id})...")
                start_res = core.CLIENT.start_worker(
                    raw_root=project_root,
                    role="reviewer",
                    task=prompt,
                    model_id=model_id,
                    worker_slot=f"lead_reviewer_{reviewer_scope}",
                    session_strategy="new",
                    allow_over_limit=allow_over_limit,
                    result_path=str(attempt_report_file),
                    input_signature=resume_signature or "",
                    authorization_context=candidate.get("authorization_context"),
                )
                job_id = start_res.get("job_id")
                reviewer_session_id = start_res.get("session_id") or start_res.get("sessionId")
                if not job_id:
                    last_error = str(start_res)
                    _atomic_write_json(job_state_path, {
                        "state": "outcome_unknown", "input_signature": resume_signature,
                        "model_id": model_id, "error": last_error,
                    })
                    _record_model_attempt(
                        project_root, "reviewer", model_id, None, "start_outcome_unknown",
                        attempt_started, catalog_source, candidate,
                    )
                    raise RuntimeError(
                        "Reviewer start returned no job_id; inspect the saved local CLI job record before any retry."
                    )
                _atomic_write_json(job_state_path, {
                    "state": "running", "input_signature": resume_signature,
                    "result_path": str(attempt_report_file),
                    "model_id": model_id, "job_id": job_id,
                    "authorization_context": candidate.get("authorization_context"),
                    "catalog_snapshot_sha256": candidate.get("catalog_snapshot_sha256"),
                    "catalog_fetched_at": candidate.get("catalog_fetched_at"),
                    "policy_fingerprint": candidate.get("policy_fingerprint"),
                    "session_id": reviewer_session_id,
                    "started_at": datetime.now().astimezone().isoformat(),
                })
            else:
                reviewer_session_id = active_job.get("session_id")
                print(f"  [Worker Reviewer RESUME] Reattaching to existing job {job_id}.")

            deadline = time.monotonic() + timeout_seconds
            term_res = {}
            st = None
            retry_delay = 1.0
            writer_tracker = _WorkerActivityTracker(
                project_root=project_root,
                job_id=str(job_id),
                artifact_path=attempt_report_file,
                max_wall_seconds=float(os.environ.get("WECHAT_WORKER_MAX_WALL_SECONDS", str(max(int(timeout_seconds or 600), 900))) or 900),
            )
            while time.monotonic() < deadline:
                remaining = max(1, int(deadline - time.monotonic()))
                chunk_wait = min(remaining, 45)
                try:
                    wait_info = core.CLIENT.wait_result(
                        job_id=job_id, raw_root=project_root,
                        timeout_seconds=chunk_wait, poll_interval=5.0,
                    )
                    st = wait_info.get("state") or wait_info.get("terminal_state")
                    reviewer_session_id = wait_info.get("session_id") or wait_info.get("sessionId") or reviewer_session_id
                    retry_delay = 1.0
                except Exception as exc:
                    st = f"OUTCOME_UNKNOWN: {type(exc).__name__}: {str(exc)[:240]}"
                    time.sleep(min(retry_delay, max(0.0, deadline - time.monotonic())))
                    retry_delay = min(10.0, retry_delay * 2.0)
                    continue
                if st in ("completed", "failed", "interrupted"):
                    for result_attempt in range(3):
                        try:
                            term_res = core.CLIENT.job_result(job_id=job_id, raw_root=project_root)
                            break
                        except Exception:
                            if result_attempt == 2:
                                term_res = {}
                            else:
                                time.sleep(1.0 * (result_attempt + 1))
                    st = term_res.get("state") or term_res.get("terminal_state") or st
                    break
                if st == "outcome_unknown":
                    break

            effective_report_file = (
                attempt_report_file
                if (attempt_report_file.exists() and attempt_report_file.stat().st_size > 30)
                else report_file
            )
            rep_ok = effective_report_file.exists() and effective_report_file.stat().st_size > 30
            usage = term_res.get("usage_so_far", term_res.get("usage", {}))
            _reconcile_worker_usage(model_id, usage)
            if st == "completed" and rep_ok:
                rep_text = effective_report_file.read_text(encoding="utf-8", errors="replace")
                parsed_rev = parse_structured_review_json(
                    rep_text,
                    expected_attempt_id=attempt_id_str,
                    expected_hashes=article_hashes or None,
                    slot_count=4,
                )
                if parsed_rev["status"] in ("OUTPUT_TRUNCATED", "OUTPUT_INVALID") and attempt_idx < len(cascade_chain):
                    _record_model_attempt(project_root, "reviewer", model_id, job_id, parsed_rev["status"].lower(), attempt_started, catalog_source, candidate, usage)
                    print(f"  [文章审核恢复] 模型 {model_id} 输出异常 ({parsed_rev['status']}: {parsed_rev['error']})，切换下一个已授权审核模型重审...")
                    pending_job = None
                    attempt_report_file.unlink(missing_ok=True)
                    report_file.unlink(missing_ok=True)
                    continue
                if parsed_rev["data"] is not None:
                    _atomic_write_json(run_dir / "review_report.json", parsed_rev["data"])
                    report_file.write_text(render_review_markdown(parsed_rev["data"]), encoding="utf-8")
                elif effective_report_file != report_file:
                    _atomic_write_text(report_file, rep_text)
                _record_model_attempt(project_root, "reviewer", model_id, job_id, "completed", attempt_started, catalog_source, candidate, usage)
                _atomic_write_json(job_state_path, {
                    "state": "completed", "input_signature": resume_signature,
                    "model_id": model_id, "job_id": job_id,
                    "session_id": reviewer_session_id,
                    "output_sha256": _sha256_bytes(report_file.read_bytes()),
                })
                if parsed_rev["data"] is not None and parsed_rev["status"] in ("VALID_PASS", "VALID_FAIL"):
                    _remember_verified_model_success(
                        project_root,
                        role="reviewer",
                        task_scope="wechat_article_editorial_review",
                        candidate=candidate,
                        verification_category="reviewer_structured_report_hash_validation",
                    )
                return {
                    "success": True,
                    "job_id": job_id,
                    "model": model_id,
                    "terminal_state": "completed",
                    "report_file": str(report_file),
                    "recovery_count": max(0, attempt_idx - 1),
                    "usage": usage,
                }
            else:
                _note_worker_rate_limit(term_res.get("error"), model_id=model_id)
                last_error = f"State: {st}, report_exists: {report_file.exists()}"
                _record_model_attempt(project_root, "reviewer", model_id, job_id, str(st or "timeout"), attempt_started, catalog_source, candidate, usage)
                if st not in ("failed", "interrupted", "completed"):
                    _atomic_write_json(job_state_path, {
                        "state": "outcome_unknown", "input_signature": resume_signature,
                        "model_id": model_id, "job_id": job_id, "error": last_error,
                    })
                    return {"success": False, "error": f"Reviewer job {job_id} is not terminal; resume this exact job rather than dispatching another."}
                _atomic_write_json(job_state_path, {
                    "state": "failed", "input_signature": resume_signature,
                    "model_id": model_id, "job_id": job_id, "error": last_error,
                })
                pending_job = None
        except _ModelNotAuthorizedError as e:
            last_error = str(e)
            _atomic_write_json(job_state_path, {
                "state": "rejected_pre_submission",
                "input_signature": resume_signature,
                "model_id": model_id, "job_id": None,
                "pre_submission_code": e.code,
                "job_created": False, "subprocess_started": False,
                "error": last_error,
            })
            _record_model_attempt(
                project_root, "reviewer", model_id, None,
                "model_not_authorized_pre_submission",
                attempt_started, catalog_source, candidate,
            )
            pending_job = None
            continue
        except Exception as e:
            last_error = str(e)
            if job_id:
                _atomic_write_json(job_state_path, {
                    "state": "outcome_unknown", "input_signature": resume_signature,
                    "model_id": model_id, "job_id": job_id, "error": last_error,
                })
                _record_model_attempt(project_root, "reviewer", model_id, job_id, "outcome_unknown", attempt_started, catalog_source, candidate)
                return {"success": False, "error": f"Reviewer job {job_id} may still be active; resume this exact job instead of dispatching a duplicate."}
            is_pre_submission_block = (
                (
                    getattr(e, "job_created", None) is False
                    and getattr(e, "subprocess_started", None) is False
                )
                or _is_pre_dispatch_blocked_error(last_error)
            )
            _atomic_write_json(job_state_path, {
                "state": "dispatch_blocked" if is_pre_submission_block else "outcome_unknown",
                "input_signature": resume_signature,
                "model_id": model_id, "error": last_error,
                **({"job_created": False, "subprocess_started": False} if is_pre_submission_block else {}),
            })
            _record_model_attempt(
                project_root, "reviewer", model_id, None,
                "dispatch_blocked" if is_pre_submission_block else "start_outcome_unknown",
                attempt_started, catalog_source, candidate,
            )
            raise RuntimeError(
                "Reviewer dispatch raised before returning a job_id; inspect the saved local CLI job record before any retry."
            ) from e

    return {"success": False, "error": f"All authorized Reviewer models exhausted. Last error: {last_error}"}

def _run_single_writer_slot(
    idx: int,
    item: dict,
    *,
    project_root: str,
    target_dir: Path,
    routes: dict,
    snapshot,
    allow_over_limit: bool,
    writer_timeout: int,
    paper_bundle_path: Path | None = None,
    full_translation_path: Path | None = None,
    translated_captions_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    checkpoint_store=None,
) -> dict:
    """Execute or reuse a single isolated Writer slot (independent Job, Session, Prompt, output, manifest)."""
    slot_file = target_dir / f"slot{idx}.md"
    slot_manifest_path = target_dir / f"slot{idx}.manifest.json"
    req = 1500 if idx == 1 else 1000
    slot_bundle = paper_bundle_path if idx == 1 else None
    slot_full_tr = full_translation_path if idx == 1 else None
    slot_cap_tr = translated_captions_path if idx == 1 else None
    slot_fig_cdn = figures_cdn_map if idx == 1 else None

    slot_signature = _slot_cache_signature(
        item,
        slot_bundle,
        slot_full_tr,
        slot_cap_tr,
        slot_fig_cdn,
        [candidate["model_id"] for candidate in routes["writer"]],
    )
    cache_valid = False
    slot_manifest = {}
    cn_count = 0
    if slot_file.is_file() and slot_manifest_path.is_file():
        try:
            slot_manifest = json.loads(slot_manifest_path.read_text(encoding="utf-8"))
            content = slot_file.read_text(encoding="utf-8")
            cn_count = count_chinese_chars(content)
            output_hash = _sha256_bytes(slot_file.read_bytes())
            cache_valid = (
                slot_manifest.get("input_signature") == slot_signature
                and slot_manifest.get("output_sha256") == output_hash
                and cn_count >= req
                and "# " in content
                and slot_manifest.get("validation_status") == "WRITER_OUTPUT_VALID"
            )
        except (OSError, ValueError, json.JSONDecodeError):
            cache_valid = False
            cn_count = 0
    if cache_valid:
        print(f"  [Orchestrator] Slot {idx} verified cache reused ({cn_count} Chinese chars).")
        if checkpoint_store:
            checkpoint_store.checkpoint_article_stage(
                idx, "WRITER", "COMPLETED", slot_signature,
                [slot_file, slot_manifest_path],
                {"job_id": slot_manifest.get("job_id"), "model_id": slot_manifest.get("model_id"),
                 "reused_cache": True},
            )
        return {
            "success": True,
            "job_id": slot_manifest.get("job_id", "cached_disk"),
            "model": slot_manifest.get("model_id"),
            "terminal_state": "completed",
            "output_file": str(slot_file),
            "usage": {},
            "reused_cache": True,
        }

    if checkpoint_store:
        checkpoint_store.checkpoint_article_stage(
            idx, "WRITER", "RUNNING", slot_signature,
            details={"input_signature": slot_signature},
        )
    print(f"\n[Orchestrator] Dispatching Writer for Slot {idx}: {item.get('topic_name')}...")
    started_at = time.time()
    writer_res = run_free_writer_worker(
        project_root, item, slot_file,
        model_candidates=routes["writer"],
        catalog_source=snapshot.source,
        allow_over_limit=allow_over_limit,
        paper_bundle_path=slot_bundle,
        figures_cdn_map=slot_fig_cdn,
        full_translation_path=slot_full_tr,
        translated_captions_path=slot_cap_tr,
        timeout_seconds=writer_timeout,
        resume_signature=slot_signature,
    )
    if not writer_res.get("success"):
        if checkpoint_store:
            checkpoint_store.checkpoint_article_stage(
                idx, "WRITER", "FAILED", slot_signature,
                details={"error": writer_res.get("error", "writer failed")},
            )
        raise RuntimeError(
            f"[Option A Abort] Authorized Writer models exhausted for Slot {idx}: {writer_res.get('error')}"
        )
    if not slot_file.is_file():
        if checkpoint_store:
            checkpoint_store.checkpoint_article_stage(
                idx, "WRITER", "FAILED", slot_signature,
                details={"error": "writer output file missing"},
            )
        raise RuntimeError(f"[Writer Output Missing] Slot {idx} reported success but output file is absent.")
    output_text = slot_file.read_text(encoding="utf-8")
    output_chars = count_chinese_chars(output_text)
    if output_chars < req or "# " not in output_text:
        if checkpoint_store:
            checkpoint_store.checkpoint_article_stage(
                idx, "WRITER", "FAILED", slot_signature,
                details={"error": "writer output invalid"},
            )
        raise RuntimeError(f"[Writer Output Invalid] Slot {idx} failed deterministic structure/length validation.")
    _atomic_write_json(
        slot_manifest_path,
        {
            "slot": idx, "input_signature": slot_signature,
            "output_sha256": _sha256_bytes(slot_file.read_bytes()),
            "prompt_version": WRITER_PROMPT_VERSION,
            "model_id": writer_res.get("model"), "job_id": writer_res.get("job_id"),
            "remote_job_state": writer_res.get("terminal_state"),
            "artifact_state": writer_res.get("artifact_state", "ARTIFACT_READY_CONFIRMED"),
            "validation_status": "WRITER_OUTPUT_VALID", "chinese_char_count": output_chars,
            "source_metadata": _extract_slot_source_metadata(item),
        },
    )
    if writer_res.get("terminal_state") == "completed":
        (target_dir / f"slot{idx}.md.job.json").unlink(missing_ok=True)
    if checkpoint_store:
        checkpoint_store.checkpoint_article_stage(
            idx, "WRITER", "COMPLETED", slot_signature,
            [slot_file, slot_manifest_path],
            {"job_id": writer_res.get("job_id"), "model_id": writer_res.get("model"),
             "reused_cache": False},
        )
    if isinstance(writer_res, dict) and "started_at" not in writer_res:
        writer_res["started_at"] = started_at
        writer_res["finished_at"] = time.time()
    return writer_res


def orchestrate_writers_and_translation(
    project_root: str,
    bundle_plan: list[dict],
    target_dir: Path,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    writer_timeout: int = 360,
    checkpoint_store=None,
    context_translation_enabled: bool = False,
    dual_channel_enabled: bool = False,
) -> dict:
    """Execute Slot 1 translation+Writer and Slots 2-4 Writers, assembling fixed Slot 1..4 order."""
    target_dir.mkdir(parents=True, exist_ok=True)
    results: dict = {
        "slots": [],
        "reviewer": None,
        "dual_channel_enabled": bool(dual_channel_enabled),
        "context_translation_enabled": bool(context_translation_enabled),
    }
    try:
        snapshot, policy, routes = _load_runtime_model_routes(project_root)
    except Exception as exc:
        raise RuntimeError(f"[Model Governance] Catalog initialization failed: {exc}") from exc
    if not routes.get("writer") or not routes.get("reviewer"):
        raise RuntimeError("[Model Governance] No authorized Writer or Reviewer model is available.")
    if paper_bundle_path and not routes.get("translator"):
        raise RuntimeError("[Model Governance] No authorized Translator model is available for the academic deep-read task.")
    allow_over_limit = bool(policy.get("allow_over_limit", False))
    results["model_catalog"] = {
        "source": snapshot.source,
        "fetched_at": snapshot.fetched_at,
        "snapshot_sha256": snapshot.snapshot_sha256,
        "warning": snapshot.warning,
        "refresh_interval_seconds": _MODEL_ROUTE_CACHE_TTL_SECONDS,
        "writer_order": [item["model_id"] for item in routes["writer"]],
        "reviewer_order": [item["model_id"] for item in routes["reviewer"]],
        "candidates": {
            role: [
                {
                    "model_id": item["model_id"],
                    "name": item.get("name") or item["model_id"],
                    "status": item.get("model_status", "listed"),
                    "pricing_class": item["pricing_class"],
                    "estimated_cost_usd": item.get("estimated_cost_usd"),
                }
                for item in routes[role]
            ]
            for role in ("translator", "writer", "reviewer", "recovery", "classification")
        },
    }

    for idx, item in enumerate(bundle_plan, 1):
        raw_slot = item.get("slot") if isinstance(item, dict) else None
        if raw_slot is not None and int(raw_slot) != idx:
            raise ValueError(f"[Slot Mapping Error] Expected slot {idx}, got {raw_slot}")
        if idx in (2, 3, 4) and not str((item or {}).get("topic_name") or "").strip():
            raise ValueError(f"[Slot Mapping Error] Slot {idx} has empty/None topic_name")

    translation_result = None
    full_translation_path: Path | None = None
    translated_captions_path: Path | None = None

    if dual_channel_enabled and len(bundle_plan) >= 1:
        print(
            f"\n[Orchestrator] Starting asymmetric dual-channel generation in {target_dir} "
            f"(Channel A: Slot 1 | Channel B: Slot 2->3->4 | context_translation={context_translation_enabled})..."
        )

        def _run_channel_a() -> dict:
            tr_res = None
            tr_full_path: Path | None = None
            tr_cap_path: Path | None = None
            if paper_bundle_path:
                tr_res = run_full_translation_worker(
                    project_root=project_root,
                    paper_bundle_path=paper_bundle_path,
                    translator_candidates=routes["translator"],
                    reviewer_candidates=routes["reviewer"],
                    catalog_source=snapshot.source,
                    allow_over_limit=allow_over_limit,
                    timeout_seconds=max(600, writer_timeout),
                    context_translation_enabled=context_translation_enabled,
                )
                if not tr_res.get("success"):
                    raise RuntimeError(
                        "[Research Engine] Complete translation failed its required gate: "
                        + str(tr_res.get("error"))
                    )
                tr_full_path = Path(tr_res["full_translation_path"])
                tr_cap_path = Path(tr_res["figure_captions_path"])
                if tr_res.get("finalized_after_repairs"):
                    print(
                        f"[Channel A] Translation finalized after 3 repairs (historical Reviewer FAIL preserved); "
                        f"body chunks={tr_res.get('body_chunks')}, caption chunks={tr_res.get('caption_chunks')}."
                    )
                else:
                    print(
                        f"[Channel A] Translation Reviewer PASS; "
                        f"body chunks={tr_res.get('body_chunks')}, "
                        f"caption chunks={tr_res.get('caption_chunks')}."
                    )
            slot1_res = _run_single_writer_slot(
                1,
                bundle_plan[0],
                project_root=project_root,
                target_dir=target_dir,
                routes=routes,
                snapshot=snapshot,
                allow_over_limit=allow_over_limit,
                writer_timeout=writer_timeout,
                paper_bundle_path=paper_bundle_path,
                full_translation_path=tr_full_path,
                translated_captions_path=tr_cap_path,
                figures_cdn_map=figures_cdn_map,
                checkpoint_store=checkpoint_store,
            )
            return {
                "translation": tr_res,
                "full_translation_path": tr_full_path,
                "translated_captions_path": tr_cap_path,
                "slot1_res": slot1_res,
            }

        def _run_channel_b() -> dict[int, dict]:
            slot_results_b: dict[int, dict] = {}
            for s_idx in range(2, len(bundle_plan) + 1):
                slot_results_b[s_idx] = _run_single_writer_slot(
                    s_idx,
                    bundle_plan[s_idx - 1],
                    project_root=project_root,
                    target_dir=target_dir,
                    routes=routes,
                    snapshot=snapshot,
                    allow_over_limit=allow_over_limit,
                    writer_timeout=writer_timeout,
                    paper_bundle_path=None,
                    full_translation_path=None,
                    translated_captions_path=None,
                    figures_cdn_map=None,
                    checkpoint_store=checkpoint_store,
                )
            return slot_results_b

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="wechat_chan") as executor:
            fut_a = executor.submit(_run_channel_a)
            fut_b = executor.submit(_run_channel_b)

            chan_a_out = None
            chan_b_out = None
            err_a: BaseException | None = None
            err_b: BaseException | None = None
            # Wait cleanly for BOTH channels so neither's in-flight disk writes or
            # checkpoints are orphaned when the other channel fails.
            try:
                chan_a_out = fut_a.result()
            except BaseException as exc_a:
                err_a = exc_a
            try:
                chan_b_out = fut_b.result()
            except BaseException as exc_b:
                err_b = exc_b

            if err_a is not None and err_b is not None:
                raise RuntimeError(
                    f"[Dual-Channel Abort] Channel A failed ({err_a}) AND Channel B failed ({err_b})"
                ) from err_a
            if err_a is not None:
                raise err_a
            if err_b is not None:
                raise err_b

        translation_result = chan_a_out["translation"]
        full_translation_path = chan_a_out["full_translation_path"]
        translated_captions_path = chan_a_out["translated_captions_path"]
        if translation_result is not None:
            results["translation"] = translation_result
        results["slots"] = [chan_a_out["slot1_res"]] + [
            chan_b_out[s_idx] for s_idx in range(2, len(bundle_plan) + 1)
        ]
    else:
        if paper_bundle_path:
            translation_result = run_full_translation_worker(
                project_root=project_root,
                paper_bundle_path=paper_bundle_path,
                translator_candidates=routes["translator"],
                reviewer_candidates=routes["reviewer"],
                catalog_source=snapshot.source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=max(600, writer_timeout),
                context_translation_enabled=context_translation_enabled,
            )
            results["translation"] = translation_result
            if not translation_result.get("success"):
                raise RuntimeError(
                    "[Research Engine] Complete translation failed its required gate: "
                    + str(translation_result.get("error"))
                )
            full_translation_path = Path(translation_result["full_translation_path"])
            translated_captions_path = Path(translation_result["figure_captions_path"])
            if translation_result.get("finalized_after_repairs"):
                print(
                    f"[Research Engine] Translation finalized after 3 repairs (historical Reviewer FAIL preserved); "
                    f"body chunks={translation_result.get('body_chunks')}, caption chunks={translation_result.get('caption_chunks')}."
                )
            else:
                print(
                    f"[Research Engine] Translation Reviewer PASS; "
                    f"body chunks={translation_result.get('body_chunks')}, "
                    f"caption chunks={translation_result.get('caption_chunks')}."
                )

        print(f"\n[Orchestrator] Starting resumable sequential generation in {target_dir}...")
        for idx, item in enumerate(bundle_plan, 1):
            slot_res = _run_single_writer_slot(
                idx,
                item,
                project_root=project_root,
                target_dir=target_dir,
                routes=routes,
                snapshot=snapshot,
                allow_over_limit=allow_over_limit,
                writer_timeout=writer_timeout,
                paper_bundle_path=paper_bundle_path,
                full_translation_path=full_translation_path,
                translated_captions_path=translated_captions_path,
                figures_cdn_map=figures_cdn_map,
                checkpoint_store=checkpoint_store,
            )
            results["slots"].append(slot_res)

    results["full_translation_path"] = str(full_translation_path) if full_translation_path else None
    results["translated_captions_path"] = str(translated_captions_path) if translated_captions_path else None
    results["_runtime"] = {
        "snapshot": snapshot,
        "policy": policy,
        "routes": routes,
        "allow_over_limit": allow_over_limit,
        "full_translation_path": full_translation_path,
        "translated_captions_path": translated_captions_path,
    }
    return results


def orchestrate_editor_review(
    *,
    project_root: str,
    bundle_plan: list[dict],
    target_dir: Path,
    writer_bundle_result: dict,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    writer_timeout: int = 360,
    reviewer_timeout: int = 240,
    checkpoint_store=None,
) -> dict:
    """Execute unified Editor Reviewer quality gate & targeted repair loop across converged slots."""
    results = dict(writer_bundle_result)
    rt = results.pop("_runtime", None) or {}
    snapshot = rt.get("snapshot")
    routes = rt.get("routes")
    allow_over_limit = rt.get("allow_over_limit")
    if snapshot is None or routes is None:
        snapshot, policy, routes = _load_runtime_model_routes(project_root)
        allow_over_limit = bool(policy.get("allow_over_limit", False))
    full_translation_path = rt.get("full_translation_path")
    if full_translation_path is None and results.get("full_translation_path"):
        full_translation_path = Path(results["full_translation_path"])
    translated_captions_path = rt.get("translated_captions_path")
    if translated_captions_path is None and results.get("translated_captions_path"):
        translated_captions_path = Path(results["translated_captions_path"])

    # The Reviewer result is reusable only when every reviewed input and the
    # active Reviewer route/prompt version are identical and the exact PASS
    # report still matches its recorded hash.
    REVIEW_PASS = "REVIEW_PASS"
    REVIEW_QUALITY_FAIL = "REVIEW_QUALITY_FAIL"
    REVIEW_OUTPUT_ERROR = "REVIEW_OUTPUT_ERROR"
    REVIEW_RETRY_EXHAUSTED = "REVIEW_RETRY_EXHAUSTED"

    review_report = target_dir / "review_report.md"
    review_manifest_path = target_dir / "review_report.manifest.json"
    review_state_path = target_dir / "review_state.json"

    def _assemble_slot1_caption_contract() -> None:
        if paper_bundle_path is None:
            return
        if translated_captions_path is None or not translated_captions_path.is_file():
            raise RuntimeError("[Figure Caption Assembly] Reviewer cannot start without translated-caption output.")
        slot1_path = target_dir / "slot1.md"
        slot1_manifest_path = target_dir / "slot1.manifest.json"
        captions_source_path = translated_captions_path.parent / "figure_captions_source.md"
        translation_manifest_path = translated_captions_path.parent / "translation_manifest.json"
        translation_review_job_path = translated_captions_path.parent / "translation_review_job.json"
        if not all(path.is_file() for path in (
            slot1_path, captions_source_path, translation_manifest_path, translation_review_job_path,
        )):
            raise RuntimeError("[Figure Caption Assembly] Slot 1 or Translation Reviewer provenance files are missing.")

        bundle = json.loads(paper_bundle_path.read_text(encoding="utf-8"))
        captions_source_bytes = captions_source_path.read_bytes()
        captions_zh_bytes = translated_captions_path.read_bytes()
        translation_manifest_bytes = translation_manifest_path.read_bytes()
        translation_manifest = json.loads(translation_manifest_bytes.decode("utf-8"))
        review_job = json.loads(translation_review_job_path.read_text(encoding="utf-8"))
        review_shard_dir = translated_captions_path.parent / "review_shards"
        is_three_round_finalized = (
            translation_manifest.get("finalization_status") == _TRANSLATION_FINALIZATION_STATUS
        )
        translation_review_shards = None
        if is_three_round_finalized:
            finalization_proof = translation_manifest.get("finalization_proof") or {}
            review_proof = finalization_proof.get("review") or {}
            archive_raw = str(review_proof.get("shard_archive") or "")
            archive_rel = Path(archive_raw)
            if not archive_raw or archive_rel.is_absolute() or ".." in archive_rel.parts:
                raise RuntimeError("[Figure Caption Assembly] Finalized Reviewer shard archive path is invalid.")
            archive_dir = (translated_captions_path.parent / archive_rel).resolve()
            if translated_captions_path.parent.resolve() not in archive_dir.parents or not archive_dir.is_dir():
                raise RuntimeError("[Figure Caption Assembly] Finalized Reviewer shard archive is missing or outside translation output.")
            translation_review_shards = {
                path.name: path.read_bytes()
                for path in archive_dir.glob("*.md")
                if path.is_file()
            }
            observed_review_shards = {
                name: _sha256_bytes(raw) for name, raw in translation_review_shards.items()
            }
        else:
            observed_review_shards = {
                path.name: _sha256_bytes(path.read_bytes())
                for path in review_shard_dir.glob("*.md")
                if path.is_file()
            } if review_shard_dir.is_dir() else {}
        if (
            not observed_review_shards
            or observed_review_shards != review_job.get("shard_sha256")
            or observed_review_shards != translation_manifest.get("review_shard_sha256")
        ):
            expected_kind = "archived third-round Reviewer shards" if is_three_round_finalized else "current Reviewer shards"
            raise RuntimeError(
                f"[Figure Caption Assembly] {expected_kind} do not match the exact historical Translation Reviewer job."
            )
        review_path = Path(str(translation_manifest.get("review_path") or (translated_captions_path.parent / "translation_review.md")))
        if not review_path.is_file():
            raise RuntimeError("[Figure Caption Assembly] Historical Translation Reviewer report is missing.")
        review_bytes = review_path.read_bytes()
        review_text = review_bytes.decode("utf-8", errors="replace")

        from scripts.figure_caption_contract import (
            assemble_slot1_figure_captions,
            build_approved_figure_caption_map,
            ensure_slot1_authentic_metadata_card,
        )
        full_translation_bytes = None
        if is_three_round_finalized:
            finalized_body_path = translated_captions_path.parent / "full_translation.md"
            if not finalized_body_path.is_file():
                raise RuntimeError("[Figure Caption Assembly] Finalized full-translation asset is missing.")
            full_translation_bytes = finalized_body_path.read_bytes()
        approved_caption_map = build_approved_figure_caption_map(
            captions_source_bytes.decode("utf-8", errors="replace"),
            captions_zh_bytes.decode("utf-8", errors="replace"),
            list(bundle.get("figures") or []),
            translation_manifest=translation_manifest,
            captions_source_bytes=captions_source_bytes,
            captions_zh_bytes=captions_zh_bytes,
            translation_review_text=review_text,
            translation_review_bytes=review_bytes,
            translation_review_job=review_job,
            full_translation_bytes=full_translation_bytes,
            translation_review_shards=translation_review_shards,
        )

        original = slot1_path.read_text(encoding="utf-8", errors="replace")
        assembly_diagnostics: list[dict[str, Any]] = []
        assembled = assemble_slot1_figure_captions(
            original, bundle, approved_caption_map, figures_cdn_map or {},
            diagnostics=assembly_diagnostics,
        )
        assembled = ensure_slot1_authentic_metadata_card(assembled, bundle.get("meta"))
        if assembled != original:
            _atomic_write_text(slot1_path, assembled)
        if not slot1_manifest_path.is_file():
            raise RuntimeError("[Figure Caption Assembly] Slot 1 manifest is missing; cannot bind assembled output hash.")
        slot_manifest = json.loads(slot1_manifest_path.read_text(encoding="utf-8"))
        slot_manifest["output_sha256"] = _sha256_bytes(slot1_path.read_bytes())
        previous_assembly = slot_manifest.get("figure_caption_assembly")
        previous_diagnostics = (
            previous_assembly.get("diagnostics", [])
            if isinstance(previous_assembly, dict)
            else []
        )
        diagnostic_by_key = {}
        for item in [*previous_diagnostics, *assembly_diagnostics]:
            if isinstance(item, dict):
                key = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                diagnostic_by_key[key] = item
        assembly_record = {
            "assembly_mode": (
                "translation-three-round-finalized-data-map"
                if is_three_round_finalized else "translation-review-approved-data-map"
            ),
            "translation_review_status": translation_manifest.get("review_status"),
            "translation_finalization_status": translation_manifest.get("finalization_status"),
            "figure_ids": list(approved_caption_map),
            "translation_manifest_sha256": _sha256_bytes(translation_manifest_bytes),
            "translation_review_sha256": _sha256_bytes(review_bytes),
            "captions_sha256": _sha256_bytes(captions_zh_bytes),
            "cdn_urls_sha256": _sha256_bytes(json.dumps(
                {str(fid): figures_cdn_map[fid] for fid in approved_caption_map},
                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")),
        }
        if diagnostic_by_key:
            assembly_record["diagnostics"] = list(diagnostic_by_key.values())
        slot_manifest["figure_caption_assembly"] = assembly_record
        _atomic_write_json(slot1_manifest_path, slot_manifest)

    def _slot_sha256(slot_idx: int) -> str:
        p = target_dir / f"slot{slot_idx}.md"
        return _sha256_bytes(p.read_bytes()) if p.is_file() else ""

    def _parse_reviewer_output(
        res: dict,
        report_path: Path,
        slot_count: int,
        expected_attempt_id: str | None = None,
        expected_hashes: dict[str, str] | None = None,
    ) -> tuple[str, str, dict[int, list[str]], str]:
        json_path = report_path.parent / "review_report.json"
        if not res.get("success") or (not json_path.is_file() and not report_path.is_file()):
            return REVIEW_OUTPUT_ERROR, "WORKER_OR_MISSING_REPORT", {}, ""
        raw_text = (
            json_path.read_text(encoding="utf-8", errors="replace")
            if json_path.is_file()
            else report_path.read_text(encoding="utf-8", errors="replace")
        )
        if not raw_text.strip():
            return REVIEW_OUTPUT_ERROR, "EMPTY_REPORT", {}, raw_text
        parsed = parse_structured_review_json(
            raw_text,
            expected_attempt_id=expected_attempt_id,
            expected_hashes=expected_hashes,
            slot_count=slot_count,
        )
        status = parsed["status"]
        if status == "VALID_PASS":
            return REVIEW_PASS, "VALID_PASS", {}, raw_text
        if status == "VALID_FAIL":
            return REVIEW_QUALITY_FAIL, "VALID_FAIL", parsed["slot_issues"], raw_text
        return REVIEW_OUTPUT_ERROR, status, {}, raw_text

    def _load_or_init_review_state() -> dict:
        if review_state_path.is_file():
            try:
                data = json.loads(review_state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("slots"), dict):
                    return data
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        return {
            "schema_version": 1,
            "pipeline_run_id": target_dir.name,
            "overall_status": "PENDING",
            "reviewer_output_retries": 0,
            "writer_repair_retries": 0,
            "slots": {},
            "history": [],
        }

    def _compute_review_inputs_and_sig() -> tuple[dict, str]:
        inputs = {
            "prompt_version": "wechat-review-v3",
            "reviewer_models": [item["model_id"] for item in routes["reviewer"]],
            "slot_outputs": [
                {
                    "slot": idx,
                    "markdown_sha256": _sha256_bytes((target_dir / f"slot{idx}.md").read_bytes()),
                    "writer_manifest_sha256": _sha256_bytes((target_dir / f"slot{idx}.manifest.json").read_bytes()),
                }
                for idx in range(1, len(bundle_plan) + 1)
            ],
            "translation_manifest_sha256": None,
        }
        if paper_bundle_path:
            translation_manifest = paper_bundle_path.parent.parent / "translation" / "translation_manifest.json"
            if translation_manifest.is_file():
                inputs["translation_manifest_sha256"] = _sha256_bytes(translation_manifest.read_bytes())
        sig = _sha256_bytes(
            json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        return inputs, sig

    def _ensure_slot1_caption_contract_with_auto_repair(max_repairs: int = 2) -> None:
        """Validate Slot-1 figure caption contract; if Writer omitted a FIGURE_ID slot,
        automatically archive the defective draft and re-dispatch Slot-1 Writer with exact feedback."""
        for repair_attempt in range(max_repairs + 1):
            try:
                _assemble_slot1_caption_contract()
                return
            except ValueError as exc:
                err_msg = str(exc)
                is_missing_fig_slot = (
                    "FIGURE_ID" in err_msg
                    and (
                        "caption slot" in err_msg
                        or "figure reference" in err_msg
                        or "FIGURE_CAPTION_SLOT" in err_msg
                    )
                )
                if not is_missing_fig_slot or repair_attempt >= max_repairs or not bundle_plan:
                    raise
                slot1_file = target_dir / "slot1.md"
                slot1_manifest_path = target_dir / "slot1.manifest.json"
                existing_md = slot1_file.read_text(encoding="utf-8", errors="replace") if slot1_file.is_file() else ""
                backup_path = target_dir / f"slot1.caption_contract_fail.attempt{repair_attempt + 1}.md"
                if existing_md:
                    _atomic_write_text(backup_path, existing_md)
                print(
                    f"  [Slot1 图注契约自愈] 第 {repair_attempt + 1}/{max_repairs} 次检测到漏图注槽位 ({err_msg})，"
                    f"已备份残缺稿至 {backup_path.name}，自动带错重生成 Slot 1（复用翻译缓存）..."
                )
                item1 = bundle_plan[0]
                base_slot_sig = _slot_cache_signature(
                    item1,
                    paper_bundle_path,
                    full_translation_path,
                    translated_captions_path,
                    figures_cdn_map,
                    [candidate["model_id"] for candidate in routes["writer"]],
                )
                repair_sig = _sha256_bytes(
                    f"{base_slot_sig}:caption_contract_fix:{repair_attempt + 1}:{_sha256_bytes(err_msg.encode('utf-8'))}".encode("utf-8")
                )
                findings = (
                    f"- [BLOCKER 图注槽位校验失败] {err_msg}\n"
                    "- 必须为正文中引用到的每一张论文配图（以及全部标准图）补全对应的 `<!-- FIGURE_CAPTION_SLOT: N -->` 独立占位槽位，严禁遗漏任何已引用的 FIGURE_ID。"
                )
                writer_res = run_free_writer_worker(
                    project_root,
                    item1,
                    slot1_file,
                    model_candidates=routes["writer"],
                    catalog_source=snapshot.source,
                    allow_over_limit=allow_over_limit,
                    paper_bundle_path=paper_bundle_path,
                    figures_cdn_map=figures_cdn_map,
                    full_translation_path=full_translation_path,
                    translated_captions_path=translated_captions_path,
                    timeout_seconds=writer_timeout,
                    resume_signature=repair_sig,
                    reviewer_feedback_context={
                        "findings": findings,
                        "existing_markdown": existing_md,
                    },
                )
                if not writer_res.get("success") or not slot1_file.is_file():
                    raise RuntimeError(
                        f"[Slot1 图注契约自愈失败] 自动重生成 Slot 1 未成功 ({writer_res.get('error')}); 原始错误: {err_msg}"
                    ) from exc
                if slot1_manifest_path.is_file():
                    try:
                        sm = json.loads(slot1_manifest_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError, json.JSONDecodeError):
                        sm = {}
                else:
                    sm = {}
                sm.update({
                    "slot": 1,
                    "input_signature": repair_sig,
                    "output_sha256": _sha256_bytes(slot1_file.read_bytes()),
                    "model_id": writer_res.get("model"),
                    "job_id": writer_res.get("job_id"),
                    "caption_contract_repair_attempt": repair_attempt + 1,
                })
                _atomic_write_json(slot1_manifest_path, sm)

    _ensure_slot1_caption_contract_with_auto_repair()
    review_inputs, review_signature = _compute_review_inputs_and_sig()
    review_reused = False
    review_manifest = {}
    if review_report.is_file() and review_manifest_path.is_file():
        try:
            review_manifest = json.loads(review_manifest_path.read_text(encoding="utf-8"))
            verdicts = re.findall(
                r"(?im)^\s*AUDIT_STATUS:\s*(PASS|FAIL)\s*$",
                review_report.read_text(encoding="utf-8", errors="replace"),
            )
            review_reused = (
                review_manifest.get("input_signature") == review_signature
                and review_manifest.get("output_sha256") == _sha256_bytes(review_report.read_bytes())
                and review_manifest.get("validation_status") == "AUDIT_PASS"
                and verdicts == ["PASS"]
            )
        except (OSError, ValueError, json.JSONDecodeError):
            review_reused = False

    article_review_recoveries = 0
    reviewer_output_retries = 0
    writer_repair_retries = 0
    final_review_status = REVIEW_PASS if review_reused else "PENDING"
    review_state = _load_or_init_review_state()
    if review_reused:
        print("[Orchestrator] Reusing hash-verified Reviewer PASS; no duplicate Reviewer job.")
        rev_res = {
            "success": True, "job_id": review_manifest.get("job_id", "cached_disk"),
            "model": review_manifest.get("model_id"), "terminal_state": "completed",
            "report_file": str(review_report), "usage": {}, "reused_cache": True,
            "review_status": REVIEW_PASS,
        }
    else:
        try:
            max_article_repair_rounds = max(0, int(os.environ.get("WECHAT_ARTICLE_REVIEW_MAX_ROUNDS", "2")))
        except ValueError:
            max_article_repair_rounds = 2
        try:
            max_output_retries = max(0, int(os.environ.get("WECHAT_REVIEWER_OUTPUT_MAX_RETRIES", "2")))
        except ValueError:
            max_output_retries = 2

        rev_res = {"success": False, "error": "Reviewer did not run."}
        attempt_idx = 0
        while True:
            attempt_idx += 1
            _ensure_slot1_caption_contract_with_auto_repair()
            review_inputs, review_signature = _compute_review_inputs_and_sig()
            print(f"\n[Orchestrator] Dispatching Reviewer for quality assurance (attempt {attempt_idx}, output_retries={reviewer_output_retries}, quality_repairs={writer_repair_retries})...")
            attempt_review_sig = _sha256_bytes(
                f"{review_signature}:output_retry:{reviewer_output_retries}".encode("utf-8")
            )
            rev_res = run_free_reviewer_worker(
                project_root, target_dir,
                model_candidates=routes["reviewer"],
                catalog_source=snapshot.source,
                allow_over_limit=allow_over_limit,
                timeout_seconds=reviewer_timeout,
                resume_signature=attempt_review_sig,
            )
            status, parser_status, slot_issues, report_text = _parse_reviewer_output(
                rev_res, review_report, len(bundle_plan)
            )
            now_iso = datetime.now().isoformat()
            raw_report_sha = _sha256_bytes(report_text.encode("utf-8")) if report_text else None

            if status == REVIEW_OUTPUT_ERROR:
                err_report_path = target_dir / f"review_report.attempt{attempt_idx}.output_error.md"
                if report_text:
                    _atomic_write_text(err_report_path, report_text)
                review_state["history"].append({
                    "round": attempt_idx,
                    "attempt_type": "reviewer_audit",
                    "timestamp": now_iso,
                    "model_id": rev_res.get("model"),
                    "job_id": rev_res.get("job_id"),
                    "raw_report_path": str(err_report_path) if report_text else None,
                    "raw_report_sha256": raw_report_sha,
                    "parser_status": parser_status,
                    "final_status": REVIEW_OUTPUT_ERROR,
                    "affected_slots": [],
                })
                if reviewer_output_retries < max_output_retries:
                    reviewer_output_retries += 1
                    review_state["reviewer_output_retries"] = reviewer_output_retries
                    review_state["overall_status"] = REVIEW_OUTPUT_ERROR
                    _atomic_write_json(review_state_path, review_state)
                    print(f"  [文章审核闭环] Reviewer 输出异常 ({parser_status})，不重写文章，仅重试 Reviewer ({reviewer_output_retries}/{max_output_retries})...")
                    continue
                final_review_status = REVIEW_RETRY_EXHAUSTED
                review_state["overall_status"] = REVIEW_RETRY_EXHAUSTED
                _atomic_write_json(review_state_path, review_state)
                break

            if status == REVIEW_PASS:
                for idx in range(1, len(bundle_plan) + 1):
                    review_state["slots"][str(idx)] = {
                        "slot": idx,
                        "article_path": str(target_dir / f"slot{idx}.md"),
                        "article_sha256": _slot_sha256(idx),
                        "status": REVIEW_PASS,
                        "finding_ids": [],
                        "round": attempt_idx,
                        "model_id": rev_res.get("model"),
                        "job_id": rev_res.get("job_id"),
                        "report_path": str(review_report),
                        "report_sha256": raw_report_sha,
                        "updated_at": now_iso,
                    }
                review_state["overall_status"] = REVIEW_PASS
                review_state["history"].append({
                    "round": attempt_idx,
                    "attempt_type": "reviewer_audit",
                    "timestamp": now_iso,
                    "model_id": rev_res.get("model"),
                    "job_id": rev_res.get("job_id"),
                    "raw_report_path": str(review_report),
                    "raw_report_sha256": raw_report_sha,
                    "parser_status": parser_status,
                    "final_status": REVIEW_PASS,
                    "affected_slots": [],
                })
                _atomic_write_json(review_state_path, review_state)
                _atomic_write_json(
                    review_manifest_path,
                    {
                        "input_signature": review_signature,
                        "output_sha256": _sha256_bytes(review_report.read_bytes()),
                        "prompt_version": "wechat-review-v3",
                        "model_id": rev_res.get("model"), "job_id": rev_res.get("job_id"),
                        "validation_status": "AUDIT_PASS",
                        "inputs": review_inputs,
                    },
                )
                (target_dir / "review_report.md.job.json").unlink(missing_ok=True)
                final_review_status = REVIEW_PASS
                break

            # status == REVIEW_QUALITY_FAIL
            fail_report_path = target_dir / f"review_report.round{writer_repair_retries + 1}.fail.md"
            _atomic_write_text(fail_report_path, report_text)
            # The completed Reviewer job still claims the fixed report path;
            # release that claim to the archived round copy so the repaired
            # article can get a fresh Reviewer job without overwriting evidence.
            released_result_claims = core.release_completed_job_result_claims(
                project_root, review_report,
                archived_result_path=fail_report_path,
                expected_sha256=raw_report_sha,
            )
            if released_result_claims:
                print(f"  [Reviewer 路径释放] 已归档并释放 {len(released_result_claims)} 个已完成 Reviewer job 的报告路径占用。")
            for idx in range(1, len(bundle_plan) + 1):
                if idx in slot_issues:
                    review_state["slots"][str(idx)] = {
                        "slot": idx,
                        "article_path": str(target_dir / f"slot{idx}.md"),
                        "article_sha256": _slot_sha256(idx),
                        "status": REVIEW_QUALITY_FAIL,
                        "finding_ids": [ln[:80] for ln in slot_issues[idx][:5]],
                        "round": attempt_idx,
                        "model_id": rev_res.get("model"),
                        "job_id": rev_res.get("job_id"),
                        "report_path": str(fail_report_path),
                        "report_sha256": raw_report_sha,
                        "updated_at": now_iso,
                    }
                else:
                    review_state["slots"][str(idx)] = {
                        "slot": idx,
                        "article_path": str(target_dir / f"slot{idx}.md"),
                        "article_sha256": _slot_sha256(idx),
                        "status": REVIEW_PASS,
                        "finding_ids": [],
                        "round": attempt_idx,
                        "model_id": rev_res.get("model"),
                        "job_id": rev_res.get("job_id"),
                        "report_path": str(fail_report_path),
                        "report_sha256": raw_report_sha,
                        "updated_at": now_iso,
                    }

            review_state["history"].append({
                "round": attempt_idx,
                "attempt_type": "reviewer_audit",
                "timestamp": now_iso,
                "model_id": rev_res.get("model"),
                "job_id": rev_res.get("job_id"),
                "raw_report_path": str(fail_report_path),
                "raw_report_sha256": raw_report_sha,
                "parser_status": parser_status,
                "final_status": REVIEW_QUALITY_FAIL,
                "affected_slots": sorted(slot_issues.keys()),
            })

            if writer_repair_retries >= max_article_repair_rounds:
                final_review_status = REVIEW_RETRY_EXHAUSTED
                review_state["overall_status"] = REVIEW_RETRY_EXHAUSTED
                _atomic_write_json(review_state_path, review_state)
                break

            writer_repair_retries += 1
            article_review_recoveries += 1
            review_state["writer_repair_retries"] = writer_repair_retries
            review_state["overall_status"] = REVIEW_QUALITY_FAIL
            _atomic_write_json(review_state_path, review_state)
            print(
                f"  [文章审核闭环] 第 {writer_repair_retries} 轮总编审核返回 FAIL，定位到篇目={sorted(slot_issues.keys())}，开始定向修复..."
            )
            repaired_any = False
            before_hashes = {}
            after_hashes = {}
            max_article_slot_rebuilds = 1
            slot_rebuild_counts: dict[int, int] = review_state.setdefault("slot_rebuild_counts", {})
            for s_idx, issue_lines in sorted(slot_issues.items()):
                if not (1 <= s_idx <= len(bundle_plan)):
                    continue
                if not issue_lines:
                    # Defensive guard: never dispatch repair for a slot without concrete negative findings
                    continue
                item = bundle_plan[s_idx - 1]
                slot_file = target_dir / f"slot{s_idx}.md"
                slot_manifest_path = target_dir / f"slot{s_idx}.manifest.json"
                req = 1500 if s_idx == 1 else 1000
                existing_md = slot_file.read_text(encoding="utf-8", errors="replace") if slot_file.is_file() else ""
                before_hash = _slot_sha256(s_idx)
                before_hashes[str(s_idx)] = before_hash
                base_slot_sig = _slot_cache_signature(
                    item,
                    paper_bundle_path if s_idx == 1 else None,
                    full_translation_path if s_idx == 1 else None,
                    translated_captions_path if s_idx == 1 else None,
                    figures_cdn_map if s_idx == 1 else None,
                    [candidate["model_id"] for candidate in routes["writer"]],
                )
                findings_text = "\n".join(f"- {ln}" for ln in issue_lines)
                repair_slot_sig = _sha256_bytes(
                    f"{base_slot_sig}:review_fix:{writer_repair_retries}:{_sha256_bytes(findings_text.encode('utf-8'))}".encode("utf-8")
                )
                writer_res = run_free_writer_worker(
                    project_root, item, slot_file,
                    model_candidates=routes["writer"],
                    catalog_source=snapshot.source,
                    allow_over_limit=allow_over_limit,
                    paper_bundle_path=paper_bundle_path if s_idx == 1 else None,
                    figures_cdn_map=figures_cdn_map if s_idx == 1 else None,
                    full_translation_path=full_translation_path if s_idx == 1 else None,
                    translated_captions_path=translated_captions_path if s_idx == 1 else None,
                    timeout_seconds=writer_timeout,
                    resume_signature=repair_slot_sig,
                    reviewer_feedback_context={
                        "findings": findings_text,
                        "existing_markdown": existing_md,
                    },
                )
                repaired_text = slot_file.read_text(encoding="utf-8") if slot_file.is_file() else ""
                repaired_chars = count_chinese_chars(repaired_text) if repaired_text else 0
                after_hash = _slot_sha256(s_idx)
                repair_outcome = "REPAIR_SUCCESS"
                if not writer_res.get("success") or not slot_file.is_file():
                    repair_outcome = "REPAIR_FAILED"
                elif repaired_chars < req or "# " not in repaired_text or re.search(r"\{\{FIG\d+_URL\}\}", repaired_text):
                    repair_outcome = "REPAIR_INVALID"
                elif after_hash == before_hash:
                    repair_outcome = "REPAIR_UNCHANGED"

                if repair_outcome != "REPAIR_SUCCESS":
                    used_rebuilds = int(slot_rebuild_counts.get(s_idx, 0) or 0)
                    if used_rebuilds >= max_article_slot_rebuilds:
                        review_state["slots"][str(s_idx)]["status"] = "REVIEW_RETRY_EXHAUSTED"
                        review_state["slots"][str(s_idx)]["repair_status"] = repair_outcome
                        review_state["overall_status"] = REVIEW_RETRY_EXHAUSTED
                        _atomic_write_json(review_state_path, review_state)
                        raise RuntimeError(
                            f"[Article Review Repair Exhausted] Slot {s_idx} ended in {repair_outcome} "
                            f"after {used_rebuilds} article rebuild(s) (hash={after_hash})."
                        )
                    # Trigger Stage 6 Article-Content Slot Rebuild preserving original topic, source, PDF, and assets
                    slot_rebuild_counts[s_idx] = used_rebuilds + 1
                    review_state["slots"][str(s_idx)]["status"] = "ARTICLE_SLOT_REBUILD"
                    review_state["slots"][str(s_idx)]["repair_status"] = repair_outcome
                    review_state["history"].append({
                        "round": writer_repair_retries,
                        "attempt_type": "article_slot_rebuild",
                        "slot": s_idx,
                        "reason": repair_outcome,
                        "before_hash": before_hash,
                        "timestamp": datetime.now().isoformat(),
                    })
                    _atomic_write_json(review_state_path, review_state)
                    rebuild_sig = _sha256_bytes(
                        f"{base_slot_sig}:article_slot_rebuild:{used_rebuilds + 1}".encode("utf-8")
                    )
                    writer_res = run_free_writer_worker(
                        project_root, item, slot_file,
                        model_candidates=routes["writer"],
                        catalog_source=snapshot.source,
                        allow_over_limit=allow_over_limit,
                        paper_bundle_path=paper_bundle_path if s_idx == 1 else None,
                        figures_cdn_map=figures_cdn_map if s_idx == 1 else None,
                        full_translation_path=full_translation_path if s_idx == 1 else None,
                        translated_captions_path=translated_captions_path if s_idx == 1 else None,
                        timeout_seconds=writer_timeout,
                        resume_signature=rebuild_sig,
                        reviewer_feedback_context=None,
                    )
                    if not writer_res.get("success") or not slot_file.is_file():
                        review_state["slots"][str(s_idx)]["status"] = "REVIEW_RETRY_EXHAUSTED"
                        review_state["overall_status"] = REVIEW_RETRY_EXHAUSTED
                        _atomic_write_json(review_state_path, review_state)
                        raise RuntimeError(
                            f"[Article Slot Rebuild Failed] Slot {s_idx} rebuild failed: {writer_res.get('error')}"
                        )
                    repaired_text = slot_file.read_text(encoding="utf-8")
                    repaired_chars = count_chinese_chars(repaired_text)
                    if repaired_chars < req or "# " not in repaired_text or re.search(r"\{\{FIG\d+_URL\}\}", repaired_text):
                        review_state["slots"][str(s_idx)]["status"] = "REVIEW_RETRY_EXHAUSTED"
                        review_state["overall_status"] = REVIEW_RETRY_EXHAUSTED
                        _atomic_write_json(review_state_path, review_state)
                        raise RuntimeError(
                            f"[Article Slot Rebuild Invalid] Slot {s_idx} failed deterministic validation after rebuild "
                            f"(chars={repaired_chars}, required={req})."
                        )
                    after_hash = _slot_sha256(s_idx)

                after_hashes[str(s_idx)] = after_hash
                _atomic_write_json(
                    slot_manifest_path,
                    {
                        "slot": s_idx, "input_signature": repair_slot_sig,
                        "output_sha256": after_hash,
                        "prompt_version": WRITER_PROMPT_VERSION,
                        "model_id": writer_res.get("model"), "job_id": writer_res.get("job_id"),
                        "remote_job_state": writer_res.get("terminal_state"),
                        "artifact_state": writer_res.get("artifact_state", "ARTIFACT_READY_CONFIRMED"),
                        "validation_status": "WRITER_OUTPUT_VALID",
                        "chinese_char_count": repaired_chars,
                        "review_repair_round": writer_repair_retries,
                        "source_metadata": _extract_slot_source_metadata(item),
                    },
                )
                if writer_res.get("terminal_state") == "completed":
                    (target_dir / f"slot{s_idx}.md.job.json").unlink(missing_ok=True)
                if s_idx - 1 < len(results["slots"]):
                    results["slots"][s_idx - 1] = writer_res
                if checkpoint_store:
                    checkpoint_store.checkpoint_article_stage(
                        s_idx, "WRITER", "COMPLETED", repair_slot_sig,
                        [slot_file, slot_manifest_path],
                        {"job_id": writer_res.get("job_id"), "model_id": writer_res.get("model"),
                         "review_repair_round": writer_repair_retries},
                    )
                # Invalidate only the modified slot's verdict; unmodified slots keep their PASS.
                review_state["slots"][str(s_idx)]["status"] = "PENDING"
                review_state["slots"][str(s_idx)]["article_sha256"] = after_hash
                repaired_any = True
            review_state["history"].append({
                "round": writer_repair_retries,
                "attempt_type": "writer_repair",
                "timestamp": datetime.now().isoformat(),
                "affected_slots": sorted(slot_issues.keys()),
                "before_hashes": before_hashes,
                "after_hashes": after_hashes,
            })
            _atomic_write_json(review_state_path, review_state)
            if not repaired_any:
                break

    if isinstance(rev_res, dict):
        rev_res["review_status"] = final_review_status
        rev_res["reviewer_output_retries"] = reviewer_output_retries
        rev_res["writer_repair_retries"] = writer_repair_retries

    results["reviewer"] = rev_res
    results["reviewer"]["reused_cache"] = review_reused
    results["reviewer"]["review_recovery_rounds"] = article_review_recoveries
    translation_rec = int((results.get("translation") or {}).get("recovery_count") or 0)
    writer_rec = sum(int(s.get("recovery_count") or 0) for s in results["slots"] if isinstance(s, dict))
    reviewer_rec = (int(rev_res.get("recovery_count") or 0) if isinstance(rev_res, dict) else 0) + article_review_recoveries
    results["recovery_count"] = translation_rec + writer_rec + reviewer_rec
    results["recovery_details"] = {
        "translation_recoveries": translation_rec,
        "writer_recoveries": writer_rec,
        "reviewer_recoveries": reviewer_rec,
    }
    return results


def orchestrate_daily_bundle(
    project_root: str,
    bundle_plan: list[dict],
    target_dir: Path,
    paper_bundle_path: Path | None = None,
    figures_cdn_map: dict[int, str] | None = None,
    writer_timeout: int = 360,
    reviewer_timeout: int = 240,
    checkpoint_store=None,
    context_translation_enabled: bool = False,
    dual_channel_enabled: bool = False,
    pre_review_validator: Callable[[dict, Path], None] | None = None,
) -> dict:
    """Backward-compatible full orchestrator: Writers/Translation -> optional pre-review validator -> Editor Reviewer."""
    writer_results = orchestrate_writers_and_translation(
        project_root=project_root,
        bundle_plan=bundle_plan,
        target_dir=target_dir,
        paper_bundle_path=paper_bundle_path,
        figures_cdn_map=figures_cdn_map,
        writer_timeout=writer_timeout,
        checkpoint_store=checkpoint_store,
        context_translation_enabled=context_translation_enabled,
        dual_channel_enabled=dual_channel_enabled,
    )
    if pre_review_validator is not None:
        pre_review_validator(writer_results, target_dir)
    return orchestrate_editor_review(
        project_root=project_root,
        bundle_plan=bundle_plan,
        target_dir=target_dir,
        writer_bundle_result=writer_results,
        paper_bundle_path=paper_bundle_path,
        figures_cdn_map=figures_cdn_map,
        writer_timeout=writer_timeout,
        reviewer_timeout=reviewer_timeout,
        checkpoint_store=checkpoint_store,
    )

