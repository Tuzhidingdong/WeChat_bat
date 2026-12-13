"""Regression tests for 2026-12-13 Stage 6 slot-blocking root causes.

Covers:
1. Stale job.json ('running') with completed sidecar (exit 0, dead PID) auto-reconciles
   before slot-blocking checks when output paths do not overlap.
2. Completed historical job with a different identity and non-overlapping output path
   never blocks a new dispatch even if job-local recovery persistence returns False.
3. cancel_worker marks already-dead failed/interrupted/empty-output (exit 0) jobs as
   cancelled_by_controller=True so subsequent model failover is never deadlocked.
4. Controller-cancelled failed/interrupted jobs with partial event text release the slot.
5. Pre-submission OpenCodeCLIError from _find_active_worker sets job_created=False and
   subprocess_started=False so orchestrator checkpoints do not leave sticky
   no-job_id 'outcome_unknown' locks.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner as cli
from scripts.worker_lifecycle import ACTION_RETRY_NEW_ATTEMPT, reconcile_chunk_intent


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_job(
    root: Path,
    *,
    job_id: str,
    role: str = "writer",
    worker_slot: str = "writer_slot_2_deadbeef",
    model_id: str = "opencode/old-model",
    input_signature: str = "sig-old-run",
    state: str = "running",
    sidecar_remote_state: str = "completed",
    sidecar_local_state: str = "result_collected",
    child_exit_code: int | None = 0,
    artifact_path: Path | None = None,
    result_path: Path | None = None,
    events_lines: list[dict] | None = None,
    final_text_sha256: str | None = None,
    cancelled_by_controller: bool = False,
) -> tuple[Path, dict, dict]:
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    events_path = job_dir / "events.jsonl"
    if events_lines:
        events_path.write_text(
            "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events_lines),
            encoding="utf-8",
        )
    else:
        events_path.write_text("", encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")

    record = {
        "schema_version": 1,
        "engine": "opencode_cli",
        "job_id": job_id,
        "attempt_id": job_id,
        "role": role,
        "worker_slot": worker_slot,
        "model_id": model_id,
        "input_signature": input_signature,
        "task_sha256": "task-old",
        "agent_policy_sha256": "policy-v1",
        "artifact_path": str(artifact_path.resolve()) if artifact_path else None,
        "result_path": str(result_path.resolve()) if result_path else None,
        "events_path": str(events_path.resolve()),
        "stderr_path": str((job_dir / "stderr.log").resolve()),
        "state": state,
        "created_at": "2026-12-12T02:30:00+00:00",
        "started_at": "2026-12-12T02:30:01+00:00",
        "finished_at": None if state == "running" else "2026-12-12T02:35:00+00:00",
        "pid": 999991,
        "supervisor_pid": 999991,
        "process_start_token": "windows:111111",
        "exit_code": None if state == "running" else child_exit_code,
        "final_text_sha256": final_text_sha256,
        "session_id": "ses_hist_001",
        "requested_session_id": None,
        "error": None,
        "cancelled_by_controller": cancelled_by_controller,
    }
    sidecar = {
        "schema_version": 3,
        "chunk_id": job_id,
        "attempt_id": job_id,
        "job_id": job_id,
        "supervisor_pid": 999991,
        "child_pid": 999992,
        "supervisor_start_token": "windows:111111",
        "child_start_token": "windows:222222",
        "remote_state": sidecar_remote_state,
        "local_state": sidecar_local_state,
        "child_exit_code": child_exit_code,
        "output_path": str(events_path.resolve()),
        "updated_at": "2026-12-12T02:35:00+00:00",
    }
    (job_dir / "job.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    (job_dir / f"{job_id}.supervisor.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return job_dir, record, sidecar


class SlotStaleReconciliationAndCancelCleanupTests(unittest.TestCase):
    def test_stale_running_job_json_with_completed_sidecar_auto_reconciles(self):
        """Scenario: cli-d43ebe — job.json still 'running', sidecar 'completed/exit 0', dead PID."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_id = "cli-" + "d" * 32
            old_artifact = root / "output" / ".worker_attempts" / "slot2.att-old.md"
            new_artifact = root / "output" / ".worker_attempts" / "slot2.att-new.md"
            text = "# 历史文章\n\n正文内容完整。"
            job_dir, _, _ = _write_job(
                root,
                job_id=job_id,
                state="running",
                sidecar_remote_state="completed",
                child_exit_code=0,
                artifact_path=old_artifact,
                events_lines=[
                    {"type": "text", "part": {"text": text, "messageID": "msg_1"}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                ],
            )
            client = cli.OpenCodeCLIClient()
            with (
                patch.object(cli, "_pid_running", return_value=False),
                patch.object(cli, "_list_job_processes", return_value={}),
                patch.object(cli, "_session_export_summary", return_value={}),
            ):
                found = client._find_active_worker(
                    root,
                    role="writer",
                    worker_slot="writer_slot_2_deadbeef",
                    model_id="opencode/new-model",
                    input_signature="sig-new-run",
                    task_sha256="task-new",
                    agent_policy_sha256="policy-v1",
                    artifact_path=str(new_artifact),
                    result_path=None,
                )
            self.assertIsNone(found)
            refreshed = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(refreshed["state"], "completed")
            self.assertEqual(refreshed["final_text_sha256"], _sha256(text))

    def test_completed_different_identity_non_overlapping_artifact_does_not_block_if_persist_fails(self):
        """Scenario: cli-e12930 — completed historical job, different input_signature, non-overlapping path."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_id = "cli-" + "e" * 32
            old_artifact = root / "output" / ".worker_attempts" / "slot1.att-old.md"
            new_artifact = root / "output" / ".worker_attempts" / "slot1.att-new.md"
            text = "# 旧草稿\n\n已完成内容。"
            _write_job(
                root,
                job_id=job_id,
                worker_slot="writer_slot_1_deadbeef",
                state="completed",
                sidecar_remote_state="completed",
                child_exit_code=0,
                artifact_path=old_artifact,
                final_text_sha256=_sha256(text),
                events_lines=[
                    {"type": "text", "part": {"text": text, "messageID": "msg_1"}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                ],
            )
            client = cli.OpenCodeCLIClient()
            with (
                patch.object(cli, "_pid_running", return_value=False),
                patch.object(cli, "_list_job_processes", return_value={}),
                patch.object(cli, "persist_observed_job_result", return_value=False),
            ):
                # Non-overlapping path: must NOT block.
                found = client._find_active_worker(
                    root,
                    role="writer",
                    worker_slot="writer_slot_1_deadbeef",
                    model_id="opencode/new-model",
                    input_signature="sig-new-run",
                    task_sha256="task-new",
                    agent_policy_sha256="policy-v1",
                    artifact_path=str(new_artifact),
                    result_path=None,
                )
                self.assertIsNone(found)

                # Overlapping path: must STILL fail closed.
                with self.assertRaises(cli.OpenCodeCLIError):
                    client._find_active_worker(
                        root,
                        role="writer",
                        worker_slot="writer_slot_1_deadbeef",
                        model_id="opencode/new-model",
                        input_signature="sig-new-run",
                        task_sha256="task-new",
                        agent_policy_sha256="policy-v1",
                        artifact_path=str(old_artifact),
                        result_path=None,
                    )

    def test_cancel_worker_marks_dead_empty_output_and_failed_jobs_as_controller_cancelled(self):
        """Scenario: free model EMPTY_OUTPUT (exit 0) -> cancel_worker -> next failover model dispatches."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_id = "cli-" + "5" * 32
            old_artifact = root / "output" / ".worker_attempts" / "body_5.att-1.md"
            new_artifact = root / "output" / ".worker_attempts" / "body_5.att-2.md"
            job_dir, _, _ = _write_job(
                root,
                job_id=job_id,
                role="translator",
                worker_slot="translator_body_5_b5fc77ed",
                model_id="opencode/stepfun-free",
                input_signature="sig-body-5",
                state="running",
                sidecar_remote_state="completed",
                child_exit_code=0,
                artifact_path=old_artifact,
                events_lines=[],  # EMPTY_OUTPUT
            )
            client = cli.OpenCodeCLIClient()
            with (
                patch.object(cli, "_pid_running", return_value=False),
                patch.object(cli, "_list_job_processes", return_value={}),
                patch.object(cli, "_session_export_summary", return_value={}),
            ):
                cancelled = client.cancel_worker(job_id=job_id, raw_root=str(root))
                self.assertEqual(cancelled["state"], "interrupted")
                saved = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
                self.assertTrue(saved.get("cancelled_by_controller"))

                observed = cli.inspect_cli_job_lifecycle(root, job_id)
                self.assertEqual(observed["state"], "TERMINAL_INTERRUPTED")

                found = client._find_active_worker(
                    root,
                    role="translator",
                    worker_slot="translator_body_5_b5fc77ed",
                    model_id="opencode/minimax-free",
                    input_signature="sig-body-5",
                    task_sha256="task-next",
                    agent_policy_sha256="policy-v1",
                    artifact_path=str(new_artifact),
                    result_path=None,
                )
                self.assertIsNone(found)

    def test_controller_cancelled_failed_job_with_partial_text_releases_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_id = "cli-" + "f" * 32
            _write_job(
                root,
                job_id=job_id,
                role="translator",
                worker_slot="translator_body_5_b5fc77ed",
                state="failed",
                sidecar_remote_state="failed",
                child_exit_code=1,
                cancelled_by_controller=True,
                events_lines=[
                    {"type": "text", "part": {"text": "partial before fail", "messageID": "msg_1"}},
                ],
            )
            with (
                patch.object(cli, "_pid_running", return_value=False),
                patch.object(cli, "_list_job_processes", return_value={}),
            ):
                observed = cli.inspect_cli_job_lifecycle(root, job_id)
            self.assertEqual(observed["state"], "TERMINAL_FAILED")
            self.assertEqual(observed["reason"], "controller_cancelled_job_has_no_verified_output")

    def test_worker_lifecycle_completed_different_identity_non_overlapping_does_not_block(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_id = "cli-" + "a" * 32
            old_artifact = root / "output" / ".worker_attempts" / "body_5.att-old.md"
            new_artifact = root / "output" / ".worker_attempts" / "body_5.att-new.md"
            text = "已完成的历史翻译。"
            _write_job(
                root,
                job_id=job_id,
                role="translator",
                worker_slot="translator_body_5_b5fc77ed",
                state="completed",
                sidecar_remote_state="completed",
                child_exit_code=0,
                artifact_path=old_artifact,
                final_text_sha256=_sha256(text),
                events_lines=[
                    {"type": "text", "part": {"text": text, "messageID": "msg_1"}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                ],
            )
            with (
                patch.object(cli, "_pid_running", return_value=False),
                patch.object(cli, "_list_job_processes", return_value={}),
                patch.object(cli, "persist_observed_job_result", return_value=False),
            ):
                decision = reconcile_chunk_intent(
                    record={
                        "role": "translator",
                        "model_id": "opencode/new-model",
                        "input_signature": "sig-new-run",
                        "artifact_path": str(new_artifact),
                    },
                    project_root=root,
                    worker_slot="translator_body_5_b5fc77ed",
                )
            self.assertNotEqual(decision.reason, "COMPLETED_OLD_JOB_RESULT_PRESERVATION_FAILED")

    def test_pre_submission_block_marks_exception_job_not_created(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            agent_dir = root / ".opencode" / "agents"
            agent_dir.mkdir(parents=True, exist_ok=True)
            agent_path = agent_dir / f"{cli.AGENT_ID}.md"
            rules = "\n".join(
                f"  - action: {a}\n    resource: {r}\n    effect: {e}"
                for a, r, e in cli._EXPECTED_AGENT_RULES
            )
            agent_path.write_text(
                f"---\ndescription: test\nmode: primary\npermissions:\n{rules}\n---\nBody\n",
                encoding="utf-8",
            )
            client = cli.OpenCodeCLIClient()
            with (
                patch.object(cli, "resolve_cli", return_value="/fake/opencode"),
                patch.object(cli, "load_runtime_model_routes", return_value=(None, {}, {"writer": [{"model_id": "opencode/test-free"}]})),
                patch.object(client, "_find_active_worker", side_effect=cli.OpenCodeCLIError("slot blocked")),
            ):
                with self.assertRaises(cli.OpenCodeCLIError) as ctx:
                    client.start_worker(
                        raw_root=str(root),
                        role="writer",
                        task="write article",
                        model_id="opencode/test-free",
                        worker_slot="writer_slot_1_deadbeef",
                    )
            self.assertFalse(getattr(ctx.exception, "job_created", True))
            self.assertFalse(getattr(ctx.exception, "subprocess_started", True))


if __name__ == "__main__":
    unittest.main()
