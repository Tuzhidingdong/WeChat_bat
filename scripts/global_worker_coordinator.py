"""Cross-process coordinator for isolated WeChat runtime instances.

All mutating operations use SQLite BEGIN IMMEDIATE transactions. Unknown process
identity is never treated as proof that an owner is dead.
"""
from __future__ import annotations

import contextlib
import ctypes
import math
import os
import socket
import sqlite3
import sys
import time
import uuid
import errno
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class CoordinatorError(RuntimeError):
    """The shared coordinator cannot make a safe decision."""


class LeaseBusy(CoordinatorError):
    """An account or worker lease is already held."""


class DispatchDenied(CoordinatorError):
    """A dispatch is not admitted by the shared resource policy."""


class CoordinatorUnavailable(CoordinatorError):
    """The shared database is unreadable or unavailable."""


@dataclass(frozen=True)
class Lease:
    lease_id: str
    lease_type: str
    account_key: str
    instance_id: str
    job_id: str | None
    owner_host: str
    owner_pid: int
    process_start_token: str
    controller_lease_id: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def process_start_token(pid: int | None = None) -> str | None:
    """Return the OS creation identity for a PID; None means unverifiable."""
    target = int(pid or os.getpid())
    if target <= 0:
        return None
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetProcessTimes.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong),
            ]
            kernel32.GetProcessTimes.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            open_process = kernel32.OpenProcess
            open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            open_process.restype = ctypes.c_void_p
            handle = open_process(0x1000, 0, target)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            creation = ctypes.c_ulonglong()
            exit_time = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            try:
                ok = kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_time),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                )
                if not ok:
                    return None
                return f"windows:{int(creation.value)}"
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{target}/stat").read_text(encoding="ascii")
            # comm may contain spaces and parentheses: split after its final ')'.
            fields = raw[raw.rfind(")") + 2 :].split()
            return f"linux:{fields[19]}" if len(fields) > 19 else None
        except (OSError, IndexError, ValueError):
            return None
    try:
        import psutil
        return f"psutil:{psutil.Process(target).create_time():.6f}"
    except Exception:
        return None


def _process_state(host: str, pid: int, token: str) -> str:
    """Return alive, dead, or unknown; never infer death from lease age."""
    if not host or host != socket.gethostname() or pid <= 0 or not token:
        return "unknown"
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetProcessTimes.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong),
                ctypes.POINTER(ctypes.c_ulonglong),
            ]
            kernel32.GetProcessTimes.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            open_process = kernel32.OpenProcess
            open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            open_process.restype = ctypes.c_void_p
            ctypes.set_last_error(0)
            handle = open_process(0x1000, 0, int(pid))
            if not handle:
                # ERROR_INVALID_PARAMETER means this PID no longer exists.
                return "dead" if ctypes.get_last_error() == 87 else "unknown"
            creation = ctypes.c_ulonglong()
            exit_time = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            try:
                ok = kernel32.GetProcessTimes(
                    handle, ctypes.byref(creation), ctypes.byref(exit_time),
                    ctypes.byref(kernel), ctypes.byref(user),
                )
                if not ok:
                    return "unknown"
                if int(exit_time.value) != 0:
                    return "dead"
                observed = f"windows:{int(creation.value)}"
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return "unknown"
        return "alive" if observed == str(token) else "dead"
    observed = process_start_token(pid)
    if observed is None:
        # Confirm absence where the OS can prove it; a live but inaccessible process stays unknown.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "dead"
        except PermissionError:
            return "unknown"
        except OSError as exc:
            if getattr(exc, "errno", None) in {3, errno.ESRCH}:
                return "dead"
            return "unknown"
        return "unknown"
    if observed != str(token):
        return "dead"  # PID has exited or has been reused by another process.
    return "alive"


