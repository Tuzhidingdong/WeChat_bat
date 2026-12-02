"""Verified file-drop handoff from the OpenCode CLI to the Python Controller.

The CLI returns a complete assistant response. Python writes the staging file
and ready marker atomically, validates the protocol and snapshots the output.
The remote process state remains independent from artifact validity.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

PROTOCOL = "wechat-worker-artifact-v1"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def worker_artifact_paths(final_path: str | Path) -> dict[str, Path]:
    final = Path(final_path)
    return {
        "staging": final.with_name(final.name + ".worker.tmp"),
        "ready": final.with_name(final.name + ".worker.ready.json"),
        "receipt": final.with_name(final.name + ".worker_result.json"),
    }


def worker_artifact_instruction(
    *, role: str, model_id: str, input_signature: str, final_path: str | Path,
    attempt_id: str | None = None, identity: dict[str, Any] | None = None,
) -> str:
    """Tell the read-only CLI Worker where this specific attempt will be persisted."""
    attempt_output = (
        worker_attempt_output_path(final_path, attempt_id)
        if attempt_id else Path(final_path)
    )
    paths = worker_artifact_paths(attempt_output)
    return (
        "WORKER RESULT HANDOFF PROTOCOL (mandatory):\n"
        f"- Role: {role}\n"
        f"- Selected model: {model_id}\n"
        f"- Input signature: {input_signature}\n"
        f"- Attempt ID: {attempt_id or 'legacy'}\n"
        + f"- Attempt output path: {attempt_output.resolve()}\n"
        + "".join(f"- {key}: {value}\n" for key, value in _clean_identity(identity).items())
        + f"- Python Controller will persist your complete final response to staging file: {paths['staging'].resolve()}\n"
        f"- Python Controller will create the ready marker: {paths['ready'].resolve()}\n"
        "- Return the entire deliverable as your final assistant response. Do not use a code fence or add a preamble.\n"
        "- Do not write, edit, patch, or create files. Do not run shell commands.\n"
        "- The Python Controller validates the output, writes the final file atomically, and records its SHA-256."
    )

def prepare_worker_artifact(
    final_path: str | Path,
    *,
    content: str,
    role: str,
    model_id: str,
    input_signature: str,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a completed CLI response as an attempt-owned staging file plus ready marker."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Worker response is empty; refusing to prepare an artifact.")
    final = Path(final_path)
    paths = worker_artifact_paths(final)
    data = content.encode("utf-8")
    paths["staging"].parent.mkdir(parents=True, exist_ok=True)

    fd, temporary = tempfile.mkstemp(
        prefix=f".{paths['staging'].name}.", suffix=".tmp", dir=str(paths["staging"].parent)
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, paths["staging"])
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise

    marker = {
        "protocol": PROTOCOL,
        "schema_version": 1,
        "ready": True,
        "role": role,
        "model_id": model_id,
        "input_signature": input_signature,
        "content_sha256": _sha256(data),
        "size_bytes": len(data),
        "prepared_at": datetime.now().astimezone().isoformat(),
        **_clean_identity(identity),
    }
    _atomic_json(paths["ready"], marker)
    return marker


def consume_worker_artifact(
    final_path: str | Path,
    *,
    role: str,
    model_id: str,
    input_signature: str,
    job_id: str | None,
    remote_job_state: str | None,
    session_id: str | None = None,
    expected_identity: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Validate a worker-ready marker and atomically snapshot its staged file."""
    final = Path(final_path)
    paths = worker_artifact_paths(final)
    if not paths["ready"].is_file() or not paths["staging"].is_file():
        return None
    try:
        marker = json.loads(paths["ready"].read_text(encoding="utf-8"))
        data = paths["staging"].read_bytes()
        data.decode("utf-8")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(marker, dict):
        return None
    expected = {
        "protocol": PROTOCOL,
        "schema_version": 1,
        "ready": True,
        "role": role,
        "model_id": model_id,
        "input_signature": input_signature,
    }
    identity = _clean_identity(expected_identity)
    if (
        any(marker.get(key) != value for key, value in expected.items())
        or any(marker.get(key) != value for key, value in identity.items())
        or marker.get("content_sha256") != _sha256(data)
        or marker.get("size_bytes") != len(data)
        or not data.strip()
    ):
        return None

    final.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{final.name}.", suffix=".snapshot.tmp", dir=str(final.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, final)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise

    receipt = {
        **expected,
        "artifact_state": (
            "ARTIFACT_READY_CONFIRMED" if remote_job_state == "completed"
            else "ARTIFACT_READY_UNCONFIRMED"
        ),
        "remote_job_state": remote_job_state or "UNKNOWN",
        "job_id": job_id,
        "session_id": session_id,
        "output_path": str(final.resolve()),
        "output_sha256": _sha256(data),
        "size_bytes": len(data),
        "snapshot_at": datetime.now().astimezone().isoformat(),
        **identity,
    }
    _atomic_json(paths["receipt"], receipt)
    return receipt


