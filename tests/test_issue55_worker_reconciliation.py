from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import worker_lifecycle
from scripts.opencode_cli_runner import (
    inspect_cli_job_lifecycle,
    mark_cli_job_interrupted,
    recover_cli_job_session_export,
)

JOB_ID = "cli-" + "a" * 32


def write_fake_cli_job(root: Path, *, session_id=None, pid=None, child_pid=None, artifact_path=None):
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / JOB_ID
    job_dir.mkdir(parents=True)
    events_path = job_dir / "events.jsonl"
    start_event = {"type": "step_start"}
    if session_id:
        start_event["sessionID"] = session_id
    events = [
        start_event,
        {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "messageID": "msg_issue55"}},
    ]
    events_raw = ("\n".join(json.dumps(event) for event in events) + "\n").encode("utf-8")
    events_path.write_bytes(events_raw)
    record = {
        "schema_version": 1,
        "job_id": JOB_ID,
        "role": "translator",
        "worker_slot": "translator_body_6",
        "model_id": "opencode/seaglass-alpha-free",
        "input_signature": "body-0006-input-sha",
        "task_sha256": "1" * 64,
        "agent_policy_sha256": "2" * 64,
        "artifact_path": str(artifact_path) if artifact_path else None,
        "result_path": None,
        "events_path": str(events_path.resolve()),
        "state": "outcome_unknown",
        "created_at": "2026-12-01T05:49:36+00:00",
        "pid": pid,
        "supervisor_pid": pid,
        "process_start_token": "windows:original-supervisor" if pid else None,
        "exit_code": None,
        "session_id": session_id,
        "requested_session_id": None,
        "last_message_id": "msg_issue55",
        "attempt_id": JOB_ID,
    }
    sidecar = {
        "schema_version": 2,
        "job_id": JOB_ID,
        "chunk_id": JOB_ID,
        "attempt_id": JOB_ID,
        "supervisor_pid": pid,
        "child_pid": child_pid,
        "child_exit_code": None,
        "remote_state": "unknown",
        "local_state": "outcome_unknown",
        "output_path": str(events_path.resolve()),
        "updated_at": "2026-12-01T05:50:00+00:00",
    }
    record_path = job_dir / "job.json"
    sidecar_path = job_dir / f"{JOB_ID}.supervisor.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    return job_dir, record, sidecar, events_raw


