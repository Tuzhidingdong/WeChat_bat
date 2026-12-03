from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from scripts.global_worker_coordinator import (
    DispatchDenied,
    GlobalWorkerCoordinator,
    LeaseBusy,
    process_start_token,
)


def _try_account_lease(database: str, account: str, instance: str, queue) -> None:
    coordinator = GlobalWorkerCoordinator(database)
    try:
        lease = coordinator.acquire_account_lease(
            account_key=account,
            instance_id=instance,
            pid=os.getpid(),
            start_token=process_start_token(os.getpid()),
        )
        queue.put(("ok", lease.lease_id))
        time.sleep(0.2)
    except LeaseBusy:
        queue.put(("busy", ""))


def _try_worker_lease(database: str, account: str, instance: str, barrier, queue) -> None:
    coordinator = GlobalWorkerCoordinator(database)
    try:
        account_lease = coordinator.acquire_account_lease(
            account_key=account, instance_id=instance,
        )
        barrier.wait(timeout=5)
        worker_lease = coordinator.acquire_worker_lease(
            account_key=account,
            instance_id=instance,
            job_id=f"job-{account}",
            controller_lease_id=account_lease.lease_id,
            global_limit=1,
            account_limit=1,
        )
        queue.put(("ok", account, worker_lease.lease_id))
        time.sleep(0.3)
    except LeaseBusy:
        queue.put(("busy", account, ""))
    except Exception as exc:
        queue.put(("error", account, type(exc).__name__))


def _try_budget_reservation(database: str, account: str, queue, barrier) -> None:
    coordinator = GlobalWorkerCoordinator(database)
    barrier.wait(timeout=5)
    try:
        coordinator.reserve_budget(
            job_id=f"budget-{account}",
            account_key=account,
            instance_id=f"instance-{account}",
            estimated_cost_usd=0.6,
            account_daily_limit_usd=1.0,
            global_daily_limit_usd=1.0,
        )
        queue.put(("ok", account))
    except DispatchDenied:
        queue.put(("denied", account))


class GlobalWorkerCoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "shared" / "coordinator.sqlite3")
        self.coordinator = GlobalWorkerCoordinator(self.db)

    def test_distinct_accounts_can_hold_leases_concurrently(self) -> None:
        guoke = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        research = self.coordinator.acquire_account_lease(
            account_key="research_subscription", instance_id="r-1"
        )
        self.assertNotEqual(guoke.lease_id, research.lease_id)

    def test_same_account_has_one_cross_process_lease(self) -> None:
        queue = multiprocessing.Queue()
        first = multiprocessing.Process(
            target=_try_account_lease,
            args=(self.db, "guoke_lowcarbon", "g-a", queue),
        )
        second = multiprocessing.Process(
            target=_try_account_lease,
            args=(self.db, "guoke_lowcarbon", "g-b", queue),
        )
        first.start()
        second.start()
        results = [queue.get(timeout=5)[0], queue.get(timeout=5)[0]]
        first.join(5)
        second.join(5)
        self.assertEqual(sorted(results), ["busy", "ok"])

    def test_worker_capacity_is_atomic_across_processes_and_accounts(self) -> None:
        queue = multiprocessing.Queue()
        barrier = multiprocessing.Barrier(2)
        workers = [
            multiprocessing.Process(
                target=_try_worker_lease,
                args=(self.db, "guoke_lowcarbon", "g-1", barrier, queue),
            ),
            multiprocessing.Process(
                target=_try_worker_lease,
                args=(self.db, "research_subscription", "r-1", barrier, queue),
            ),
        ]
        for process in workers:
            process.start()
        results = [queue.get(timeout=10) for _ in workers]
        for process in workers:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(sorted(result[0] for result in results), ["busy", "ok"])

    def test_global_budget_reservation_is_atomic_across_processes(self) -> None:
        queue = multiprocessing.Queue()
        barrier = multiprocessing.Barrier(2)
        workers = [
            multiprocessing.Process(
                target=_try_budget_reservation,
                args=(self.db, "guoke_lowcarbon", queue, barrier),
            ),
            multiprocessing.Process(
                target=_try_budget_reservation,
                args=(self.db, "research_subscription", queue, barrier),
            ),
        ]
        for process in workers:
            process.start()
        results = [queue.get(timeout=10) for _ in workers]
        for process in workers:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(sorted(result[0] for result in results), ["denied", "ok"])
        self.assertEqual(len(self.coordinator.snapshot()["daily_budget"]), 1)

    def test_worker_capacity_is_global_and_per_account(self) -> None:
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        first = self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id="job-1",
            controller_lease_id=account.lease_id, global_limit=2, account_limit=1,
        )
        with self.assertRaises(LeaseBusy):
            self.coordinator.acquire_worker_lease(
                account_key="guoke_lowcarbon", instance_id="g-1", job_id="job-2",
                controller_lease_id=account.lease_id, global_limit=2, account_limit=1,
            )
        research = self.coordinator.acquire_account_lease(
            account_key="research_subscription", instance_id="r-1"
        )
        second = self.coordinator.acquire_worker_lease(
            account_key="research_subscription", instance_id="r-1", job_id="job-3",
            controller_lease_id=research.lease_id, global_limit=2, account_limit=1,
        )
        with self.assertRaises(LeaseBusy):
            self.coordinator.acquire_worker_lease(
                account_key="research_subscription", instance_id="r-1", job_id="job-4",
                controller_lease_id=research.lease_id, global_limit=2, account_limit=1,
            )
        self.assertNotEqual(first.lease_id, second.lease_id)

    def test_model_worker_concurrency_is_atomic_across_accounts(self) -> None:
        guoke = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        research = self.coordinator.acquire_account_lease(
            account_key="research_subscription", instance_id="r-1"
        )
        self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id="model-job-1",
            controller_lease_id=guoke.lease_id, global_limit=2, account_limit=1,
            model_limit=1, provider_limit=2, model_id="provider/model-a",
        )
        with self.assertRaises(LeaseBusy):
            self.coordinator.acquire_worker_lease(
                account_key="research_subscription", instance_id="r-1", job_id="model-job-2",
                controller_lease_id=research.lease_id, global_limit=2, account_limit=1,
                model_limit=1, provider_limit=2, model_id="provider/model-a",
            )

    def test_provider_worker_concurrency_is_atomic_across_models(self) -> None:
        guoke = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        research = self.coordinator.acquire_account_lease(
            account_key="research_subscription", instance_id="r-1"
        )
        self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id="provider-job-1",
            controller_lease_id=guoke.lease_id, global_limit=2, account_limit=1,
            model_limit=2, provider_limit=1, model_id="provider/model-a",
        )
        with self.assertRaises(LeaseBusy):
            self.coordinator.acquire_worker_lease(
                account_key="research_subscription", instance_id="r-1", job_id="provider-job-2",
                controller_lease_id=research.lease_id, global_limit=2, account_limit=1,
                model_limit=2, provider_limit=1, model_id="provider/model-b",
            )

    def test_missing_account_lease_blocks_worker_dispatch(self) -> None:
        with self.assertRaises(DispatchDenied):
            self.coordinator.acquire_worker_lease(
                account_key="guoke_lowcarbon", instance_id="g-1", job_id="job-1",
                controller_lease_id="missing", global_limit=2, account_limit=1,
            )

    def test_global_rpm_and_model_cooldown_are_shared(self) -> None:
        common = dict(
            account_key="guoke_lowcarbon", instance_id="g-1",
            model_id="provider/model-a", role="writer", payload_chars=100,
            estimated_tokens=50, global_rpm=1, global_tpm=1000,
            account_rpm=5, model_rpm=5, provider_rpm=5,
            min_interval_seconds=0, timeout_seconds=0,
        )
        self.coordinator.reserve_request(**common)
        with self.assertRaises(DispatchDenied):
            self.coordinator.reserve_request(**{**common, "account_key": "research_subscription", "instance_id": "r-1"})
        self.coordinator.set_cooldown(
            scope_type="provider", scope_key="provider", seconds=30, reason="429"
        )
        with self.assertRaises(DispatchDenied):
            self.coordinator.reserve_request(**{**common, "global_rpm": 10, "account_key": "research_subscription"})
        
    def test_unknown_budget_cost_is_denied_and_zero_cost_is_reserved(self) -> None:
        with self.assertRaises(DispatchDenied):
            self.coordinator.reserve_budget(
                job_id="unknown", account_key="guoke_lowcarbon", instance_id="g-1",
                estimated_cost_usd=None, account_daily_limit_usd=0, global_daily_limit_usd=0,
            )
        self.coordinator.reserve_budget(
            job_id="free", account_key="guoke_lowcarbon", instance_id="g-1",
            estimated_cost_usd=0.0, account_daily_limit_usd=0, global_daily_limit_usd=0,
        )
        self.coordinator.settle_budget("free", 0.0)
        row = self.coordinator.snapshot()["daily_budget"][0]
        self.assertEqual(row["state"], "settled")
        self.assertEqual(row["actual_usd"], 0.0)

    def test_worker_lease_is_retained_while_child_supervisor_is_alive(self) -> None:
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        instance_root = Path(self.temp.name) / "instance"
        job_id = "cli-sidecar-guard"
        attempt_id = "attempt-sidecar-guard"
        job_dir = instance_root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        job_dir.mkdir(parents=True)
        worker = self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id=job_id,
            controller_lease_id=account.lease_id, instance_root=instance_root,
            pid=1111, start_token="controller-process-token",
        )
        identity = {
            "account_key": "guoke_lowcarbon",
            "instance_id": "g-1",
            "controller_lease_id": account.lease_id,
            "coordinator_lease_id": worker.lease_id,
            "controller_run_id": None,
            "pipeline_run_id": None,
            "runtime_root": str(instance_root),
        }
        (job_dir / "job.json").write_text(json.dumps({
            "job_id": job_id, "attempt_id": attempt_id,
            "state": "running", "pid": 1111,
            "process_start_token": "controller-process-token",
            **identity,
        }), encoding="utf-8")
        (job_dir / f"{attempt_id}.supervisor.json").write_text(json.dumps({
            "job_id": job_id,
            "attempt_id": attempt_id,
            "supervisor_pid": 2222,
            "supervisor_start_token": "supervisor-start-token",
            "child_pid": None,
            "child_start_token": None,
            "local_state": "waiting",
            **identity,
        }), encoding="utf-8")
        from unittest.mock import patch
        from scripts import global_worker_coordinator as module

        def fake_state(host, pid, token):
            if int(pid) == 2222 and token == "supervisor-start-token":
                return "alive"
            return "dead"

        with patch.object(module, "_process_state", side_effect=fake_state):
            snapshot = self.coordinator.snapshot()
        self.assertEqual(
            {item["lease_id"] for item in snapshot["leases"]},
            {account.lease_id, worker.lease_id},
        )

    def test_account_lease_cannot_release_while_worker_lease_is_active(self) -> None:
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        instance_root = Path(self.temp.name) / "active-instance"
        job_id = "job-active"
        attempt_id = "attempt-active-2"
        job_dir = instance_root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        job_dir.mkdir(parents=True)
        worker = self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id=job_id,
            controller_lease_id=account.lease_id, instance_root=instance_root,
        )
        identity = {
            "account_key": "guoke_lowcarbon",
            "instance_id": "g-1",
            "controller_lease_id": account.lease_id,
            "coordinator_lease_id": worker.lease_id,
            "controller_run_id": None,
            "pipeline_run_id": None,
            "runtime_root": str(instance_root),
        }
        (job_dir / "job.json").write_text(json.dumps({
            "job_id": job_id,
            "attempt_id": attempt_id,
            "state": "running",
            "pid": None,
            "process_start_token": None,
            **identity,
        }), encoding="utf-8")
        (job_dir / f"{attempt_id}.supervisor.json").write_text(json.dumps({
            "job_id": job_id,
            "attempt_id": attempt_id,
            "supervisor_pid": 2222,
            "supervisor_start_token": "supervisor-token",
            "child_pid": 3333,
            "child_start_token": "child-token",
            **identity,
        }), encoding="utf-8")
        from unittest.mock import patch
        from scripts.global_worker_coordinator import LeaseBusy

        with patch("scripts.global_worker_coordinator._process_state", return_value="alive"):
            with self.assertRaises(LeaseBusy):
                self.coordinator.release_lease(
                    account.lease_id, account_key="guoke_lowcarbon", instance_id="g-1"
                )

        with patch("scripts.global_worker_coordinator._process_state", return_value="dead"):
            from scripts.global_worker_coordinator import _job_child_process_state
            expected = {
                "account_key": "guoke_lowcarbon",
                "instance_id": "g-1",
                "controller_lease_id": account.lease_id,
                "controller_run_id": None,
                "pipeline_run_id": None,
                "coordinator_lease_id": worker.lease_id,
                "runtime_root": str(instance_root),
            }
            helper_state = _job_child_process_state(
                instance_root, job_id, worker.owner_host, expected
            )
            self.assertEqual(
                helper_state, "dead",
                f"Expected matching Job/Supervisor records with exited processes, got {helper_state}",
            )
            self.coordinator.release_lease(
                worker.lease_id, account_key="guoke_lowcarbon", instance_id="g-1",
                controller_lease_id=account.lease_id,
            )
            self.assertTrue(self.coordinator.release_lease(
                account.lease_id, account_key="guoke_lowcarbon", instance_id="g-1"
            ))

    def test_global_request_usage_can_be_reconciled_to_actual_tokens(self) -> None:
        waited, event_id = self.coordinator.reserve_request(
            account_key="guoke_lowcarbon", instance_id="g-1",
            model_id="provider/model", role="writer", payload_chars=100,
            estimated_tokens=500, global_rpm=3, global_tpm=2000,
            account_rpm=3, account_tpm=2000, model_rpm=3, model_tpm=2000,
            provider_rpm=3, provider_tpm=2000, min_interval_seconds=0,
            timeout_seconds=0,
        )
        self.assertEqual(waited, 0.0)
        self.coordinator.reconcile_request(event_id, 123)
        snapshot = self.coordinator.snapshot()
        self.assertEqual(snapshot["request_window_60s"]["total_requests"], 1)
        self.assertEqual(snapshot["request_window_60s"]["estimated_tokens"], 123)
        self.assertEqual(snapshot["worker_capacity"]["active"], 0)

    def test_missing_supervisor_sidecar_keeps_account_lease_reserved(self) -> None:
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        instance_root = Path(self.temp.name) / "instance-no-sidecar"
        job_id = "cli-missing-sidecar"
        job_dir = instance_root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        job_dir.mkdir(parents=True)
        worker = self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-1", job_id=job_id,
            controller_lease_id=account.lease_id, instance_root=instance_root,
            pid=1111, start_token="controller-process-token",
        )
        (job_dir / "job.json").write_text(
            json.dumps({
                "job_id": job_id,
                "attempt_id": "attempt-missing-sidecar",
                "state": "running",
                "pid": 1111,
                "process_start_token": "controller-process-token",
                "start_failed": False,
                "account_key": "guoke_lowcarbon",
                "instance_id": "g-1",
                "controller_lease_id": account.lease_id,
                "coordinator_lease_id": worker.lease_id,
                "runtime_root": str(instance_root),
            }),
            encoding="utf-8",
        )
        from unittest.mock import patch
        from scripts.global_worker_coordinator import LeaseBusy

        with patch("scripts.global_worker_coordinator._process_state", return_value="dead"):
            snapshot = self.coordinator.snapshot()
            self.assertEqual(
                {item["lease_id"] for item in snapshot["leases"]},
                {account.lease_id, worker.lease_id},
            )
            with self.assertRaises(LeaseBusy):
                self.coordinator.acquire_account_lease(
                    account_key="guoke_lowcarbon", instance_id="g-2"
                )

    def test_process_start_token_format_matches_cli_and_supervisor(self) -> None:
        from scripts.global_worker_coordinator import process_start_token as coordinator_token
        from scripts.local_worker_supervisor import _process_start_token as supervisor_token
        from scripts.opencode_cli_runner import _process_start_token as cli_token

        pid = os.getpid()
        observed = [coordinator_token(pid), supervisor_token(pid), cli_token(pid)]
        self.assertTrue(all(token for token in observed))
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(observed[0], observed[2])

    def test_worker_sidecar_must_match_controller_pipeline_and_attempt_id(self) -> None:
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-sidecar",
            controller_run_id="controller-1", pipeline_run_id="pipeline-1",
        )
        instance_root = Path(self.temp.name) / "identity-sidecar-instance"
        job_id = "cli-job-identity"
        attempt_id = "attempt-id-not-job-id"
        job_dir = instance_root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        job_dir.mkdir(parents=True)
        worker = self.coordinator.acquire_worker_lease(
            account_key="guoke_lowcarbon", instance_id="g-sidecar", job_id=job_id,
            controller_lease_id=account.lease_id, instance_root=instance_root,
            controller_run_id="controller-1", pipeline_run_id="pipeline-1",
            pid=1111, start_token="worker-start",
        )
        identity = {
            "account_key": "guoke_lowcarbon", "instance_id": "g-sidecar",
            "controller_lease_id": account.lease_id, "coordinator_lease_id": worker.lease_id,
            "controller_run_id": "controller-1", "pipeline_run_id": "pipeline-1",
            "runtime_root": str(instance_root),
        }
        (job_dir / "job.json").write_text(json.dumps({
            "job_id": job_id, "attempt_id": attempt_id, "state": "running",
            "pid": 1111, "process_start_token": "worker-start", **identity,
        }), encoding="utf-8")
        sidecar = {
            "job_id": job_id, "attempt_id": attempt_id,
            "supervisor_pid": 2222, "supervisor_start_token": "sup-start",
            "child_pid": 3333, "child_start_token": "child-start", **identity,
        }
        sidecar["pipeline_run_id"] = "wrong-pipeline"
        sidecar_path = job_dir / f"{attempt_id}.supervisor.json"
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        from unittest.mock import patch
        from scripts.global_worker_coordinator import _job_child_process_state

        expected = {
            "account_key": "guoke_lowcarbon", "instance_id": "g-sidecar",
            "controller_lease_id": account.lease_id, "coordinator_lease_id": worker.lease_id,
            "controller_run_id": "controller-1", "pipeline_run_id": "pipeline-1",
            "runtime_root": str(instance_root),
        }
        with patch("scripts.global_worker_coordinator._process_state", return_value="dead"):
            self.assertEqual(
                _job_child_process_state(instance_root, job_id, worker.owner_host, expected),
                "unknown",
            )
            sidecar["pipeline_run_id"] = "pipeline-1"
            sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
            self.assertEqual(
                _job_child_process_state(instance_root, job_id, worker.owner_host, expected),
                "dead",
            )

    def test_windows_process_identity_uses_prefixed_creation_time_and_exit_state(self) -> None:
        import ctypes
        import socket
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import global_worker_coordinator as module

        class FakeApi:
            def __init__(self, callback):
                self.callback = callback
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.callback(*args)

        def make_kernel(exit_value: int):
            def get_times(handle, creation_ptr, exit_ptr, kernel_ptr, user_ptr):
                ctypes.cast(creation_ptr, ctypes.POINTER(ctypes.c_ulonglong)).contents.value = 123456
                ctypes.cast(exit_ptr, ctypes.POINTER(ctypes.c_ulonglong)).contents.value = exit_value
                ctypes.cast(kernel_ptr, ctypes.POINTER(ctypes.c_ulonglong)).contents.value = 0
                ctypes.cast(user_ptr, ctypes.POINTER(ctypes.c_ulonglong)).contents.value = 0
                return 1

            return SimpleNamespace(
                OpenProcess=FakeApi(lambda *_args: 99),
                GetProcessTimes=FakeApi(get_times),
                CloseHandle=FakeApi(lambda *_args: 1),
            )

        with patch.object(module.os, "name", "nt"), \
             patch.object(module.ctypes, "WinDLL", return_value=make_kernel(0), create=True), \
             patch.object(module.ctypes, "set_last_error", lambda *_args: None, create=True):
            self.assertEqual(
                module._process_state(socket.gethostname(), 123, "windows:123456"),
                "alive",
            )

        with patch.object(module.os, "name", "nt"), \
             patch.object(module.ctypes, "WinDLL", return_value=make_kernel(55), create=True), \
             patch.object(module.ctypes, "set_last_error", lambda *_args: None, create=True):
            self.assertEqual(
                module._process_state(socket.gethostname(), 123, "windows:123456"),
                "dead",
            )

    def test_pid_reuse_is_not_mistaken_for_the_original_process(self) -> None:
        import socket
        from unittest.mock import patch
        from scripts.global_worker_coordinator import _process_state

        with patch("scripts.global_worker_coordinator.process_start_token", return_value="new-start-token"):
            state = _process_state(socket.gethostname(), os.getpid(), "old-start-token")
        self.assertEqual(state, "dead")

    def test_budget_reservations_are_atomic_across_account_and_global_limits(self) -> None:
        self.coordinator.reserve_budget(
            job_id="budget-g", account_key="guoke_lowcarbon", instance_id="g-1",
            estimated_cost_usd=0.6, account_daily_limit_usd=1.0, global_daily_limit_usd=1.0,
        )
        with self.assertRaises(DispatchDenied):
            self.coordinator.reserve_budget(
                job_id="budget-r", account_key="research_subscription", instance_id="r-1",
                estimated_cost_usd=0.5, account_daily_limit_usd=1.0, global_daily_limit_usd=1.0,
            )

    def test_model_and_provider_cooldown_lookup_is_shared_data(self) -> None:
        self.coordinator.set_cooldown(
            scope_type="model", scope_key="provider/model-a", seconds=30, reason="empty"
        )
        self.coordinator.set_cooldown(
            scope_type="provider", scope_key="provider", seconds=45, reason="429"
        )
        model_wait, model_reason = self.coordinator.cooldown_remaining("model", "provider/model-a")
        provider_wait, provider_reason = self.coordinator.cooldown_remaining("provider", "provider")
        self.assertGreater(model_wait, 0)
        self.assertGreater(provider_wait, model_wait)
        self.assertEqual(model_reason, "EMPTY_OUTPUT")
        self.assertEqual(provider_reason, "HTTP_429")

    def test_corrupt_database_fails_closed(self) -> None:
        from scripts.global_worker_coordinator import CoordinatorUnavailable
        broken = Path(self.temp.name) / "corrupt.sqlite3"
        broken.write_bytes(b"not a sqlite database")
        with self.assertRaises(CoordinatorUnavailable):
            GlobalWorkerCoordinator(broken)

    def test_unknown_process_identity_is_not_age_reaped(self) -> None:
        from unittest.mock import patch
        account = self.coordinator.acquire_account_lease(
            account_key="guoke_lowcarbon", instance_id="g-1"
        )
        with patch("scripts.global_worker_coordinator._process_state", return_value="unknown"):
            with self.assertRaises(LeaseBusy):
                self.coordinator.acquire_account_lease(
                    account_key="guoke_lowcarbon", instance_id="g-2"
                )


if __name__ == "__main__":
    unittest.main()