def worker_artifact_is_usable(
    receipt: dict[str, Any] | None,
    *,
    content_valid: bool,
    output_sha256: str | None,
    remote_job_state: str | None,
) -> bool:
    """Accept content only with a verified receipt; remote terminal state is independent."""
    return bool(
        isinstance(receipt, dict)
        and receipt.get("protocol") == PROTOCOL
        and receipt.get("artifact_state") in {
            "ARTIFACT_READY_CONFIRMED", "ARTIFACT_READY_UNCONFIRMED"
        }
        and receipt.get("output_sha256")
        and receipt.get("output_sha256") == output_sha256
        and content_valid
        and remote_job_state not in {"failed", "interrupted"}
    )


def append_pending_worker_job(project_root: str | Path, record: dict[str, Any]) -> None:
    """Append an unresolved remote job event for a later controller reconciliation."""
    path = Path(project_root) / "data" / "runtime" / "opencode" / "pending_worker_jobs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "event": "ARTIFACT_READY_UNCONFIRMED",
        "timestamp": datetime.now().astimezone().isoformat(),
        **record,
    }
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROMOTION_LOCKS: dict[str, threading.RLock] = {}
_PROMOTION_LOCKS_GUARD = threading.Lock()


def _clean_identity(identity: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(identity, dict):
        return {}
    allowed = (
        "attempt_id", "job_id", "role", "worker_slot", "model_id",
        "input_signature", "task_sha256", "agent_policy_sha256",
        "catalog_snapshot_sha256", "catalog_fetched_at", "policy_fingerprint",
    )
    cleaned: dict[str, str] = {}
    for key in allowed:
        value = identity.get(key)
        if value is None or value == "":
            continue
        value = str(value)
        if len(value) > 512 or any(ord(ch) < 32 for ch in value):
            raise ValueError("Invalid Worker artifact identity field: " + key)
        cleaned[key] = value
    return cleaned


def worker_attempt_output_path(final_path: str | Path, attempt_id: str) -> Path:
    """Return a unique result path for one attempt; never aliases the formal output."""
    attempt = str(attempt_id or "").strip()
    if not _ATTEMPT_ID_RE.fullmatch(attempt) or attempt in {".", ".."}:
        raise ValueError("A safe, non-empty attempt_id is required for isolated Worker artifacts.")
    final = Path(final_path)
    return final.parent / ".worker_attempts" / final.name / attempt / final.name


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".promotion.tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _archive_bytes(path: Path, archive_path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    digest = _sha256(data)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_path.exists():
        if _sha256(archive_path.read_bytes()) != digest:
            raise RuntimeError("Immutable Worker artifact archive collision: " + str(archive_path))
    else:
        fd = os.open(str(archive_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            try:
                archive_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return {"path": str(archive_path.resolve()), "sha256": digest, "size_bytes": len(data)}


def _promotion_lock(path: Path):
    key = os.path.normcase(str(path.resolve()))
    with _PROMOTION_LOCKS_GUARD:
        return _PROMOTION_LOCKS.setdefault(key, threading.RLock())



def _worker_process_is_running(pid: int) -> bool:
    """Check process liveness on POSIX and Windows without killing or signalling it."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        process_query_limited_information = 0x1000
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            # ERROR_INVALID_PARAMETER / ERROR_NOT_FOUND mean the PID is gone.
            if error in (87, 1168):
                return False
            # Access denied is not proof of exit; fail closed as alive.
            if error == 5:
                return True
            raise OSError(error, "OpenProcess failed while checking Worker promotion lock owner")
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                raise OSError(
                    ctypes.get_last_error(),
                    "GetExitCodeProcess failed while checking Worker promotion lock owner",
                )
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        raise


@contextmanager
def _promotion_file_lock(final_path: Path):
    """Cross-process exclusive lock with conservative stale-owner recovery."""
    lock_path = final_path.with_name(final_path.name + ".promotion.lock")
    fd = None
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            payload = json.dumps({
                "pid": os.getpid(),
                "created_at": datetime.now().astimezone().isoformat(),
            }).encode("utf-8")
            os.write(fd, payload)
            os.fsync(fd)
            break
        except FileExistsError:
            try:
                owner = json.loads(lock_path.read_text(encoding="utf-8"))
                pid = int(owner.get("pid") or 0)
                created = datetime.fromisoformat(str(owner.get("created_at") or ""))
                stale_age = (datetime.now().astimezone() - created.astimezone()).total_seconds()
                if pid <= 0 or stale_age < 0 or stale_age < 60:
                    raise RuntimeError("Another Worker artifact promotion holds the formal-output lock.")
                try:
                    owner_alive = _worker_process_is_running(pid)
                except OSError as exc:
                    raise RuntimeError("Cannot prove the Worker artifact promotion lock is stale.") from exc
                if not owner_alive:
                    lock_path.unlink(missing_ok=True)
                    continue
                raise RuntimeError("Another process still owns the Worker artifact promotion lock.")
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Worker artifact promotion lock is unreadable; refusing concurrent promotion.") from exc
    if fd is None:
        raise RuntimeError("Could not acquire the Worker artifact promotion lock.")
    try:
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass

def promote_worker_artifact(
    attempt_output_path: str | Path,
    final_path: str | Path,
    *,
    receipt: dict[str, Any],
    expected_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Promote a fully validated attempt and archive previous formal artifacts.

    A journal in the attempt directory makes promotion idempotent after a controller
    crash. A failed promotion restores the prior formal output and all prior sidecars.
    """
    source = Path(attempt_output_path)
    final = Path(final_path)
    identity = _clean_identity(expected_identity)
    source_bytes = source.read_bytes()
    source_sha = _sha256(source_bytes)
    if not isinstance(receipt, dict) or receipt.get("output_sha256") != source_sha:
        raise ValueError("Worker promotion refused: attempt output SHA does not match its receipt.")
    for key, value in identity.items():
        if receipt.get(key) != value:
            raise ValueError("Worker promotion refused: receipt identity mismatch for " + key)
    if not source_bytes.strip() or source.resolve() == final.resolve():
        raise ValueError("Worker promotion refused: invalid or non-isolated attempt output.")

    source_paths = worker_artifact_paths(source)
    final_paths = worker_artifact_paths(final)
    journal_path = source.parent / "promotion.json"
    attempt_id = identity.get("attempt_id", source.parent.name)
    archive_dir = final.parent / ".worker_archives" / final.name / attempt_id

    with _promotion_lock(final), _promotion_file_lock(final):
        journal: dict[str, Any] = {}
        if journal_path.is_file():
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Worker promotion journal is unreadable; formal output was not modified.") from exc
            if (
                journal.get("final_path") != str(final.resolve())
                or journal.get("source_sha256") != source_sha
                or journal.get("attempt_id") != attempt_id
            ):
                raise RuntimeError("Worker promotion journal identity mismatch; refusing to overwrite formal output.")

        if journal.get("state") == "committed":
            if not final.is_file() or _sha256(final.read_bytes()) != source_sha:
                raise RuntimeError("Committed Worker promotion no longer matches its formal output SHA.")
            return dict(receipt, output_path=str(final.resolve()), promoted=True,
                        promotion_archive=journal.get("archive_dir"))

        old_files = journal.get("old_files") if isinstance(journal.get("old_files"), dict) else {}
        if not journal:
            for label, path in (
                ("final", final), ("staging", final_paths["staging"]),
                ("ready", final_paths["ready"]), ("receipt", final_paths["receipt"]),
            ):
                if path.is_file():
                    old_files[label] = _archive_bytes(path, archive_dir / path.name)
            journal = {
                "schema_version": 1, "state": "prepared", "attempt_id": attempt_id,
                "job_id": receipt.get("job_id"), "final_path": str(final.resolve()),
                "source_path": str(source.resolve()), "source_sha256": source_sha,
                "archive_dir": str(archive_dir.resolve()), "old_files": old_files,
                "identity": identity,
            }
            _atomic_json(journal_path, journal)

        current_sha = _sha256(final.read_bytes()) if final.is_file() else None
        old_final = old_files.get("final")
        old_final_sha = old_final.get("sha256") if isinstance(old_final, dict) else None
        if current_sha not in {None, source_sha, old_final_sha}:
            raise RuntimeError("Formal output changed after promotion was prepared; refusing to overwrite it.")

        try:
            if current_sha != source_sha:
                _atomic_bytes(final, source_bytes)
            if source_paths["staging"].is_file():
                _atomic_bytes(final_paths["staging"], source_paths["staging"].read_bytes())
            if source_paths["ready"].is_file():
                _atomic_bytes(final_paths["ready"], source_paths["ready"].read_bytes())
            promoted_receipt = dict(
                receipt, output_path=str(final.resolve()),
                attempt_output_path=str(source.resolve()), promoted=True,
                promoted_at=datetime.now().astimezone().isoformat(),
                promotion_archive=str(archive_dir.resolve()) if old_files else None,
                archive_manifest=old_files,
            )
            _atomic_json(final_paths["receipt"], promoted_receipt)
            journal["state"] = "committed"
            journal["committed_at"] = datetime.now().astimezone().isoformat()
            _atomic_json(journal_path, journal)
            return promoted_receipt
        except Exception:
            # The archive is immutable; restore all previous formal bytes on failure.
            try:
                if old_final:
                    _atomic_bytes(final, Path(old_final["path"]).read_bytes())
                elif final.is_file() and _sha256(final.read_bytes()) == source_sha:
                    final.unlink()
                for label, target in (
                    ("staging", final_paths["staging"]),
                    ("ready", final_paths["ready"]),
                    ("receipt", final_paths["receipt"]),
                ):
                    archived = old_files.get(label)
                    if archived:
                        _atomic_bytes(target, Path(archived["path"]).read_bytes())
                    elif target.exists():
                        target.unlink()
            except Exception:
                pass
            raise




def consume_legacy_worker_artifact(
    legacy_output_path: str | Path,
    attempt_output_path: str | Path,
    *,
    role: str,
    model_id: str,
    input_signature: str,
    job_id: str | None,
    remote_job_state: str | None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Safely recover an in-flight pre-attempt-scoping Job.

    Older CLI jobs still publish staging/ready files beside the formal output.
    Consume them through the legacy protocol, copy the candidate into a unique
    attempt directory, and restore the formal document/sidecars byte-for-byte.
    The caller may promote the isolated candidate only after its normal checks pass.
    """
    legacy = Path(legacy_output_path)
    attempt = Path(attempt_output_path)
    if legacy.resolve() == attempt.resolve():
        raise ValueError("Legacy Worker recovery requires an isolated attempt output path.")

    legacy_paths = worker_artifact_paths(legacy)
    attempt_paths = worker_artifact_paths(attempt)
    previous: dict[str, bytes | None] = {}
    for label, path in (
        ("final", legacy),
        ("staging", legacy_paths["staging"]),
        ("ready", legacy_paths["ready"]),
        ("receipt", legacy_paths["receipt"]),
    ):
        previous[label] = path.read_bytes() if path.is_file() else None

    try:
        receipt = consume_worker_artifact(
            legacy,
            role=role,
            model_id=model_id,
            input_signature=input_signature,
            job_id=job_id,
            remote_job_state=remote_job_state,
            session_id=session_id,
        )
        if not isinstance(receipt, dict):
            return None

        candidate = legacy.read_bytes()
        staging = legacy_paths["staging"].read_bytes() if legacy_paths["staging"].is_file() else None
        ready = legacy_paths["ready"].read_bytes() if legacy_paths["ready"].is_file() else None
        if staging is None or ready is None:
            return None

        _atomic_bytes(attempt, candidate)
        _atomic_bytes(attempt_paths["staging"], staging)
        _atomic_bytes(attempt_paths["ready"], ready)
        isolated_receipt = dict(
            receipt,
            output_path=str(attempt.resolve()),
            legacy_resume_source_path=str(legacy.resolve()),
            legacy_resume_isolated=True,
        )
        _atomic_json(attempt_paths["receipt"], isolated_receipt)
        return isolated_receipt
    finally:
        # The legacy consume protocol snapshots to the formal path. Always put
        # the pre-consume bytes back, even when copying or receipt persistence fails.
        for label, path in (
            ("final", legacy),
            ("staging", legacy_paths["staging"]),
            ("ready", legacy_paths["ready"]),
            ("receipt", legacy_paths["receipt"]),
        ):
            old = previous[label]
            if old is None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                _atomic_bytes(path, old)

def worker_artifact_identity_from_job(record: dict[str, Any]) -> dict[str, str]:
    """Select non-secret identity fields for the attempt artifact receipt."""
    source = record if isinstance(record, dict) else {}
    return _clean_identity({
        "attempt_id": source.get("attempt_id"), "job_id": source.get("job_id"),
        "role": source.get("role"), "worker_slot": source.get("worker_slot"),
        "model_id": source.get("model_id"), "input_signature": source.get("input_signature"),
        "task_sha256": source.get("task_sha256"), "agent_policy_sha256": source.get("agent_policy_sha256"),
        "catalog_snapshot_sha256": source.get("catalog_snapshot_sha256"),
        "catalog_fetched_at": source.get("catalog_fetched_at"),
        "policy_fingerprint": source.get("policy_fingerprint"),
    })
