"""Durable, hash-verified checkpoints for resumable daily runs.

The store is intentionally local and account-scoped. It never infers that a
remote side effect succeeded from a local stage flag; remote delivery keeps its
own delivery ledger and reconciliation rules.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import uuid
import socket
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


class ResumeError(RuntimeError):
    """A run cannot be resumed without risking stale or cross-account work."""


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _json_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _process_is_alive(pid: int) -> bool:
    """Check a local PID without treating permission errors as proof of exit."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            open_process.restype = ctypes.c_void_p
            handle = open_process(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                close_handle = kernel32.CloseHandle
                close_handle.argtypes = [ctypes.c_void_p]
                close_handle.restype = ctypes.c_int
                close_handle(handle)
                return True
            # ERROR_INVALID_PARAMETER means no process owns this PID. Other errors
            # (especially access denied) are treated as alive/fail-closed.
            return ctypes.get_last_error() != 87
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, default=str)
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


def _read_json(path: Path, default: dict | None = None) -> dict:
    if not path.is_file():
        return dict(default or {})
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResumeError(f"Checkpoint file is unreadable: {path}") from exc
    if not isinstance(value, dict):
        raise ResumeError(f"Checkpoint file must contain a JSON object: {path}")
    return value


def create_run_dir(root: str | Path, account_key: str, now: datetime | None = None) -> tuple[str, Path]:
    moment = now or datetime.now().astimezone()
    run_id = moment.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    run_dir = Path(root) / moment.strftime("%Y-%m-%d") / account_key / run_id
    return run_id, run_dir


def resolve_run_dir(root: str | Path, account_key: str, selector: str | Path) -> Path:
    """Resolve an explicit run directory or unique run_id; never pick the latest implicitly."""
    candidate = Path(selector).expanduser()
    if candidate.exists():
        run_dir = candidate.resolve()
    else:
        matches = []
        for manifest_path in Path(root).glob("**/run_manifest.json"):
            manifest = _read_json(manifest_path)
            if manifest.get("run_id") == str(selector):
                matches.append(manifest_path.parent.resolve())
        if len(matches) != 1:
            raise ResumeError(
                f"Run selector {selector!r} matched {len(matches)} runs; provide the exact run directory."
            )
        run_dir = matches[0]
    manifest = _read_json(run_dir / "run_manifest.json")
    if manifest.get("account_key") != account_key:
        raise ResumeError(
            f"Run belongs to account {manifest.get('account_key')!r}, not requested account {account_key!r}."
        )
    if not manifest.get("run_id"):
        raise ResumeError(f"Run manifest has no run_id: {run_dir}")
    return run_dir