def _canonical_path_identity(value: Any) -> str | None:
    """Normalize a filesystem path for durable identity comparisons.

    Windows may expose the same directory through a long user-profile path and
    its 8.3 alias. Resolve both spellings before comparing them; never weaken
    the other run/account/lease identity checks.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        resolved = Path(raw).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return os.path.normcase(os.path.normpath(str(resolved)))


def _job_child_process_state(
    instance_root: str | Path,
    job_id: str,
    host: str,
    expected_identity: dict[str, Any] | None = None,
) -> str:
    """Prove that this exact account/instance/run Job's Supervisor and CLI child have exited."""
    if not str(instance_root or "").strip() or not str(job_id or "").strip():
        return "unknown"
    expected = expected_identity or {}
    identity_keys = (
        "account_key", "instance_id", "controller_lease_id",
        "controller_run_id", "pipeline_run_id", "coordinator_lease_id", "runtime_root",
    )

    def identity_matches(payload: dict[str, Any]) -> bool:
        for key in identity_keys:
            value = expected.get(key)
            if value is None or not str(value).strip():
                continue
            if key == "runtime_root":
                actual_path = _canonical_path_identity(payload.get(key))
                expected_path = _canonical_path_identity(value)
                if actual_path is None or actual_path != expected_path:
                    return False
                continue
            if str(payload.get(key) or "") != str(value):
                return False
        return True

    job_dir = Path(instance_root) / "data" / "runtime" / "opencode" / "cli_jobs" / str(job_id)
    observed: list[str] = []
    job_record = job_dir / "job.json"
    record: dict[str, Any] | None = None
    if job_record.is_file():
        try:
            loaded = json.loads(job_record.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or loaded.get("job_id") != str(job_id) or not identity_matches(loaded):
                return "unknown"
            record = loaded
            for pid_key, token_key in (("supervisor_pid", "process_start_token"), ("pid", "process_start_token")):
                pid = int(record.get(pid_key) or 0)
                token = str(record.get(token_key) or "")
                if pid > 0:
                    observed.append(_process_state(host, pid, token) if token else "unknown")
        except Exception:
            return "unknown"

    attempt_id = str((record or {}).get("attempt_id") or job_id)
    sidecar = job_dir / f"{attempt_id}.supervisor.json"
    if not sidecar.is_file():
        if record and record.get("start_failed") is True:
            return "dead"
        return "unknown"
    try:
        state = json.loads(sidecar.read_text(encoding="utf-8"))
        if (
            not isinstance(state, dict)
            or not identity_matches(state)
            or str(state.get("job_id") or "") != str(job_id)
            or str(state.get("attempt_id") or "") != attempt_id
        ):
            return "unknown"
        for pid_key, token_key in (("supervisor_pid", "supervisor_start_token"), ("child_pid", "child_start_token")):
            pid = int(state.get(pid_key) or 0)
            token = str(state.get(token_key) or "")
            if pid > 0:
                observed.append(_process_state(host, pid, token) if token else "unknown")
    except Exception:
        return "unknown"
    if any(value == "alive" for value in observed):
        return "alive"
    if not observed or any(value == "unknown" for value in observed):
        return "unknown"
    return "dead"


class GlobalWorkerCoordinator:
    SCHEMA_VERSION = 4

    def __init__(self, database: str | Path, *, busy_timeout_seconds: float = 10.0):
        self.database = Path(database).expanduser().resolve()
        self.busy_timeout_seconds = max(0.1, float(busy_timeout_seconds))
        self.database.parent.mkdir(parents=True, exist_ok=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                journal_mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
                if journal_mode != "wal":
                    raise CoordinatorUnavailable(
                        f"SQLite WAL mode is unavailable (reported mode={journal_mode!r})."
                    )
                conn.execute("PRAGMA synchronous=FULL")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS coordinator_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS leases (
                        lease_id TEXT PRIMARY KEY,
                        lease_type TEXT NOT NULL CHECK (lease_type IN ('account','worker')),
                        account_key TEXT NOT NULL,
                        instance_id TEXT NOT NULL,
                        job_id TEXT,
                        owner_host TEXT NOT NULL,
                        owner_pid INTEGER NOT NULL,
                        process_start_token TEXT NOT NULL,
                        controller_lease_id TEXT,
                        instance_root TEXT,
                        controller_run_id TEXT,
                        pipeline_run_id TEXT,
                        model_id TEXT,
                        provider_id TEXT,
                        role TEXT,
                        created_at REAL NOT NULL,
                        heartbeat_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_account_lease
                        ON leases(account_key) WHERE lease_type = 'account';
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_worker_job
                        ON leases(job_id) WHERE lease_type = 'worker' AND job_id IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS ix_worker_capacity
                        ON leases(lease_type, account_key, created_at);
                    CREATE TABLE IF NOT EXISTS request_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at REAL NOT NULL,
                        account_key TEXT NOT NULL,
                        instance_id TEXT NOT NULL,
                        model_id TEXT NOT NULL,
                        provider_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        payload_chars INTEGER NOT NULL,
                        estimated_tokens INTEGER NOT NULL,
                        waited_seconds REAL NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS ix_request_window
                        ON request_events(created_at, account_key, model_id, provider_id);
                    CREATE TABLE IF NOT EXISTS cooldowns (
                        scope_type TEXT NOT NULL,
                        scope_key TEXT NOT NULL,
                        until_ts REAL NOT NULL,
                        reason TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY(scope_type, scope_key)
                    );
                    CREATE TABLE IF NOT EXISTS budget_reservations (
                        job_id TEXT PRIMARY KEY,
                        account_key TEXT NOT NULL,
                        instance_id TEXT NOT NULL,
                        reserved_usd REAL NOT NULL,
                        actual_usd REAL,
                        state TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        settled_at REAL
                    );
                    """
                )
                lease_columns = {
                    str(row["name"]) for row in conn.execute("PRAGMA table_info(leases)").fetchall()
                }
                for column, declaration in (
                    ("instance_root", "TEXT"),
                    ("controller_run_id", "TEXT"),
                    ("pipeline_run_id", "TEXT"),
                    ("model_id", "TEXT"),
                    ("provider_id", "TEXT"),
                    ("role", "TEXT"),
                ):
                    if column not in lease_columns:
                        conn.execute(f"ALTER TABLE leases ADD COLUMN {column} {declaration}")
                request_columns = {
                    str(row["name"]) for row in conn.execute("PRAGMA table_info(request_events)").fetchall()
                }
                if "waited_seconds" not in request_columns:
                    conn.execute("ALTER TABLE request_events ADD COLUMN waited_seconds REAL NOT NULL DEFAULT 0")
                conn.execute(
                    "INSERT OR REPLACE INTO coordinator_meta(key,value) VALUES('schema_version',?)",
                    (str(self.SCHEMA_VERSION),),
                )
        except Exception as exc:
            raise CoordinatorUnavailable(f"Cannot initialize shared coordinator: {type(exc).__name__}") from exc

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.database),
            timeout=self.busy_timeout_seconds,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_seconds * 1000)}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            return conn
        except Exception:
            conn.close()
            raise

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if isinstance(exc, CoordinatorError):
                raise
            raise CoordinatorUnavailable(
                f"Shared coordinator transaction failed: {type(exc).__name__}"
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    def _reap_proven_dead(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT * FROM leases").fetchall()
        for row in rows:
            state = _process_state(str(row["owner_host"]), int(row["owner_pid"]), str(row["process_start_token"]))
            if state == "dead" and row["lease_type"] == "worker":
                state = _job_child_process_state(
                    str(row["instance_root"] or ""), str(row["job_id"] or ""), str(row["owner_host"]),
                    {
                        "account_key": row["account_key"], "instance_id": row["instance_id"],
                        "controller_lease_id": row["controller_lease_id"],
                        "controller_run_id": row["controller_run_id"],
                        "pipeline_run_id": row["pipeline_run_id"], "coordinator_lease_id": row["lease_id"],
                        "runtime_root": row["instance_root"],
                    },
                )
            if state == "dead" and row["lease_type"] == "account":
                children = conn.execute(
                    "SELECT * FROM leases WHERE lease_type='worker' AND controller_lease_id=?",
                    (row["lease_id"],),
                ).fetchall()
                states = []
                for child in children:
                    owner_state = _process_state(
                        str(child["owner_host"]), int(child["owner_pid"]), str(child["process_start_token"])
                    )
                    child_state = _job_child_process_state(
                        str(child["instance_root"] or ""), str(child["job_id"] or ""), str(child["owner_host"]),
                        {
                            "account_key": child["account_key"], "instance_id": child["instance_id"],
                            "controller_lease_id": child["controller_lease_id"],
                            "controller_run_id": child["controller_run_id"],
                            "pipeline_run_id": child["pipeline_run_id"], "coordinator_lease_id": child["lease_id"],
                            "runtime_root": child["instance_root"],
                        },
                    ) if owner_state == "dead" else owner_state
                    states.append(child_state)
                if any(value != "dead" for value in states):
                    continue
            if state == "dead":
                conn.execute("DELETE FROM leases WHERE lease_id=?", (row["lease_id"],))


    def acquire_account_lease(
        self,
        *,
        account_key: str,
        instance_id: str,
        pid: int | None = None,
        start_token: str | None = None,
        ttl_seconds: float = 90.0,
        controller_run_id: str | None = None,
        pipeline_run_id: str | None = None,
    ) -> Lease:
        owner_pid = int(pid or os.getpid())
        owner_token = start_token or process_start_token(owner_pid)
        if not account_key or not instance_id or not owner_token:
            raise CoordinatorError("Account lease requires account, instance and verifiable process identity.")
        now = time.time()
        lease_id = uuid.uuid4().hex
        try:
            with self._transaction() as conn:
                self._reap_proven_dead(conn)
                existing = conn.execute(
                    "SELECT * FROM leases WHERE lease_type='account' AND account_key=?",
                    (account_key,),
                ).fetchone()
                if existing:
                    raise LeaseBusy(
                        f"Account {account_key} is already leased by instance "
                        f"{existing['instance_id']} (PID {existing['owner_pid']})."
                    )
                conn.execute(
                    """INSERT INTO leases
                    (lease_id,lease_type,account_key,instance_id,job_id,owner_host,owner_pid,
                     process_start_token,controller_lease_id,instance_root,controller_run_id,pipeline_run_id,
                     model_id,provider_id,role,created_at,heartbeat_at,expires_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        lease_id, "account", account_key, instance_id, None,
                        socket.gethostname(), owner_pid, str(owner_token), None, None,
                        str(controller_run_id or "") or None,
                        str(pipeline_run_id or "") or None,
                        None, None, None,
                        now, now, now + max(10.0, float(ttl_seconds)),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise LeaseBusy(f"Account {account_key} is already leased.") from exc
        return Lease(
            lease_id, "account", account_key, instance_id, None,
            socket.gethostname(), owner_pid, str(owner_token),
        )

    def acquire_worker_lease(
        self,
        *,
        account_key: str,
        instance_id: str,
        job_id: str,
        controller_lease_id: str,
        global_limit: int = 2,
        account_limit: int = 1,
        model_limit: int = 2,
        provider_limit: int = 2,
        pid: int | None = None,
        start_token: str | None = None,
        ttl_seconds: float = 120.0,
        instance_root: str | Path | None = None,
        model_id: str | None = None,
        role: str | None = None,
        controller_run_id: str | None = None,
        pipeline_run_id: str | None = None,
    ) -> Lease:
        owner_pid = int(pid or os.getpid())
        owner_token = start_token or process_start_token(owner_pid)
        if not all((account_key, instance_id, job_id, controller_lease_id, owner_token)):
            raise CoordinatorError("Worker lease requires complete account, instance, job and process identity.")
        if min(global_limit, account_limit, model_limit, provider_limit) < 1:
            raise DispatchDenied("Global, account, model and Provider Worker limits must all be positive.")
        model_key = str(model_id or "").strip()
        provider_key = model_key.split("/", 1)[0].strip().lower() if "/" in model_key else ""
        now = time.time()
        lease_id = uuid.uuid4().hex
        try:
            with self._transaction() as conn:
                self._reap_proven_dead(conn)
                account = conn.execute(
                    "SELECT * FROM leases WHERE lease_id=? AND lease_type='account' "
                    "AND account_key=? AND instance_id=?",
                    (controller_lease_id, account_key, instance_id),
                ).fetchone()
                if account is None:
                    raise DispatchDenied("The matching global account lease is absent; Worker dispatch is blocked.")
                duplicate = conn.execute(
                    "SELECT lease_id FROM leases WHERE lease_type='worker' AND job_id=?",
                    (job_id,),
                ).fetchone()
                if duplicate:
                    raise LeaseBusy(f"Worker Job {job_id} already owns a global lease.")
                counts = conn.execute(
                    "SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN account_key=? THEN 1 ELSE 0 END) AS account_total "
                    "FROM leases WHERE lease_type='worker'",
                    (account_key,),
                ).fetchone()
                if int(counts["total"] or 0) >= global_limit:
                    raise LeaseBusy(f"Global Worker capacity reached ({global_limit}).")
                if int(counts["account_total"] or 0) >= account_limit:
                    raise LeaseBusy(f"Worker capacity for account {account_key} reached ({account_limit}).")
                if model_key:
                    model_total = conn.execute(
                        "SELECT COUNT(*) FROM leases WHERE lease_type='worker' AND model_id=?",
                        (model_key,),
                    ).fetchone()[0]
                    if int(model_total or 0) >= model_limit:
                        raise LeaseBusy(f"Worker capacity for model {model_key} reached ({model_limit}).")
                if provider_key:
                    provider_total = conn.execute(
                        "SELECT COUNT(*) FROM leases WHERE lease_type='worker' AND provider_id=?",
                        (provider_key,),
                    ).fetchone()[0]
                    if int(provider_total or 0) >= provider_limit:
                        raise LeaseBusy(f"Worker capacity for Provider {provider_key} reached ({provider_limit}).")
                conn.execute(
                    """INSERT INTO leases
                    (lease_id,lease_type,account_key,instance_id,job_id,owner_host,owner_pid,
                     process_start_token,controller_lease_id,instance_root,controller_run_id,pipeline_run_id,
                     model_id,provider_id,role,created_at,heartbeat_at,expires_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        lease_id, "worker", account_key, instance_id, job_id,
                        socket.gethostname(), owner_pid, str(owner_token), controller_lease_id,
                        str(Path(instance_root).resolve()) if instance_root else None,
                        str(controller_run_id or "") or None,
                        str(pipeline_run_id or "") or None,
                        str(model_id or "") or None,
                        str(model_id or "").split("/", 1)[0].strip().lower() or None,
                        str(role or "") or None,
                        now, now, now + max(10.0, float(ttl_seconds)),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise LeaseBusy(f"Worker Job {job_id} already owns a global lease.") from exc
        return Lease(
            lease_id, "worker", account_key, instance_id, job_id,
            socket.gethostname(), owner_pid, str(owner_token), controller_lease_id,
        )

    def transfer_worker_owner(self, lease_id: str, *, pid: int, start_token: str | None) -> None:
        if int(pid) <= 0 or not start_token:
            raise CoordinatorError("Cannot transfer Worker lease to an unverifiable process.")
        now = time.time()
        with self._transaction() as conn:
            cursor = conn.execute(
                """UPDATE leases SET owner_pid=?,process_start_token=?,owner_host=?,
                   heartbeat_at=?,expires_at=? WHERE lease_id=? AND lease_type='worker'""",
                (int(pid), str(start_token), socket.gethostname(), now, now + 120.0, lease_id),
            )
            if cursor.rowcount != 1:
                raise CoordinatorError("Worker lease disappeared before process ownership transfer.")

    def heartbeat(self, lease_id: str, *, ttl_seconds: float = 120.0) -> None:
        now = time.time()
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE leases SET heartbeat_at=?,expires_at=? WHERE lease_id=?",
                (now, now + max(10.0, float(ttl_seconds)), lease_id),
            )
            if cursor.rowcount != 1:
                raise CoordinatorError("Cannot heartbeat a lease that is no longer registered.")

    def release_lease(
        self,
        lease_id: str,
        *,
        account_key: str,
        instance_id: str,
        controller_lease_id: str | None = None,
    ) -> bool:
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
            if row is None:
                return False
            if row["account_key"] != account_key or row["instance_id"] != instance_id:
                raise CoordinatorError("Lease release identity does not match its account/instance owner.")
            if row["lease_type"] == "worker":
                if not controller_lease_id or row["controller_lease_id"] != controller_lease_id:
                    raise CoordinatorError("Worker lease release lacks its owning controller lease identity.")
                job_state = _job_child_process_state(
                    str(row["instance_root"] or ""), str(row["job_id"] or ""), str(row["owner_host"]),
                    {
                        "account_key": row["account_key"], "instance_id": row["instance_id"],
                        "controller_lease_id": row["controller_lease_id"],
                        "controller_run_id": row["controller_run_id"],
                        "pipeline_run_id": row["pipeline_run_id"], "coordinator_lease_id": row["lease_id"],
                        "runtime_root": row["instance_root"],
                    },
                )
                if job_state != "dead":
                    raise LeaseBusy("Worker lease is retained until the exact Supervisor and child are proven gone.")
            else:
                children = conn.execute(
                    "SELECT * FROM leases WHERE lease_type='worker' AND controller_lease_id=?",
                    (lease_id,),
                ).fetchall()
                child_ids = []
                for child in children:
                    job_state = _job_child_process_state(
                        str(child["instance_root"] or ""), str(child["job_id"] or ""), str(child["owner_host"]),
                        {
                            "account_key": child["account_key"], "instance_id": child["instance_id"],
                            "controller_lease_id": child["controller_lease_id"],
                            "controller_run_id": child["controller_run_id"],
                            "pipeline_run_id": child["pipeline_run_id"], "coordinator_lease_id": child["lease_id"],
                        },
                    )
                    if job_state != "dead":
                        raise LeaseBusy("Account lease cannot be released while a Worker process is active or unverified.")
                    child_ids.append(str(child["lease_id"]))
                for child_lease_id in child_ids:
                    conn.execute("DELETE FROM leases WHERE lease_id=?", (child_lease_id,))
            conn.execute("DELETE FROM leases WHERE lease_id=?", (lease_id,))
            return True


    def reserve_request(
        self,
        *,
        account_key: str,
        instance_id: str,
        model_id: str,
        role: str,
        payload_chars: int,
        estimated_tokens: int,
        global_rpm: int = 3,
        global_tpm: int = 1_600_000,
        account_rpm: int = 3,
        account_tpm: int = 1_600_000,
        model_rpm: int = 3,
        model_tpm: int = 1_600_000,
        provider_rpm: int = 3,
        provider_tpm: int = 1_600_000,
        min_interval_seconds: float = 15.0,
        timeout_seconds: float = 3600.0,
        poll_interval_seconds: float = 1.0,
    ) -> tuple[float, int]:
        model = str(model_id or "").strip()
        if model.count("/") != 1:
            raise DispatchDenied("Model identity is incomplete; shared dispatch admission is denied.")
        provider = model.split("/", 1)[0].strip().lower()
        if not provider:
            raise DispatchDenied("Provider identity is incomplete; shared dispatch admission is denied.")
        chars = max(0, int(payload_chars))
        tokens = max(0, int(estimated_tokens))
        for scope_name, limit in (
            ("global", global_tpm), ("account", account_tpm),
            ("model", model_tpm), ("provider", provider_tpm),
        ):
            if limit > 0 and tokens > limit:
                raise DispatchDenied(
                    f"One Worker request exceeds the configured {scope_name} TPM budget."
                )
        started = time.monotonic()
        waited = 0.0
        while True:
            now = time.time()
            wait_for = 0.0
            with self._transaction() as conn:
                self._reap_proven_dead(conn)
                for scope_type, scope_key in (("model", model), ("provider", provider)):
                    row = conn.execute(
                        "SELECT until_ts FROM cooldowns WHERE scope_type=? AND scope_key=?",
                        (scope_type, scope_key),
                    ).fetchone()
                    if row and float(row["until_ts"]) > now:
                        wait_for = max(wait_for, float(row["until_ts"]) - now)
                conn.execute("DELETE FROM request_events WHERE created_at<?", (now - 86400.0,))
                rows = conn.execute(
                    "SELECT * FROM request_events WHERE created_at>? ORDER BY created_at,event_id",
                    (now - 60.0,),
                ).fetchall()
                if global_rpm > 0 and len(rows) >= global_rpm:
                    wait_for = max(wait_for, 60.05 - (now - float(rows[0]["created_at"])))
                if global_tpm > 0 and sum(int(r["estimated_tokens"]) for r in rows) + tokens > global_tpm and rows:
                    wait_for = max(wait_for, 60.05 - (now - float(rows[0]["created_at"])))
                account_rows = [r for r in rows if r["account_key"] == account_key]
                if account_rpm > 0 and len(account_rows) >= account_rpm:
                    wait_for = max(wait_for, 60.05 - (now - float(account_rows[0]["created_at"])))
                if account_tpm > 0 and sum(int(r["estimated_tokens"]) for r in account_rows) + tokens > account_tpm and account_rows:
                    wait_for = max(wait_for, 60.05 - (now - float(account_rows[0]["created_at"])))
                model_rows = [r for r in rows if r["model_id"] == model]
                if model_rpm > 0 and len(model_rows) >= model_rpm:
                    wait_for = max(wait_for, 60.05 - (now - float(model_rows[0]["created_at"])))
                if model_tpm > 0 and sum(int(r["estimated_tokens"]) for r in model_rows) + tokens > model_tpm and model_rows:
                    wait_for = max(wait_for, 60.05 - (now - float(model_rows[0]["created_at"])))
                provider_rows = [r for r in rows if r["provider_id"] == provider]
                if provider_rpm > 0 and len(provider_rows) >= provider_rpm:
                    wait_for = max(wait_for, 60.05 - (now - float(provider_rows[0]["created_at"])))
                if provider_tpm > 0 and sum(int(r["estimated_tokens"]) for r in provider_rows) + tokens > provider_tpm and provider_rows:
                    wait_for = max(wait_for, 60.05 - (now - float(provider_rows[0]["created_at"])))
                latest = conn.execute(
                    "SELECT MAX(created_at) AS latest FROM request_events"
                ).fetchone()["latest"]
                if latest is not None and min_interval_seconds > 0:
                    wait_for = max(wait_for, float(min_interval_seconds) - (now - float(latest)))
                if wait_for <= 0:
                    cursor = conn.execute(
                        """INSERT INTO request_events
                        (created_at,account_key,instance_id,model_id,provider_id,role,payload_chars,estimated_tokens,waited_seconds)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                        (now, account_key, instance_id, model, provider, str(role or ""), chars, tokens, waited),
                    )
                    return waited, int(cursor.lastrowid)
            if time.monotonic() - started + wait_for > timeout_seconds:
                raise DispatchDenied(
                    f"Shared request limits/cooldown would require another {wait_for:.1f}s; dispatch timed out safely."
                )
            delay = min(max(0.05, float(poll_interval_seconds)), max(0.05, wait_for))
            time.sleep(delay)
            waited += delay

    def reconcile_request(self, event_id: int, actual_tokens: int) -> None:
        if int(event_id) <= 0 or int(actual_tokens) < 0:
            raise ValueError("Request reconciliation requires a positive event ID and non-negative token count.")
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE request_events SET estimated_tokens=? WHERE event_id=?",
                (int(actual_tokens), int(event_id)),
            )
            if cursor.rowcount != 1:
                raise CoordinatorError(
                    "Request usage reservation could not be reconciled to its actual usage."
                )


    def cooldown_remaining(self, scope_type: str, scope_key: str) -> tuple[float, str]:
        if scope_type not in {"model", "provider"} or not scope_key:
            raise ValueError("Cooldown lookup requires model/provider scope and a non-empty key.")
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT until_ts,reason FROM cooldowns WHERE scope_type=? AND scope_key=?",
                (scope_type, scope_key),
            ).fetchone()
            if row is None:
                return 0.0, ""
            remaining = max(0.0, float(row["until_ts"]) - time.time())
            return remaining, str(row["reason"] or "") if remaining > 0 else ""


    def set_cooldown(
        self,
        *,
        scope_type: str,
        scope_key: str,
        seconds: float,
        reason: str,
    ) -> None:
        if scope_type not in {"model", "provider"} or not scope_key:
            raise ValueError("Cooldown scope must be model or provider with a non-empty key.")
        raw_reason = str(reason or "").strip().upper()
        if raw_reason in {"EMPTY", "EMPTY_OUTPUT", "NO_OUTPUT"} or "EMPTY OUTPUT" in raw_reason:
            safe_reason = "EMPTY_OUTPUT"
        elif "429" in raw_reason:
            safe_reason = "HTTP_429"
        elif "RATE" in raw_reason and "LIMIT" in raw_reason:
            safe_reason = "RATE_LIMIT"
        elif "UNAVAILABLE" in raw_reason:
            safe_reason = f"{scope_type.upper()}_UNAVAILABLE"
        else:
            safe_reason = "COOLDOWN_TRIGGERED"
        until = time.time() + max(0.0, float(seconds))
        now = time.time()
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO cooldowns(scope_type,scope_key,until_ts,reason,updated_at)
                VALUES(?,?,?,?,?) ON CONFLICT(scope_type,scope_key) DO UPDATE SET
                until_ts=MAX(cooldowns.until_ts,excluded.until_ts),
                reason=excluded.reason,updated_at=excluded.updated_at""",
                (scope_type, scope_key, until, safe_reason, now),
            )

    def reserve_budget(
        self,
        *,
        job_id: str,
        account_key: str,
        instance_id: str,
        estimated_cost_usd: float | None,
        account_daily_limit_usd: float,
        global_daily_limit_usd: float,
    ) -> None:
        if estimated_cost_usd is None or not math.isfinite(float(estimated_cost_usd)) or estimated_cost_usd < 0:
            raise DispatchDenied("Unknown or invalid estimated cost; budget reservation is denied.")
        amount = float(estimated_cost_usd)
        now = time.time()
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT job_id FROM budget_reservations WHERE job_id=?", (job_id,)
            ).fetchone()
            if existing:
                raise DispatchDenied(f"Budget for Job {job_id} has already been reserved.")
            rows = conn.execute(
                "SELECT account_key,reserved_usd,actual_usd,state FROM budget_reservations WHERE created_at>=?",
                (day_start,),
            ).fetchall()
            global_used = sum(float(r["actual_usd"] if r["actual_usd"] is not None else r["reserved_usd"]) for r in rows)
            account_used = sum(
                float(r["actual_usd"] if r["actual_usd"] is not None else r["reserved_usd"])
                for r in rows if r["account_key"] == account_key
            )
            if global_used + amount > float(global_daily_limit_usd) + 1e-12:
                raise DispatchDenied("Global daily budget limit would be exceeded; dispatch is blocked.")
            if account_used + amount > float(account_daily_limit_usd) + 1e-12:
                raise DispatchDenied(f"Daily budget limit for {account_key} would be exceeded; dispatch is blocked.")
            conn.execute(
                """INSERT INTO budget_reservations
                (job_id,account_key,instance_id,reserved_usd,actual_usd,state,created_at,settled_at)
                VALUES(?,?,?,?,NULL,'reserved',?,NULL)""",
                (job_id, account_key, instance_id, amount, now),
            )

    def settle_budget(self, job_id: str, actual_cost_usd: float | None) -> None:
        if actual_cost_usd is None or not math.isfinite(float(actual_cost_usd)) or actual_cost_usd < 0:
            # Unknown usage remains reserved and therefore continues to consume budget.
            return
        with self._transaction() as conn:
            cursor = conn.execute(
                """UPDATE budget_reservations SET actual_usd=?,state='settled',settled_at=?
                WHERE job_id=? AND state='reserved'""",
                (float(actual_cost_usd), time.time(), job_id),
            )
            if cursor.rowcount not in (0, 1):
                raise CoordinatorError("Budget reconciliation affected an unexpected number of reservations.")

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._transaction() as conn:
            self._reap_proven_dead(conn)
            leases = [dict(row) for row in conn.execute(
                "SELECT lease_id,lease_type,account_key,instance_id,job_id,owner_host,owner_pid,"
                "controller_run_id,pipeline_run_id,model_id,provider_id,role,heartbeat_at,expires_at FROM leases "
                "ORDER BY lease_type,account_key,created_at"
            ).fetchall()]
            request_rows = conn.execute(
                "SELECT account_key,instance_id,model_id,provider_id,estimated_tokens,waited_seconds "
                "FROM request_events WHERE created_at>? ORDER BY created_at,event_id",
                (now - 60.0,),
            ).fetchall()
            worker_rows = [row for row in leases if row["lease_type"] == "worker"]
            def _group_count(rows, key):
                grouped: dict[str, int] = {}
                for row in rows:
                    value = str(row[key] or "unknown")
                    grouped[value] = grouped.get(value, 0) + 1
                return grouped
            cooldowns = [dict(row) for row in conn.execute(
                "SELECT scope_type,scope_key,MAX(0,until_ts-?) AS remaining_seconds,reason "
                "FROM cooldowns WHERE until_ts>? ORDER BY scope_type,scope_key",
                (now, now),
            ).fetchall()]
            budgets = [dict(row) for row in conn.execute(
                "SELECT account_key,instance_id,job_id,reserved_usd,actual_usd,state,created_at "
                "FROM budget_reservations WHERE created_at>=? ORDER BY created_at",
                (datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),),
            ).fetchall()]
        return {
            "schema_version": self.SCHEMA_VERSION,
            "database": str(self.database),
            "leases": leases,
            "worker_capacity": {
                "active": len(worker_rows),
                "by_account": _group_count(worker_rows, "account_key"),
                "by_model": _group_count(worker_rows, "model_id"),
                "by_provider": _group_count(worker_rows, "provider_id"),
            },
            "request_window_60s": {
                "total_requests": len(request_rows),
                "estimated_tokens": sum(int(row["estimated_tokens"]) for row in request_rows),
                "waited_seconds": round(sum(float(row["waited_seconds"] or 0) for row in request_rows), 3),
                "by_account": _group_count(request_rows, "account_key"),
                "by_model": _group_count(request_rows, "model_id"),
                "by_provider": _group_count(request_rows, "provider_id"),
            },
            "cooldowns": cooldowns,
            "daily_budget": budgets,
        }
