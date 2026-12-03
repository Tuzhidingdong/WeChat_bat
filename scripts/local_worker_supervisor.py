"""Local Persistent Supervisor & Runner Adapter for OpenCode CLI v2.2.6.

Honest capability boundary:
- OpenCode CLI v2.2.6 runs with `--standalone` as a synchronous blocking subprocess.
- It does NOT support native cross-process `reattach <job_id>`.
- Therefore, if both the local Supervisor and CLI child terminate, the state MUST
  be marked `outcome_unknown` (never faked as `completed` or blindly re-dispatched).
- If the foreground BAT exits while the local Supervisor + CLI child remain alive,
  a subsequent BAT invocation reconnects to the same Supervisor via its state file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class RemoteState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class LocalWorkflowState(str, Enum):
    SUBMITTED = "submitted"
    WAITING = "waiting"
    RESUMABLE = "resumable"
    RESULT_COLLECTED = "result_collected"
    VALIDATION_FAILED = "validation_failed"
    ACCEPTED = "accepted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    TERMINAL_FAILURE = "terminal_failure"


@dataclass
class SupervisorTaskState:
    chunk_id: str
    attempt_id: str
    job_id: str
    supervisor_pid: int
    child_pid: int | None
    remote_state: str
    local_state: str
    output_path: str
    updated_at: str
    child_exit_code: int | None = None
    finished_at: str | None = None
    supervisor_start_token: str | None = None
    child_start_token: str | None = None
    account_key: str | None = None
    instance_id: str | None = None
    coordinator_lease_id: str | None = None
    controller_run_id: str | None = None
    pipeline_run_id: str | None = None
    runtime_root: str | None = None
    schema_version: int = 5


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False



def _process_start_token(pid: int) -> str | None:
    """Return a stable OS process-creation token for PID-reuse protection."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            handle = open_process(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                created, exited, kernel_time, user_time = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                get_times = kernel32.GetProcessTimes
                get_times.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                    ctypes.POINTER(FILETIME),
                ]
                get_times.restype = wintypes.BOOL
                if not get_times(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                ):
                    return None
                ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
                return f"windows:{ticks}"
            finally:
                close_handle = kernel32.CloseHandle
                close_handle.argtypes = [wintypes.HANDLE]
                close_handle.restype = wintypes.BOOL
                close_handle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            remainder = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1]
            fields = remainder.split()
            return f"linux:{fields[19]}" if len(fields) > 19 else None
        except (OSError, IndexError):
            return None
    try:
        import psutil
        return f"psutil:{psutil.Process(pid).create_time():.6f}"
    except Exception:
        return None


class LocalWorkerSupervisor:
    """Manages local CLI subprocess lifecycle and single-instance chunk ownership."""

    def __init__(self, state_dir: Path, pid_checker: Callable[[int | None], bool] = _pid_alive) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._pid_alive = pid_checker

    def _state_file(self, chunk_id: str) -> Path:
        return self.state_dir / f"{chunk_id}.supervisor.json"

    def load_state(self, chunk_id: str) -> SupervisorTaskState | None:
        p = self._state_file(chunk_id)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return SupervisorTaskState(**data)

    def save_state(self, st: SupervisorTaskState) -> None:
        p = self._state_file(st.chunk_id)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(st), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)

    def can_dispatch(self, chunk_id: str) -> tuple[bool, str]:
        """Prevent duplicate dispatch if a live Supervisor/child owns the chunk or state is unknown."""
        st = self.load_state(chunk_id)
        if st is None:
            return True, "no_prior_state"
        if st.local_state in {LocalWorkflowState.ACCEPTED.value, LocalWorkflowState.RESULT_COLLECTED.value}:
            return False, f"already_{st.local_state}"
        if st.local_state == LocalWorkflowState.OUTCOME_UNKNOWN.value:
            return False, "outcome_unknown_requires_reconciliation"
        if self._pid_alive(st.supervisor_pid) or self._pid_alive(st.child_pid):
            return False, "active_supervisor_or_child_running"
        return False, "unreconciled_prior_process_exit"

    def reconcile_on_reconnect(self, chunk_id: str) -> SupervisorTaskState | None:
        """Reconcile local state when a new BAT/caller reconnects."""
        st = self.load_state(chunk_id)
        if st is None:
            return None
        sup_alive = self._pid_alive(st.supervisor_pid)
        child_alive = self._pid_alive(st.child_pid)
        if sup_alive or child_alive:
            st.local_state = LocalWorkflowState.WAITING.value
            st.remote_state = RemoteState.RUNNING.value
        elif Path(st.output_path).is_file() and Path(st.output_path).stat().st_size > 0:
            st.local_state = LocalWorkflowState.RESULT_COLLECTED.value
            st.remote_state = RemoteState.COMPLETED.value
        else:
            st.local_state = LocalWorkflowState.OUTCOME_UNKNOWN.value
            st.remote_state = RemoteState.UNKNOWN.value
        st.updated_at = datetime.now(timezone.utc).isoformat()
        self.save_state(st)
        return st


