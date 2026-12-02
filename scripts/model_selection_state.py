from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
DEFAULT_TTL_DAYS = 30
MAX_STATE_BYTES = 1024 * 1024
MAX_RECORDS = 256
_RECORD_FIELDS = {
    "schema_version",
    "role",
    "task_scope",
    "profile_scope",
    "model_id",
    "last_success_at",
    "success_count",
    "verification_category",
    "catalog_snapshot_sha256",
    "policy_fingerprint",
}

_ALLOWED_ROLES = {"translator", "writer", "reviewer"}
_ALLOWED_VERIFICATIONS = {
    "translator": {"translator_pdf_text_validation_artifact_provenance"},
    "writer": {"writer_artifact_receipt_content_structure"},
    "reviewer": {
        "reviewer_translation_report_validation",
        "reviewer_structured_report_hash_validation",
    },
}
_SCOPE_RE = re.compile(r"[^A-Za-z0-9._:-]+")

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: str | None = None) -> datetime:
    if value is None:
        return _now_utc()
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _scope_value(value: Any, default: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    safe = _SCOPE_RE.sub("_", raw)[:96].strip("._:-")
    return safe or default


def _state_paths(project_root: str | Path) -> tuple[Path, Path]:
    root = Path(project_root).resolve()
    state_path = root / "data" / "runtime" / "opencode" / "model_selection_state.json"
    return state_path, state_path.with_suffix(".lock")


def _scope_key(role: str, task_scope: str, profile_scope: str) -> str:
    return "|".join((role, task_scope, profile_scope))


def _thread_lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(str(path.resolve()))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


@contextmanager
def _cross_process_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock_for(lock_path):
        with lock_path.open("a+b") as stream:
            if os.name == "nt":
                import msvcrt

                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"\0")
                    stream.flush()
                deadline = time.monotonic() + 20.0
                while True:
                    try:
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _empty_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "updated_at": None, "records": {}}


def _read_state(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
            return _empty_state()
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return _empty_state()
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return _empty_state()
    records = payload.get("records")
    if not isinstance(records, dict):
        return _empty_state()
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": payload.get("updated_at"),
        "records": {
            str(key): {
                field: value[field]
                for field in _RECORD_FIELDS
                if field in value
            }
            for key, value in records.items()
            if isinstance(key, str) and isinstance(value, dict)
        },
    }


def _fresh_record(
    record: Any,
    *,
    role: str,
    task_scope: str,
    profile_scope: str,
    now: datetime,
    ttl_days: int,
) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    if (
        record.get("role") != role
        or record.get("task_scope") != task_scope
        or record.get("profile_scope") != profile_scope
        or record.get("schema_version") != SCHEMA_VERSION
    ):
        return None
    model_id = record.get("model_id")
    if not isinstance(model_id, str) or "/" not in model_id or any(ch.isspace() for ch in model_id):
        return None
    if record.get("verification_category") not in _ALLOWED_VERIFICATIONS.get(role, set()):
        return None
    try:
        last_success = _timestamp(record.get("last_success_at"))
    except (TypeError, ValueError, OverflowError):
        return None
    age = now - last_success
    if age < timedelta(minutes=-5) or age > timedelta(days=max(1, ttl_days)):
        return None
    success_count = record.get("success_count")
    if isinstance(success_count, bool) or not isinstance(success_count, int) or success_count < 1:
        return None
    return dict(record)