class Issue55ProcessTreeReconciliationTests(unittest.TestCase):
    def test_dead_supervisor_and_child_without_output_are_proven_dead(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fake_cli_job(root)
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "DEAD_NO_OUTPUT")
            self.assertFalse(observed["artifact_ready"])
            self.assertFalse(observed["result_path_ready"])

    def test_reused_pid_with_different_creation_token_and_unrelated_process_is_dead(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fake_cli_job(root, pid=101)
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=True),
                patch("scripts.opencode_cli_runner._process_start_token", return_value="windows:reused-pid"),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "DEAD_NO_OUTPUT")

    def test_mismatched_creation_token_on_listed_job_process_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fake_cli_job(root, pid=101)
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={101: f"python --state-dir /tmp/{JOB_ID}"}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=True),
                patch("scripts.opencode_cli_runner._process_start_token", return_value="windows:reused-pid"),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "PROCESS_IDENTITY_UNKNOWN")
            self.assertIn("creation_token_mismatch", observed["reason"])

    def test_job_owned_live_child_is_resumed_not_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fake_cli_job(root, child_pid=202)
            task_path = root / "data" / "runtime" / "opencode" / "cli_jobs" / JOB_ID / "task.md"
            command_line = f"opencode run --file {task_path}"
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={202: command_line}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=True),
                patch("scripts.opencode_cli_runner._process_start_token", return_value="windows:child-created"),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "ACTIVE_VERIFIED")
            self.assertEqual(observed["active_pids"], [202])

    def test_child_with_unverifiable_identity_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fake_cli_job(root, child_pid=202)
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=True),
                patch("scripts.opencode_cli_runner._process_start_token", return_value=None),
                patch("scripts.opencode_cli_runner._process_command_line", return_value="unrelated.exe"),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "PROCESS_IDENTITY_UNKNOWN")

    def test_exact_session_export_tool_calls_without_final_text_proves_no_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, _sidecar, events_raw = write_fake_cli_job(root, session_id="ses_issue55")
            observation = {
                "state": "DEAD_OUTPUT_AMBIGUOUS",
                "job_id": JOB_ID,
                "record": record,
                "events_path": str(job_dir / "events.jsonl"),
                "events_sha256": hashlib.sha256(events_raw).hexdigest(),
            }
            with (
                patch("scripts.opencode_cli_runner.resolve_cli", return_value="opencode"),
                patch("scripts.opencode_cli_runner._session_export_summary", return_value={
                    "export_verified": True,
                    "target_message_found": True,
                    "final_text": "",
                    "finish": "tool-calls",
                }) as export_session,
            ):
                observed = recover_cli_job_session_export(root, observation)
            self.assertEqual(export_session.call_args.kwargs["target_message_id"], "msg_issue55")
            self.assertEqual(observed["state"], "DEAD_NO_OUTPUT")
            self.assertTrue(observed["session_export_checked"])

    def test_missing_saved_message_in_session_export_remains_ambiguous(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, _sidecar, events_raw = write_fake_cli_job(root, session_id="ses_issue55")
            observation = {
                "state": "DEAD_OUTPUT_AMBIGUOUS",
                "job_id": JOB_ID,
                "record": record,
                "events_path": str(job_dir / "events.jsonl"),
                "events_sha256": hashlib.sha256(events_raw).hexdigest(),
            }
            with (
                patch("scripts.opencode_cli_runner.resolve_cli", return_value="opencode"),
                patch("scripts.opencode_cli_runner._session_export_summary", return_value={
                    "export_verified": True,
                    "target_message_found": False,
                    "final_text": "",
                    "finish": "",
                }),
            ):
                observed = recover_cli_job_session_export(root, observation)
            self.assertEqual(observed["state"], "DEAD_OUTPUT_AMBIGUOUS")

    def test_partial_text_is_output_evidence_and_never_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, _sidecar, _events_raw = write_fake_cli_job(root)
            events_path = job_dir / "events.jsonl"
            events_path.write_text(
                json.dumps({"type": "text", "part": {"text": "partial answer", "messageID": "msg"}}) + "\n",
                encoding="utf-8",
            )
            record["events_path"] = str(events_path.resolve())
            (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "DEAD_OUTPUT_AMBIGUOUS")

    def test_controller_cancelled_job_with_session_and_partial_text_releases_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, _sidecar, _events_raw = write_fake_cli_job(root, session_id="ses_cancelled_1")
            events_path = job_dir / "events.jsonl"
            events_path.write_text(
                json.dumps({"type": "text", "part": {"text": "partial before cancel", "messageID": "msg"}}) + "\n",
                encoding="utf-8",
            )
            record["state"] = "interrupted"
            record["error"] = "Worker was cancelled by the local controller."
            record["cancelled_by_controller"] = True
            record["events_path"] = str(events_path.resolve())
            (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
                self.assertEqual(observed["state"], "TERMINAL_INTERRUPTED")
                self.assertEqual(observed["reason"], "controller_cancelled_job_has_no_verified_output")

                from scripts.opencode_cli_runner import OpenCodeCLIClient
                client = OpenCodeCLIClient()
                blocking = client._find_active_worker(
                    root,
                    role=record["role"],
                    worker_slot=record["worker_slot"],
                    model_id="opencode/next-fallback-model",
                    input_signature=record["input_signature"],
                    task_sha256="different_task_sha",
                    agent_policy_sha256=record["agent_policy_sha256"],
                    artifact_path=None,
                    result_path=record.get("result_path"),
                )
                self.assertIsNone(blocking)

    def test_terminal_interrupted_job_with_session_id_only_is_not_ambiguous(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, _sidecar, _events_raw = write_fake_cli_job(root, session_id="ses_interrupted_only")
            record["state"] = "interrupted"
            (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                observed = inspect_cli_job_lifecycle(root, JOB_ID)
            self.assertEqual(observed["state"], "TERMINAL_INTERRUPTED")

    def test_retirement_writes_immutable_audit_and_interrupted_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job_dir, record, sidecar, events_raw = write_fake_cli_job(root)
            record_path = job_dir / "job.json"
            sidecar_path = job_dir / f"{JOB_ID}.supervisor.json"
            observation = {
                "state": "DEAD_NO_OUTPUT",
                "job_id": JOB_ID,
                "record": record,
                "sidecar": sidecar,
                "record_path": str(record_path),
                "sidecar_path": str(sidecar_path),
                "record_sha256": hashlib.sha256(record_path.read_bytes()).hexdigest(),
                "sidecar_sha256": hashlib.sha256(sidecar_path.read_bytes()).hexdigest(),
                "events_sha256": hashlib.sha256(events_raw).hexdigest(),
                "events_path": str(job_dir / "events.jsonl"),
                "active_pids": [],
                "artifact_ready": False,
                "result_path_ready": False,
            }
            with patch("scripts.opencode_cli_runner.inspect_cli_job_lifecycle", return_value=observation):
                result = mark_cli_job_interrupted(root, JOB_ID, observation)
            self.assertTrue(result["reconciled"])
            saved = json.loads(record_path.read_text(encoding="utf-8"))
            audit = json.loads((job_dir / "reconciliation.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "interrupted")
            self.assertEqual(saved["recovery_status"], "INTERRUPTED_CONFIRMED")
            self.assertEqual(audit["original_state"], "outcome_unknown")
            self.assertEqual(audit["final_state"], "interrupted")
            self.assertEqual(audit["original_job_record"]["state"], "outcome_unknown")
            self.assertEqual(audit["original_supervisor_sidecar"]["local_state"], "outcome_unknown")
            self.assertNotEqual(saved["state"], "completed")
            self.assertEqual(audit["before_sha256"]["events"], hashlib.sha256(events_raw).hexdigest())

            # Simulate a retry where reconciliation.json already exists and job/sidecar metadata
            # changed (e.g. updated_at or partial finalization), while events.jsonl is unchanged:
            # mark_cli_job_interrupted must remain idempotent instead of returning
            # reconciliation_audit_identity_mismatch.
            sidecar_retry = json.loads(sidecar_path.read_text(encoding="utf-8"))
            sidecar_retry["updated_at"] = "2026-12-10T03:00:00+00:00"
            sidecar_path.write_text(json.dumps(sidecar_retry, ensure_ascii=False, indent=2), encoding="utf-8")
            retry_obs = dict(observation)
            retry_obs["record"] = json.loads(record_path.read_text(encoding="utf-8"))
            retry_obs["sidecar"] = sidecar_retry
            retry_obs["record_sha256"] = hashlib.sha256(record_path.read_bytes()).hexdigest()
            retry_obs["sidecar_sha256"] = hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
            with patch("scripts.opencode_cli_runner.inspect_cli_job_lifecycle", return_value=retry_obs):
                second_result = mark_cli_job_interrupted(root, JOB_ID, retry_obs)
            self.assertTrue(second_result["reconciled"])
            self.assertEqual(second_result["state"], "interrupted")


class Issue55SlotDecisionTests(unittest.TestCase):
    def write_intent(self, root: Path):
        job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / JOB_ID
        job_dir.mkdir(parents=True)
        record = {
            "job_id": JOB_ID,
            "role": "translator",
            "worker_slot": "asset:body_0006",
            "model_id": "opencode/seaglass-alpha-free",
            "input_signature": "body-0006-input-sha",
            "task_sha256": "1" * 64,
            "agent_policy_sha256": "2" * 64,
            "artifact_path": None,
            "result_path": None,
            "state": "outcome_unknown",
        }
        (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
        return record

    def test_only_proven_dead_no_output_allows_a_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.write_intent(root)
            observed = {
                "state": "DEAD_NO_OUTPUT",
                "job_id": JOB_ID,
                "record": record,
                "record_sha256": "a" * 64,
                "sidecar_sha256": "b" * 64,
                "events_sha256": "c" * 64,
            }
            with (
                patch("scripts.opencode_cli_runner.inspect_cli_job_lifecycle", return_value=observed),
                patch("scripts.opencode_cli_runner.recover_cli_job_session_export", return_value=observed),
                patch("scripts.opencode_cli_runner.mark_cli_job_interrupted", return_value={
                    "reconciled": True, "state": "interrupted",
                }),
            ):
                decision = worker_lifecycle.reconcile_chunk_intent(
                    record=record,
                    project_root=root,
                    worker_slot="asset:body_0006",
                    client=None,
                )
            self.assertEqual(decision.action, worker_lifecycle.ACTION_RETRY_NEW_ATTEMPT)
            self.assertEqual(decision.job_id, JOB_ID)

    def test_live_same_identity_job_resumes_exact_job(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.write_intent(root)
            observed = {"state": "ACTIVE_VERIFIED", "job_id": JOB_ID, "record": record, "active_pids": [202]}
            with patch("scripts.opencode_cli_runner.inspect_cli_job_lifecycle", return_value=observed):
                decision = worker_lifecycle.reconcile_chunk_intent(
                    record=record,
                    project_root=root,
                    worker_slot="asset:body_0006",
                    client=None,
                )
            self.assertEqual(decision.action, worker_lifecycle.ACTION_RESUME_JOB)
            self.assertEqual(decision.job_id, JOB_ID)

    def test_unknown_identity_and_unverified_output_are_fail_closed(self):
        for state in ("PROCESS_IDENTITY_UNKNOWN", "DEAD_OUTPUT_AMBIGUOUS"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                record = self.write_intent(root)
                observed = {"state": state, "job_id": JOB_ID, "record": record, "reason": "insufficient evidence"}
                with (
                    patch("scripts.opencode_cli_runner.inspect_cli_job_lifecycle", return_value=observed),
                    patch("scripts.opencode_cli_runner.recover_cli_job_session_export", return_value=observed),
                ):
                    decision = worker_lifecycle.reconcile_chunk_intent(
                        record=record,
                        project_root=root,
                        worker_slot="asset:body_0006",
                        client=None,
                    )
                self.assertEqual(decision.action, worker_lifecycle.ACTION_BLOCK_UNKNOWN)


if __name__ == "__main__":
    unittest.main()