class PipelineRunStore:
    """Atomic run manifest and hash-verified stage/article checkpoints."""

    schema_version = 1

    def __init__(self, run_dir: str | Path, account_key: str, *, create: bool = False,
                 metadata: dict | None = None):
        self.run_dir = Path(run_dir).resolve()
        self.account_key = account_key
        self._thread_lock = threading.RLock()
        self.manifest_path = self.run_dir / "run_manifest.json"
        self.state_path = self.run_dir / "run_state.json"
        self.events_path = self.run_dir / "execution_events.jsonl"
        self.lock_path = self.run_dir / ".resume-state.lock"
        if create:
            self.run_dir.mkdir(parents=True, exist_ok=False)
            run_id = self.run_dir.name
            manifest = {
                "schema_version": self.schema_version,
                "run_id": run_id,
                "account_key": account_key,
                "created_at": _now(),
                "metadata": metadata or {},
            }
            _atomic_json(self.manifest_path, manifest)
            _atomic_json(self.state_path, {
                "schema_version": self.schema_version,
                "run_id": run_id,
                "account_key": account_key,
                "status": "RUNNING",
                "current_stage": None,
                "stages": {},
                "articles": {},
                "updated_at": _now(),
            })
            self._event("RUN_CREATED", {"run_id": run_id})
        else:
            manifest = _read_json(self.manifest_path)
            state = _read_json(self.state_path)
            for label, payload in (("manifest", manifest), ("state", state)):
                if payload.get("account_key") != account_key:
                    raise ResumeError(f"{label} account key mismatch for {self.run_dir}")
            if not manifest.get("run_id") or manifest.get("run_id") != state.get("run_id"):
                raise ResumeError(f"Run identity mismatch between manifest and state: {self.run_dir}")


    @classmethod
    def create(cls, root: str | Path, account_key: str, metadata: dict | None = None):
        run_id, run_dir = create_run_dir(root, account_key)
        return cls(run_dir, account_key, create=True, metadata=metadata)

    @classmethod
    def resume(cls, run_dir: str | Path, account_key: str):
        return cls(run_dir, account_key, create=False)

    @contextmanager
    def run_lease(self):
        """Hold an exclusive process lease for the entire run/resume operation."""
        lease_path = self.run_dir / ".run-lease.json"
        lease = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "created_at": _now(),
        }

        def acquire():
            descriptor = os.open(str(lease_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(lease, stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())

        try:
            acquire()
        except FileExistsError as exc:
            existing = _read_json(lease_path)
            same_host = existing.get("hostname") == socket.gethostname()
            try:
                pid = int(existing.get("pid", -1))
            except (TypeError, ValueError):
                pid = -1
            alive = _process_is_alive(pid) if same_host else True
            if alive or not same_host or pid <= 0:
                raise ResumeError(
                    f"Run {self.run_id} is already leased by pid={pid} host={existing.get('hostname')!r}."
                ) from exc
            try:
                lease_path.unlink()
                acquire()
            except OSError as retry_exc:
                raise ResumeError(f"Could not take over stale run lease: {lease_path}") from retry_exc

        try:
            yield self
        finally:
            try:
                current = _read_json(lease_path)
                if current.get("pid") == lease["pid"] and current.get("hostname") == lease["hostname"]:
                    lease_path.unlink(missing_ok=True)
            except (OSError, ResumeError):
                pass

    @property
    def run_id(self) -> str:
        return _read_json(self.manifest_path).get("run_id", "")

    def manifest(self) -> dict:
        return _read_json(self.manifest_path)

    def update_manifest(self, **fields) -> dict:
        with self._locked():
            manifest = _read_json(self.manifest_path)
            manifest.update(fields)
            manifest["updated_at"] = _now()
            _atomic_json(self.manifest_path, manifest)
            return manifest

    @staticmethod
    def signature(payload: Any) -> str:
        return _json_hash(payload)

    @staticmethod
    def _artifact_records(paths: list[str | Path]) -> list[dict]:
        records = []
        for item in paths:
            path = Path(item).resolve()
            if not path.is_file():
                raise ResumeError(f"Cannot checkpoint missing output artifact: {path}")
            records.append({
                "path": str(path),
                "sha256": file_sha256(path),
                "size_bytes": path.stat().st_size,
            })
        return records

    @staticmethod
    def _outputs_valid(records: list[dict]) -> bool:
        if not records:
            return False
        for item in records:
            path = Path(item.get("path", ""))
            if not path.is_file():
                return False
            try:
                if path.stat().st_size != item.get("size_bytes"):
                    return False
                if file_sha256(path) != item.get("sha256"):
                    return False
            except OSError:
                return False
        return True

    def stage_state(self, stage: str) -> dict:
        return _read_json(self.state_path).get("stages", {}).get(stage, {})

    def can_reuse_stage(self, stage: str, input_signature: str) -> bool:
        entry = self.stage_state(stage)
        return (
            entry.get("status") == "COMPLETED"
            and entry.get("input_signature") == input_signature
            and self._outputs_valid(entry.get("outputs", []))
        )

    def start_stage(self, stage: str, input_signature: str, details: dict | None = None) -> dict:
        with self._locked():
            state = _read_json(self.state_path)
            previous = state.setdefault("stages", {}).get(stage, {})
            entry = {
                "status": "RUNNING",
                "input_signature": input_signature,
                "attempt": int(previous.get("attempt", 0)) + 1,
                "started_at": _now(),
                "details": details or {},
                "outputs": [],
            }
            state["stages"][stage] = entry
            state["current_stage"] = stage
            state["status"] = "RUNNING"
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            self._event("STAGE_STARTED", {"stage": stage, "attempt": entry["attempt"],
                                          "input_signature": input_signature, "details": details or {}})
            return entry

    def complete_stage(self, stage: str, input_signature: str, outputs: list[str | Path],
                       details: dict | None = None) -> dict:
        records = self._artifact_records(outputs)
        with self._locked():
            state = _read_json(self.state_path)
            entry = state.setdefault("stages", {}).get(stage, {})
            if entry.get("status") != "RUNNING" or entry.get("input_signature") != input_signature:
                raise ResumeError(f"Stage {stage} completion does not match its active attempt.")
            entry.update({
                "status": "COMPLETED",
                "input_signature": input_signature,
                "completed_at": _now(),
                "outputs": records,
                "details": details or entry.get("details", {}),
            })
            state["stages"][stage] = entry
            state["current_stage"] = None
            state["status"] = "RUNNING"
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            self._event("STAGE_COMPLETED", {"stage": stage, "input_signature": input_signature,
                                            "outputs": records, "details": details or {}})
            return entry

    def fail_stage(self, stage: str, error: str) -> None:
        with self._locked():
            state = _read_json(self.state_path)
            entry = state.setdefault("stages", {}).get(stage, {})
            entry.update({"status": "FAILED", "failed_at": _now(), "error": str(error)[:2000]})
            state["stages"][stage] = entry
            if state.get("current_stage") == stage:
                state["current_stage"] = None
            for slot_data in state.get("articles", {}).values():
                for article_stage in slot_data.get("stages", {}).values():
                    if article_stage.get("status") == "RUNNING":
                        article_stage.update({"status": "FAILED", "failed_at": _now(),
                                              "error": str(error)[:2000]})
            state["status"] = "FAILED"
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            self._event("STAGE_FAILED", {"stage": stage, "error": str(error)[:2000]})

    def checkpoint_article_stage(self, slot: int, stage: str, status: str,
                                 input_signature: str, outputs: list[str | Path] | None = None,
                                 details: dict | None = None) -> dict:
        records = self._artifact_records(outputs or []) if status == "COMPLETED" else []
        with self._locked():
            state = _read_json(self.state_path)
            article = state.setdefault("articles", {}).setdefault(str(slot), {"stages": {}})
            article.setdefault("stages", {})[stage] = {
                "status": status, "input_signature": input_signature,
                "updated_at": _now(), "outputs": records, "details": details or {},
            }
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            self._event("ARTICLE_STAGE_" + status, {"slot": slot, "stage": stage,
                                                    "input_signature": input_signature,
                                                    "outputs": records, "details": details or {}})
            return article["stages"][stage]

    def article_stage_reusable(self, slot: int, stage: str, input_signature: str) -> bool:
        state = _read_json(self.state_path)
        entry = state.get("articles", {}).get(str(slot), {}).get("stages", {}).get(stage, {})
        return (
            entry.get("status") == "COMPLETED"
            and entry.get("input_signature") == input_signature
            and (not entry.get("outputs") or self._outputs_valid(entry["outputs"]))
        )

    def mark_interrupted(self) -> None:
        """Mark every unfinished run/article stage interrupted after acquiring the run lease."""
        with self._locked():
            state = _read_json(self.state_path)
            interrupted = []
            current = state.get("current_stage")
            if current and state.get("stages", {}).get(current, {}).get("status") == "RUNNING":
                state["stages"][current].update({
                    "status": "INTERRUPTED",
                    "interrupted_at": _now(),
                    "interruption_reason": "Process ended before the stage completion checkpoint.",
                })
                interrupted.append({"stage": current})

            for slot, slot_data in state.get("articles", {}).items():
                for stage, article_stage in slot_data.get("stages", {}).items():
                    if article_stage.get("status") == "RUNNING":
                        article_stage.update({
                            "status": "INTERRUPTED",
                            "interrupted_at": _now(),
                            "interruption_reason": "Process ended before the article checkpoint completed.",
                        })
                        interrupted.append({"slot": slot, "article_stage": stage})

            state["current_stage"] = None
            state["status"] = "INTERRUPTED" if interrupted else "RUNNING"
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            if interrupted:
                self._event("RUN_INTERRUPTED", {"unfinished": interrupted})

    def finish(self, status: str = "COMPLETED", details: dict | None = None) -> dict:
        with self._locked():
            state = _read_json(self.state_path)
            state["status"] = status
            state["current_stage"] = None
            state["completed_at"] = _now()
            state["finish_details"] = details or {}
            state["updated_at"] = _now()
            _atomic_json(self.state_path, state)
            self._event("RUN_FINISHED", {"status": status, "details": details or {}})
            return state

    @contextmanager
    def _locked(self):
        with self._thread_lock:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                try:
                    stale = (datetime.now().timestamp() - self.lock_path.stat().st_mtime) > 1200
                except OSError:
                    stale = False
                if stale:
                    try:
                        self.lock_path.unlink()
                        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    except OSError as retry_exc:
                        raise ResumeError(f"Run is locked by another process: {self.lock_path}") from retry_exc
                else:
                    raise ResumeError(f"Run is locked by another process: {self.lock_path}") from exc
            try:
                os.close(fd)
                yield
            finally:
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass

    def _event(self, event: str, details: dict) -> None:
        with self._thread_lock:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            record = {"timestamp": _now(), "run_id": self.run_id, "account_key": self.account_key,
                      "event": event, **(details or {})}
            with self.events_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
