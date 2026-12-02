"""Runtime identity and integration helpers for isolated account instances."""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from scripts.global_worker_coordinator import (
    CoordinatorError,
    GlobalWorkerCoordinator,
    Lease,
    LeaseBusy,
    process_start_token,
)


_HEARTBEAT_LOCK = threading.RLock()
_HEARTBEAT_THREADS: dict[str, tuple[threading.Event, threading.Thread]] = {}
_COORDINATOR_CACHE_LOCK = threading.RLock()
_COORDINATOR_CACHE: dict[str, GlobalWorkerCoordinator] = {}


def _start_lease_heartbeat(coordinator: GlobalWorkerCoordinator, lease_id: str) -> None:
    stop = threading.Event()
    def run() -> None:
        while not stop.wait(30.0):
            try:
                coordinator.heartbeat(lease_id, ttl_seconds=90.0)
            except Exception as exc:
                print(
                    f"[Parallel coordinator] lease heartbeat failed ({type(exc).__name__}); "
                    "new dispatch remains fail-closed.",
                    flush=True,
                )
                return
    thread = threading.Thread(target=run, name=f"wechat-lease-{lease_id[:8]}", daemon=True)
    with _HEARTBEAT_LOCK:
        old = _HEARTBEAT_THREADS.pop(lease_id, None)
        if old:
            old[0].set()
        _HEARTBEAT_THREADS[lease_id] = (stop, thread)
    thread.start()


def _stop_lease_heartbeat(lease_id: str) -> None:
    with _HEARTBEAT_LOCK:
        item = _HEARTBEAT_THREADS.pop(lease_id, None)
    if item:
        item[0].set()
        if item[1] is not threading.current_thread():
            item[1].join(timeout=2.0)


@dataclass(frozen=True)
class ParallelIdentity:
    account_key: str
    instance_id: str
    instance_root: Path
    coordinator_database: Path


def parallel_enabled() -> bool:
    return os.environ.get("WECHAT_PARALLEL_RUNTIME", "").strip() == "1"