def load_success_preference(
    project_root: str | Path,
    *,
    role: str,
    task_scope: str,
    profile_scope: str = "default",
    ttl_days: int = DEFAULT_TTL_DAYS,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    role_value = _scope_value(role, "")
    if role_value not in _ALLOWED_ROLES:
        return None
    task_value = _scope_value(task_scope, "")
    profile_value = _scope_value(profile_scope, "default")
    if not task_value:
        return None
    state_path, _lock_path = _state_paths(project_root)
    state = _read_state(state_path)
    key = _scope_key(role_value, task_value, profile_value)
    return _fresh_record(
        state["records"].get(key),
        role=role_value,
        task_scope=task_value,
        profile_scope=profile_value,
        now=now or _now_utc(),
        ttl_days=ttl_days,
    )


def _atomic_write_state(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            try:
                directory_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def record_model_success(
    project_root: str | Path,
    *,
    role: str,
    task_scope: str,
    model_id: str,
    verification_category: str,
    verified: bool,
    enabled: bool = True,
    profile_scope: str = "default",
    catalog_snapshot_sha256: str | None = None,
    policy_fingerprint: str | None = None,
    timestamp: str | None = None,
) -> bool:
    """Remember a provider-qualified model only after an explicit business-quality gate."""
    role_value = _scope_value(role, "")
    task_value = _scope_value(task_scope, "")
    profile_value = _scope_value(profile_scope, "default")
    model_value = str(model_id or "").strip()
    if (
        enabled is not True
        or verified is not True
        or role_value not in _ALLOWED_ROLES
        or not task_value
        or "/" not in model_value
        or any(ch.isspace() for ch in model_value)
        or verification_category not in _ALLOWED_VERIFICATIONS.get(role_value, set())
    ):
        return False
    try:
        success_at = _timestamp(timestamp)
    except (TypeError, ValueError, OverflowError):
        return False
    state_path, lock_path = _state_paths(project_root)
    key = _scope_key(role_value, task_value, profile_value)
    try:
        with _cross_process_lock(lock_path):
            state = _read_state(state_path)
            records = state["records"]
            old = _fresh_record(
                records.get(key),
                role=role_value,
                task_scope=task_value,
                profile_scope=profile_value,
                now=success_at,
                ttl_days=DEFAULT_TTL_DAYS,
            )
            success_count = (
                int(old.get("success_count", 0)) + 1
                if old and old.get("model_id") == model_value
                else 1
            )
            records[key] = {
                "schema_version": SCHEMA_VERSION,
                "role": role_value,
                "task_scope": task_value,
                "profile_scope": profile_value,
                "model_id": model_value,
                "last_success_at": success_at.isoformat(timespec="seconds"),
                "success_count": success_count,
                "verification_category": verification_category,
                "catalog_snapshot_sha256": (
                    catalog_snapshot_sha256
                    if isinstance(catalog_snapshot_sha256, str)
                    and re.fullmatch(r"[0-9a-fA-F]{64}", catalog_snapshot_sha256)
                    else None
                ),
                "policy_fingerprint": (
                    policy_fingerprint
                    if isinstance(policy_fingerprint, str)
                    and re.fullmatch(r"[0-9a-fA-F]{64}", policy_fingerprint)
                    else None
                ),
            }
            if len(records) > MAX_RECORDS:
                valid = []
                for record_key, item in records.items():
                    checked = _fresh_record(
                        item,
                        role=str(item.get("role") or ""),
                        task_scope=str(item.get("task_scope") or ""),
                        profile_scope=str(item.get("profile_scope") or "default"),
                        now=success_at,
                        ttl_days=DEFAULT_TTL_DAYS,
                    )
                    if checked is not None:
                        valid.append((str(item.get("last_success_at") or ""), record_key, item))
                valid.sort(reverse=True)
                records = {item[1]: item[2] for item in valid[:MAX_RECORDS]}
            state["records"] = records
            state["updated_at"] = success_at.isoformat(timespec="seconds")
            _atomic_write_state(state_path, state)
        return True
    except (OSError, ValueError, TypeError):
        # Preference persistence is advisory and must never block the Worker flow.
        return False


def apply_success_preference(
    project_root: str | Path,
    candidates: list[dict[str, Any]],
    *,
    role: str,
    task_scope: str,
    profile_scope: str = "default",
    enabled: bool = True,
    active_job: dict[str, Any] | None = None,
    is_model_available: Callable[[str], bool] | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
) -> list[dict[str, Any]]:
    """Promote the remembered model only inside its existing authorized price tier."""
    if not isinstance(candidates, list):
        return []
    if active_job is not None or not enabled or not candidates:
        return candidates
    record = load_success_preference(
        project_root,
        role=role,
        task_scope=task_scope,
        profile_scope=profile_scope,
        ttl_days=ttl_days,
    )
    ordered = [dict(item) for item in candidates if isinstance(item, dict)]
    if not ordered:
        return ordered
    for item in ordered:
        if not item.get("selection_reason"):
            item["selection_reason"] = (
                "static_preferred" if item.get("static_preferred") else
                "cost_order" if item.get("pricing_class") == "paid" else
                "catalog_order"
            )
    if record is None:
        return ordered
    model_id = record.get("model_id")
    selected_index = next(
        (index for index, item in enumerate(ordered) if item.get("model_id") == model_id),
        None,
    )
    if selected_index is None:
        return ordered
    selected = ordered[selected_index]
    if (
        selected.get("availability") != "available"
        or selected.get("pricing_class") not in {"free", "paid"}
    ):
        return ordered
    if is_model_available is not None:
        try:
            available = bool(is_model_available(str(model_id)))
        except Exception:
            available = False
        if not available:
            ordered[selected_index]["selection_reason"] = "cooldown_skip"
            return ordered
    tier = selected.get("pricing_class")
    first_tier_index = next(
        (index for index, item in enumerate(ordered) if item.get("pricing_class") == tier),
        selected_index,
    )
    if selected_index == first_tier_index:
        selected["selection_reason"] = "last_success"
        return ordered
    ordered.pop(selected_index)
    selected["selection_reason"] = "last_success"
    ordered.insert(first_tier_index, selected)
    return ordered