def spawn_detached_supervisor(
    state_dir: Path,
    chunk_id: str,
    attempt_id: str,
    job_id: str,
    output_path: Path,
    child_cmd: list[str],
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    cwd: str | None = None,
    account_key: str | None = None,
    instance_id: str | None = None,
    coordinator_lease_id: str | None = None,
    controller_run_id: str | None = None,
    pipeline_run_id: str | None = None,
    runtime_root: str | None = None,
) -> int:
    """Launch an independent detached Supervisor process that owns the child CLI subprocess."""
    import sys

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--state-dir",
        str(state_dir),
        "--chunk-id",
        chunk_id,
        "--attempt-id",
        attempt_id,
        "--job-id",
        job_id,
        "--output-path",
        str(output_path),
    ]
    if stdout_path is not None:
        cmd.extend(["--stdout-path", str(stdout_path)])
    if stderr_path is not None:
        cmd.extend(["--stderr-path", str(stderr_path)])
    if cwd is not None:
        cmd.extend(["--cwd", str(cwd)])
    if account_key:
        cmd.extend(["--account-key", str(account_key)])
    if instance_id:
        cmd.extend(["--instance-id", str(instance_id)])
    if coordinator_lease_id:
        cmd.extend(["--coordinator-lease-id", str(coordinator_lease_id)])
    if controller_run_id:
        cmd.extend(["--controller-run-id", str(controller_run_id)])
    if pipeline_run_id:
        cmd.extend(["--pipeline-run-id", str(pipeline_run_id)])
    if runtime_root:
        cmd.extend(["--runtime-root", str(runtime_root)])
    cmd.extend(["--", *child_cmd])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    return proc.pid


def _cli_main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--chunk-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output-path", required=True)
    parser.add_argument("--stdout-path", default="")
    parser.add_argument("--stderr-path", default="")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--account-key", default="")
    parser.add_argument("--instance-id", default="")
    parser.add_argument("--coordinator-lease-id", default="")
    parser.add_argument("--controller-run-id", default="")
    parser.add_argument("--pipeline-run-id", default="")
    parser.add_argument("--runtime-root", default="")
    parser.add_argument("child_cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    child_cmd = [c for c in args.child_cmd if c != "--"]

    sup = LocalWorkerSupervisor(Path(args.state_dir))
    stdout_f = open(args.stdout_path, "wb") if args.stdout_path else None
    stderr_f = open(args.stderr_path, "wb") if args.stderr_path else None
    try:
        child = subprocess.Popen(
            child_cmd,
            cwd=args.cwd or None,
            stdin=subprocess.DEVNULL,
            stdout=stdout_f if stdout_f is not None else None,
            stderr=stderr_f if stderr_f is not None else None,
        )
    finally:
        if stdout_f is not None:
            stdout_f.close()
        if stderr_f is not None:
            stderr_f.close()
    st = SupervisorTaskState(
        chunk_id=args.chunk_id,
        attempt_id=args.attempt_id,
        job_id=args.job_id,
        supervisor_pid=os.getpid(),
        child_pid=child.pid,
        remote_state=RemoteState.RUNNING.value,
        local_state=LocalWorkflowState.WAITING.value,
        output_path=args.output_path,
        updated_at=datetime.now(timezone.utc).isoformat(),
        supervisor_start_token=_process_start_token(os.getpid()),
        child_start_token=_process_start_token(child.pid),
        account_key=args.account_key or None,
        instance_id=args.instance_id or None,
        coordinator_lease_id=args.coordinator_lease_id or None,
        controller_run_id=args.controller_run_id or None,
        pipeline_run_id=args.pipeline_run_id or None,
        runtime_root=args.runtime_root or None,
    )
    sup.save_state(st)
    rc = child.wait()
    out_p = Path(args.output_path)
    if rc == 0 and out_p.is_file() and out_p.stat().st_size > 0:
        st.remote_state = RemoteState.COMPLETED.value
        st.local_state = LocalWorkflowState.RESULT_COLLECTED.value
    else:
        st.remote_state = RemoteState.FAILED.value
        st.local_state = LocalWorkflowState.TERMINAL_FAILURE.value
    st.child_exit_code = int(rc)
    st.finished_at = datetime.now(timezone.utc).isoformat()
    st.updated_at = st.finished_at
    sup.save_state(st)


if __name__ == "__main__":
    _cli_main()