def load_parallel_identity(project_root: str | Path | None = None) -> ParallelIdentity | None:
    if not parallel_enabled():
        return None
    root = Path(project_root or Path(__file__).resolve().parents[1]).expanduser().resolve()
    marker = root / ".parallel_instance.json"
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError(
            f"Parallel mode is enabled but instance identity is missing/unreadable: {marker}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise CoordinatorError("Parallel instance marker has an unsupported schema.")
    account = str(payload.get("account_key") or "").strip()
    instance_id = str(payload.get("instance_id") or "").strip()
    if account not in {"guoke_lowcarbon", "research_subscription"} or not instance_id:
        raise CoordinatorError("Parallel instance marker has an invalid account or instance identity.")
    env_account = os.environ.get("WECHAT_PARALLEL_ACCOUNT_KEY", "").strip()
    if env_account and env_account != account:
        raise CoordinatorError("Parallel account environment does not match the instance marker.")
    env_instance = os.environ.get("WECHAT_PARALLEL_INSTANCE_ID", "").strip()
    if env_instance and env_instance != instance_id:
        raise CoordinatorError("Parallel instance environment does not match the instance marker.")
    db_value = os.environ.get("WECHAT_PARALLEL_COORDINATOR_DB", "").strip()
    if not db_value:
        raise CoordinatorError("WECHAT_PARALLEL_COORDINATOR_DB is required in parallel runtime mode.")
    database = Path(db_value).expanduser().resolve()
    if database == root or root in database.parents:
        raise CoordinatorError("The shared coordinator database must be outside the account instance root.")
    return ParallelIdentity(account, instance_id, root, database)


def coordinator_for(project_root: str | Path | None = None) -> tuple[ParallelIdentity, GlobalWorkerCoordinator] | None:
    identity = load_parallel_identity(project_root)
    if identity is None:
        return None
    key = str(identity.coordinator_database)
    with _COORDINATOR_CACHE_LOCK:
        coordinator = _COORDINATOR_CACHE.get(key)
        if coordinator is None:
            coordinator = GlobalWorkerCoordinator(identity.coordinator_database)
            _COORDINATOR_CACHE[key] = coordinator
    return identity, coordinator


def acquire_controller_lease(
    project_root: str | Path,
    account_key: str,
    *,
    controller_run_id: str | None = None,
    pipeline_run_id: str | None = None,
) -> tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None:
    pair = coordinator_for(project_root)
    if pair is None:
        return None
    identity, coordinator = pair
    if account_key != identity.account_key:
        raise CoordinatorError(
            f"Instance for {identity.account_key} cannot acquire account lease for {account_key}."
        )
    lease = coordinator.acquire_account_lease(
        account_key=identity.account_key,
        instance_id=identity.instance_id,
        pid=os.getpid(),
        start_token=process_start_token(os.getpid()),
        controller_run_id=controller_run_id,
        pipeline_run_id=pipeline_run_id,
    )
    os.environ["WECHAT_PARALLEL_ACCOUNT_LEASE_ID"] = lease.lease_id
    _start_lease_heartbeat(coordinator, lease.lease_id)
    return coordinator, identity, lease


def release_controller_lease(
    acquired: tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None,
) -> None:
    if acquired is None:
        return
    coordinator, identity, lease = acquired
    deadline = time.monotonic() + max(
        1.0, float(os.environ.get("WECHAT_PARALLEL_ACCOUNT_RELEASE_WAIT_SECONDS", "10"))
    )
    while True:
        try:
            coordinator.release_lease(
                lease.lease_id,
                account_key=identity.account_key,
                instance_id=identity.instance_id,
            )
            break
        except LeaseBusy:
            if time.monotonic() >= deadline:
                # Keep the heartbeat and account lease so a later controller cannot
                # reuse the account while a detached Worker is still active/unknown.
                raise
            time.sleep(0.25)
    _stop_lease_heartbeat(lease.lease_id)
    if os.environ.get("WECHAT_PARALLEL_ACCOUNT_LEASE_ID") == lease.lease_id:
        os.environ.pop("WECHAT_PARALLEL_ACCOUNT_LEASE_ID", None)


def heartbeat_parallel_job(project_root: str | Path, record: dict[str, Any]) -> None:
    lease_id = str(record.get("coordinator_lease_id") or "").strip()
    if not lease_id:
        return
    pair = coordinator_for(project_root)
    if pair is None:
        raise CoordinatorError("Worker lease heartbeat requested outside parallel mode.")
    _identity, coordinator = pair
    coordinator.heartbeat(lease_id, ttl_seconds=120.0)


def reserve_parallel_request(
    *,
    model_id: str,
    role: str,
    payload_chars: int,
    estimated_tokens: int,
) -> tuple[float, int]:
    pair = coordinator_for()
    if pair is None:
        return 0.0, 0
    identity, coordinator = pair
    return coordinator.reserve_request(
        account_key=identity.account_key,
        instance_id=identity.instance_id,
        model_id=model_id,
        role=role,
        payload_chars=payload_chars,
        estimated_tokens=estimated_tokens,
        global_rpm=int(os.environ.get("WECHAT_PARALLEL_GLOBAL_MAX_RPM", "3")),
        global_tpm=int(os.environ.get("WECHAT_PARALLEL_GLOBAL_MAX_TPM", "1600000")),
        account_rpm=int(os.environ.get("WECHAT_PARALLEL_ACCOUNT_MAX_RPM", "3")),
        account_tpm=int(os.environ.get("WECHAT_PARALLEL_ACCOUNT_MAX_TPM", "1600000")),
        model_rpm=int(os.environ.get("WECHAT_WORKER_MODEL_MAX_RPM", "3")),
        model_tpm=int(os.environ.get("WECHAT_WORKER_MODEL_MAX_TPM", "1600000")),
        provider_rpm=int(os.environ.get("WECHAT_PARALLEL_PROVIDER_MAX_RPM", "3")),
        provider_tpm=int(os.environ.get("WECHAT_PARALLEL_PROVIDER_MAX_TPM", "1600000")),
        min_interval_seconds=float(os.environ.get("WECHAT_WORKER_DISPATCH_INTERVAL", "15.0")),
        timeout_seconds=float(os.environ.get("WECHAT_PARALLEL_DISPATCH_WAIT_TIMEOUT", "3600")),
    )


def reconcile_parallel_request(event_id: int, actual_tokens: int) -> None:
    pair = coordinator_for()
    if pair is None:
        raise CoordinatorError("Request usage reconciliation was requested outside parallel mode.")
    _identity, coordinator = pair
    coordinator.reconcile_request(int(event_id), int(actual_tokens))


def reserve_parallel_worker(
    *,
    project_root: str | Path,
    job_id: str,
    model_id: str | None = None,
    role: str | None = None,
) -> tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None:
    pair = coordinator_for(project_root)
    if pair is None:
        return None
    identity, coordinator = pair
    controller_lease_id = os.environ.get("WECHAT_PARALLEL_ACCOUNT_LEASE_ID", "").strip()
    if not controller_lease_id:
        raise CoordinatorError("Parallel Worker dispatch has no owning account lease.")
    deadline = time.monotonic() + max(1.0, float(os.environ.get("WECHAT_PARALLEL_WORKER_WAIT_TIMEOUT", "3600")))
    while True:
        try:
            lease = coordinator.acquire_worker_lease(
                account_key=identity.account_key,
                instance_id=identity.instance_id,
                job_id=job_id,
                controller_lease_id=controller_lease_id,
                global_limit=int(os.environ.get("WECHAT_PARALLEL_GLOBAL_MAX_WORKERS", "2")),
                account_limit=int(os.environ.get("WECHAT_PARALLEL_ACCOUNT_MAX_WORKERS", "1")),
                model_limit=int(os.environ.get("WECHAT_PARALLEL_MODEL_MAX_WORKERS", "2")),
                provider_limit=int(os.environ.get("WECHAT_PARALLEL_PROVIDER_MAX_WORKERS", "2")),
                pid=os.getpid(),
                start_token=process_start_token(os.getpid()),
                instance_root=identity.instance_root,
                model_id=model_id,
                role=role,
                controller_run_id=os.environ.get("WECHAT_PARALLEL_CONTROLLER_RUN_ID"),
                pipeline_run_id=os.environ.get("WECHAT_PARALLEL_PIPELINE_RUN_ID"),
            )
            return coordinator, identity, lease
        except Exception as exc:
            from scripts.global_worker_coordinator import LeaseBusy
            if not isinstance(exc, LeaseBusy):
                raise
            if time.monotonic() >= deadline:
                raise CoordinatorError("Timed out waiting for a global Worker slot; no Worker was dispatched.") from exc
            time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def transfer_parallel_worker_owner(
    acquired: tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None,
    pid: int | None,
    token: str | None,
) -> None:
    if acquired is None:
        return
    if not pid or not token:
        raise CoordinatorError("Detached Worker Supervisor process identity is not verifiable.")
    coordinator, _identity, lease = acquired
    coordinator.transfer_worker_owner(lease.lease_id, pid=int(pid), start_token=token)


def release_parallel_worker(
    acquired: tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None,
    *,
    terminal_state: str,
    actual_cost_usd: float | None = None,
) -> None:
    if acquired is None:
        return
    if str(terminal_state).lower() not in {
        "completed", "failed", "interrupted", "cancelled", "rejected", "start_failed"
    }:
        return
    coordinator, identity, lease = acquired
    if lease.job_id:
        coordinator.settle_budget(lease.job_id, actual_cost_usd)
    controller_lease_id = lease.controller_lease_id or os.environ.get(
        "WECHAT_PARALLEL_ACCOUNT_LEASE_ID", ""
    ).strip()
    try:
        coordinator.release_lease(
            lease.lease_id,
            account_key=identity.account_key,
            instance_id=identity.instance_id,
            controller_lease_id=controller_lease_id,
        )
    except LeaseBusy:
        # Terminal output may be persisted just before the detached Supervisor
        # exits. Keep the lease; the next dispatch reaps it only after identity
        # and sidecar reconciliation prove both processes are gone.
        return


def reserve_parallel_budget(
    acquired: tuple[GlobalWorkerCoordinator, ParallelIdentity, Lease] | None,
    *,
    job_id: str,
    estimated_cost_usd: float | None,
) -> None:
    if acquired is None:
        return
    coordinator, identity, _lease = acquired
    coordinator.reserve_budget(
        job_id=job_id,
        account_key=identity.account_key,
        instance_id=identity.instance_id,
        estimated_cost_usd=estimated_cost_usd,
        account_daily_limit_usd=float(os.environ.get("WECHAT_PARALLEL_ACCOUNT_DAILY_BUDGET_USD", "0")),
        global_daily_limit_usd=float(os.environ.get("WECHAT_PARALLEL_GLOBAL_DAILY_BUDGET_USD", "0")),
    )


def reserve_parallel_request(
    *,
    model_id: str,
    role: str,
    payload_chars: int,
    estimated_tokens: int,
) -> tuple[float, int]:
    pair = coordinator_for()
    if pair is None:
        return 0.0, 0
    identity, coordinator = pair
    return coordinator.reserve_request(
        account_key=identity.account_key,
        instance_id=identity.instance_id,
        model_id=model_id,
        role=role,
        payload_chars=payload_chars,
        estimated_tokens=estimated_tokens,
        global_rpm=int(os.environ.get("WECHAT_PARALLEL_GLOBAL_MAX_RPM", "3")),
        global_tpm=int(os.environ.get("WECHAT_PARALLEL_GLOBAL_MAX_TPM", "1600000")),
        account_rpm=int(os.environ.get("WECHAT_PARALLEL_ACCOUNT_MAX_RPM", "3")),
        account_tpm=int(os.environ.get("WECHAT_PARALLEL_ACCOUNT_MAX_TPM", "1600000")),
        model_rpm=int(os.environ.get("WECHAT_WORKER_MODEL_MAX_RPM", "3")),
        model_tpm=int(os.environ.get("WECHAT_WORKER_MODEL_MAX_TPM", "1600000")),
        provider_rpm=int(os.environ.get("WECHAT_PARALLEL_PROVIDER_MAX_RPM", "3")),
        provider_tpm=int(os.environ.get("WECHAT_PARALLEL_PROVIDER_MAX_TPM", "1600000")),
        min_interval_seconds=float(os.environ.get("WECHAT_WORKER_DISPATCH_INTERVAL", "15.0")),
        timeout_seconds=float(os.environ.get("WECHAT_PARALLEL_DISPATCH_WAIT_TIMEOUT", "3600")),
    )


def reconcile_parallel_request(event_id: int, actual_tokens: int) -> None:
    pair = coordinator_for()
    if pair is None:
        raise CoordinatorError("Request usage reconciliation was requested outside parallel mode.")
    _identity, coordinator = pair
    coordinator.reconcile_request(int(event_id), int(actual_tokens))


def shared_parallel_cooldown(model_id: str) -> tuple[float, str]:
    pair = coordinator_for()
    if pair is None:
        return 0.0, ""
    _identity, coordinator = pair
    model = str(model_id or "").strip()
    if model.count("/") != 1:
        return 0.0, ""
    provider = model.split("/", 1)[0].strip().lower()
    model_wait, model_reason = coordinator.cooldown_remaining("model", model)
    provider_wait, provider_reason = coordinator.cooldown_remaining("provider", provider)
    if provider_wait >= model_wait:
        return provider_wait, provider_reason
    return model_wait, model_reason


def publish_parallel_cooldown(model_id: str, seconds: float, reason: str) -> None:
    pair = coordinator_for()
    if pair is None:
        return
    _identity, coordinator = pair
    model = str(model_id or "").strip()
    if not model or model.count("/") != 1:
        return
    provider = model.split("/", 1)[0].lower()
    coordinator.set_cooldown(scope_type="model", scope_key=model, seconds=seconds, reason=reason)
    if str(reason or "").upper() != "EMPTY_OUTPUT":
        coordinator.set_cooldown(scope_type="provider", scope_key=provider, seconds=seconds, reason=reason)


def actual_parallel_cost(
    authorization_context: dict[str, Any] | None,
    model_id: str,
    usage: dict[str, Any] | None,
) -> float | None:
    if not isinstance(authorization_context, dict):
        return None
    rows = authorization_context.get("allowed_model_pricing")
    if not isinstance(rows, list):
        return None
    row = next(
        (item for item in rows if isinstance(item, dict) and item.get("model_id") == model_id),
        None,
    )
    if not isinstance(row, dict):
        return None
    rates = [row.get(key) for key in ("input", "output", "cache_read", "cache_write")]
    if str(row.get("pricing_class") or "").lower() == "free" and all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) == 0.0
        for value in rates
    ):
        return 0.0
    usage = usage if isinstance(usage, dict) else {}
    aliases = (
        ("input_tokens", "prompt_tokens", "inputTokens"),
        ("output_tokens", "completion_tokens", "outputTokens"),
        ("cache_read_tokens", "cache_read_input_tokens", "cacheReadTokens"),
        ("cache_write_tokens", "cache_creation_input_tokens", "cacheWriteTokens"),
    )
    total = 0.0
    for index, rate in enumerate(rates):
        count = next((usage.get(alias) for alias in aliases[index] if usage.get(alias) is not None), None)
        if count is None and index >= 2 and isinstance(rate, (int, float)) and float(rate) == 0.0:
            count = 0
        if not isinstance(count, (int, float)) or isinstance(count, bool):
            return None
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            return None
        total += max(0.0, float(count)) * max(0.0, float(rate)) / 1_000_000.0
    return total


def release_parallel_job(
    project_root: str | Path,
    record: dict[str, Any],
    *,
    terminal_state: str,
    usage: dict[str, Any] | None = None,
) -> None:
    lease_id = str(record.get("coordinator_lease_id") or "").strip()
    if not lease_id:
        return
    pair = coordinator_for(project_root)
    if pair is None:
        raise CoordinatorError("A Worker record has a coordinator lease but parallel mode is disabled.")
    identity, coordinator = pair
    lease = Lease(
        lease_id,
        "worker",
        identity.account_key,
        identity.instance_id,
        str(record.get("job_id") or ""),
        str(record.get("owner_host") or ""),
        int(record.get("pid") or 0),
        str(record.get("process_start_token") or ""),
        str(record.get("controller_lease_id") or os.environ.get("WECHAT_PARALLEL_ACCOUNT_LEASE_ID") or ""),
    )
    release_parallel_worker(
        (coordinator, identity, lease),
        terminal_state=terminal_state,
        actual_cost_usd=actual_parallel_cost(
            record.get("authorization_context"),
            str(record.get("model_id") or ""),
            usage if usage is not None else record.get("usage"),
        ),
    )


def parallel_status(project_root: str | Path | None = None) -> dict[str, Any]:
    pair = coordinator_for(project_root)
    if pair is None:
        return {"enabled": False}
    identity, coordinator = pair
    return {
        "enabled": True,
        "account_key": identity.account_key,
        "instance_id": identity.instance_id,
        "coordinator": coordinator.snapshot(),
    }
