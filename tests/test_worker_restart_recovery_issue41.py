from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner as cli
from scripts.worker_artifacts import prepare_worker_artifact, worker_artifact_paths
from scripts.worker_lifecycle import (
    ACTION_BLOCK_UNKNOWN,
    ACTION_RETRY_NEW_ATTEMPT,
    reconcile_chunk_intent,
    reconcile_dead_no_output_attempt,
)


class WorkerRestartRecoveryIssue41Tests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def _job_fixture(self, *, job_id: str, pid: int = 0, state: str = "outcome_unknown",
                     artifact_path: Path | None = None):
        client = cli.OpenCodeCLIClient()
        paths = client._job_paths(self.root, job_id)
        paths["directory"].mkdir(parents=True)
        record = {
            "job_id": job_id,
            "role": "translator",
            "worker_slot": "translator:body_0006",
            "model_id": "provider/model",
            "input_signature": "input-sha-123",
            "task_sha256": "task-sha-123",
            "agent_policy_sha256": "agent-sha-123",
            "pid": pid,
            "supervisor_pid": pid,
            "process_start_token": "sup-token" if pid else None,
            "state": state,
            "created_at": "2026-12-01T08:00:00+00:00",
            "exit_code": 0 if state == "completed" else None,
            "artifact_path": str(artifact_path.resolve()) if artifact_path else None,
            "result_path": None,
            "events_path": str(paths["events"].resolve()),
            "exit_code": None,
            "session_id": None,
        }
        paths["record"].write_text(json.dumps(record), encoding="utf-8")
        paths["events"].write_text("", encoding="utf-8")
        sidecar = {
            "job_id": job_id,
            "attempt_id": job_id,
            "chunk_id": job_id,
            "supervisor_pid": pid or 0,
            "child_pid": None,
            "supervisor_start_token": "sup-token" if pid else None,
            "child_start_token": None,
            "child_exit_code": 0 if state == "completed" else None,
            "remote_state": "completed" if state == "completed" else ("cancelled" if state == "interrupted" else ("unknown" if state == "outcome_unknown" else state)),
            "local_state": "result_collected" if state == "completed" else "waiting",
            "output_path": str(paths["events"].resolve()),
            "updated_at": "2026-12-01T08:00:00+00:00",
        }
        (paths["directory"] / f"{job_id}.supervisor.json").write_text(
            json.dumps(sidecar), encoding="utf-8"
        )
        return record, paths

    def test_restart_stops_exact_supervisor_and_cli_child_before_releasing_chunk(self):
        job_id = "cli-" + "1" * 32
        record, paths = self._job_fixture(job_id=job_id, pid=410)
        sidecar = paths["directory"] / f"{job_id}.supervisor.json"
        sidecar.write_text(json.dumps({
            "chunk_id": job_id, "attempt_id": job_id, "job_id": job_id,
            "supervisor_pid": 410, "child_pid": 411,
            "supervisor_start_token": "sup-token", "child_start_token": "child-token",
            "remote_state": "running", "local_state": "waiting",
        }), encoding="utf-8")
        alive = {410: True, 411: True}
        tokens = {410: "sup-token", 411: "child-token"}
        scans = iter([
            {410: f"python --state-dir /data/runtime/opencode/cli_jobs/{job_id}",
             411: f"opencode run --file /data/runtime/opencode/cli_jobs/{job_id}/task.md"},
            {},
        ])

        def fake_kill(pid, _sig):
            alive[pid] = False
            if pid == 410:
                alive[411] = False

        def fake_taskkill(args, **_kwargs):
            alive[410] = False
            alive[411] = False
            return cli.subprocess.CompletedProcess(args, 0)

        client = cli.OpenCodeCLIClient()
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_pid_running", side_effect=lambda pid: alive.get(pid, False)),
            patch.object(cli, "_process_start_token", side_effect=lambda pid: tokens.get(pid)),
            patch.object(cli, "_list_job_processes", side_effect=lambda *_: next(scans)),
            patch.object(cli.time, "sleep", return_value=None),
        ):
            if cli.os.name == "nt":
                with patch.object(cli.subprocess, "run", side_effect=fake_taskkill):
                    result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
            else:
                with patch.object(cli.os, "kill", side_effect=fake_kill):
                    result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))

        saved = json.loads(paths["record"].read_text(encoding="utf-8"))
        saved_sidecar = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertTrue(result["terminated"])
        self.assertEqual(result["state"], "interrupted")
        self.assertEqual(alive, {410: False, 411: False})
        self.assertEqual(saved["state"], "interrupted")
        self.assertEqual(saved["recovery_status"], "INTERRUPTED_CONFIRMED")
        self.assertEqual(saved_sidecar["local_state"], "terminal_failure")

    def test_dead_pid_no_output_is_closed_as_interrupted_and_retryable(self):
        job_id = "cli-" + "2" * 32
        _record, paths = self._job_fixture(job_id=job_id, pid=0)
        paths["events"].write_text(
            json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}) + "\n",
            encoding="utf-8",
        )
        with (
            patch.object(cli, "_pid_running", return_value=False),
            patch.object(cli, "_list_job_processes", return_value={}),
        ):
            decision = reconcile_chunk_intent(
                record={
                    "chunk_id": "body_0006", "job_id": job_id, "model_id": "provider/model",
                    "attempt_input_sha": "input-sha-123", "state": "outcome_unknown",
                },
                project_root=self.root,
                worker_slot="translator:body_0006",
            )
        saved = json.loads(paths["record"].read_text(encoding="utf-8"))
        self.assertEqual(decision.action, ACTION_RETRY_NEW_ATTEMPT)
        self.assertEqual(decision.reason, "DEAD_NO_OUTPUT_SLOT_WIDE_CONFIRMED")
        self.assertEqual(saved["state"], "interrupted")

    def test_live_cli_child_prevents_dead_no_output_retirement(self):
        job_id = "cli-" + "3" * 32
        _record, paths = self._job_fixture(job_id=job_id, pid=510)
        sidecar = paths["directory"] / f"{job_id}.supervisor.json"
        sidecar.write_text(json.dumps({
            "chunk_id": job_id, "attempt_id": job_id, "job_id": job_id,
            "supervisor_pid": 510, "child_pid": 511,
            "supervisor_start_token": "sup-token", "child_start_token": "child-token",
            "child_exit_code": None, "remote_state": "running", "local_state": "waiting",
            "output_path": str(paths["events"].resolve()), "updated_at": "2026-12-01T08:00:00+00:00",
        }), encoding="utf-8")
        paths["events"].write_text(
            json.dumps({"type": "tool_use", "part": {"tool": "glob", "state": {"status": "completed"}}}) + "\n",
            encoding="utf-8",
        )
        with patch.object(cli, "_list_job_processes", return_value={}), \
             patch.object(cli, "_process_start_token", side_effect=lambda pid: "child-token" if pid == 511 else "sup-token"):
            result = reconcile_dead_no_output_attempt(
                job_dir=paths["directory"], pid_running_fn=lambda pid: pid == 511,
            )
        self.assertFalse(result["reconciled"])
        self.assertEqual(result["observation_state"], "ACTIVE_VERIFIED")
        self.assertEqual(json.loads(paths["record"].read_text(encoding="utf-8"))["state"], "outcome_unknown")

    def test_ready_translation_is_recovered_without_killing_worker(self):
        job_id = "cli-" + "4" * 32
        final = self.root / "translation.md"
        record, paths = self._job_fixture(
            job_id=job_id, pid=610, state="running", artifact_path=final,
        )
        prepare_worker_artifact(
            final, content="完整译文正文", role="translator",
            model_id="provider/model", input_signature="input-sha-123",
        )
        client = cli.OpenCodeCLIClient()
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_list_job_processes", side_effect=AssertionError("ready result must be recovered first")),
            patch.object(cli.os, "kill", side_effect=AssertionError("ready result must not be killed")),
        ):
            result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
        self.assertTrue(result["artifact_ready"])
        self.assertEqual(final.read_text(encoding="utf-8"), "完整译文正文")
        self.assertTrue(worker_artifact_paths(final)["receipt"].is_file())
        self.assertEqual(json.loads(paths["record"].read_text(encoding="utf-8"))["state"], "running")

    def test_hash_bound_result_path_is_recovered_before_process_termination(self):
        job_id = "cli-" + "b" * 32
        result_path = self.root / "review-result.md"
        result_text = "已完成的审核结果"
        result_path.write_text(result_text, encoding="utf-8")
        record, paths = self._job_fixture(job_id=job_id, pid=715, state="outcome_unknown")
        record.update({
            "role": "reviewer",
            "artifact_path": None,
            "result_path": str(result_path),
            "task_sha256": "review-task-sha",
            "input_signature": "review-input-sha",
            "recovered_final_text_sha256": cli._sha256(result_text.encode("utf-8")),
            "recovery_note": "complete_final_response_preserved_before_process_reconciliation",
        })
        paths["record"].write_text(json.dumps(record), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_list_job_processes", side_effect=AssertionError("verified result must be recovered first")),
            patch.object(cli.os, "kill", side_effect=AssertionError("verified result must not be killed")),
            patch.object(cli.subprocess, "run", side_effect=AssertionError("verified result must not be killed")),
        ):
            result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
        self.assertTrue(result["result_recovered"])
        self.assertFalse(result["terminated"])
        self.assertEqual(result_path.read_text(encoding="utf-8"), result_text)
        self.assertEqual(result["result_sha256"], cli._sha256(result_text.encode("utf-8")))
        self.assertEqual(result["state"], "completed")
        saved = json.loads(paths["record"].read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "completed")
        self.assertEqual(saved["final_text_sha256"], result["result_sha256"])

    def test_terminal_session_export_is_saved_to_result_path_before_termination(self):
        job_id = "cli-" + "c" * 32
        result_path = self.root / "review-session-export.md"
        record, paths = self._job_fixture(job_id=job_id, pid=716, state="outcome_unknown")
        record.update({
            "role": "reviewer",
            "artifact_path": None,
            "result_path": str(result_path),
            "task_sha256": "review-task-sha",
            "input_signature": "review-input-sha",
        })
        paths["record"].write_text(json.dumps(record), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_read_events", return_value=[]),
            patch.object(cli, "_session_id", return_value="ses-test"),
            patch.object(cli, "_last_message_id", return_value="msg-final"),
            patch.object(cli, "_session_export_summary", return_value={
                "final_text": "Session Export 审核结论",
                "finish": "stop",
            }),
            patch.object(cli, "resolve_cli", return_value="opencode"),
            patch.object(cli, "_list_job_processes", side_effect=AssertionError("terminal result must be recovered first")),
            patch.object(cli.os, "kill", side_effect=AssertionError("terminal result must not be killed")),
        ):
            result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
        self.assertTrue(result["result_recovered"])
        self.assertFalse(result["terminated"])
        self.assertEqual(result_path.read_text(encoding="utf-8"), "Session Export 审核结论")
        saved = json.loads(paths["record"].read_text(encoding="utf-8"))
        self.assertEqual(saved["recovered_final_text_sha256"], result["result_sha256"])
        self.assertEqual(saved["recovery_note"], "complete_final_response_preserved_before_process_reconciliation")
        self.assertEqual(saved["state"], "completed")
        self.assertEqual(result["state"], "completed")

    def test_pid_reuse_or_creation_token_mismatch_is_never_killed(self):
        job_id = "cli-" + "5" * 32
        record, paths = self._job_fixture(job_id=job_id, pid=710)
        client = cli.OpenCodeCLIClient()
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_list_job_processes", return_value={710: "python unrelated"}),
            patch.object(cli, "_pid_running", return_value=True),
            patch.object(cli, "_process_start_token", return_value="reused-pid-new-token"),
            patch.object(cli.subprocess, "run") as taskkill,
            patch.object(cli.os, "kill") as kill,
        ):
            result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
        taskkill.assert_not_called()
        kill.assert_not_called()
        self.assertEqual(result["state"], "outcome_unknown")
        self.assertFalse(result["terminated"])
        saved = json.loads(paths["record"].read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "outcome_unknown")
        self.assertIn("creation_token_mismatch", saved["recovery_diagnostic"])

    def test_termination_failure_keeps_job_occupied(self):
        job_id = "cli-" + "6" * 32
        record, paths = self._job_fixture(job_id=job_id, pid=810)
        client = cli.OpenCodeCLIClient()
        def fail_termination(*_args, **_kwargs):
            raise PermissionError("denied")
        with (
            patch.object(client, "_refresh", return_value=(paths, record)),
            patch.object(cli, "_list_job_processes", return_value={810: f"python /cli_jobs/{job_id}/supervisor"}),
            patch.object(cli, "_pid_running", return_value=True),
            patch.object(cli, "_process_start_token", return_value="sup-token"),
        ):
            if cli.os.name == "nt":
                with patch.object(cli.subprocess, "run", side_effect=fail_termination):
                    result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
            else:
                with patch.object(cli.os, "kill", side_effect=fail_termination):
                    result = client.cancel_worker(job_id=job_id, raw_root=str(self.root))
        self.assertFalse(result["terminated"])
        self.assertEqual(result["state"], "outcome_unknown")
        self.assertEqual(json.loads(paths["record"].read_text(encoding="utf-8"))["state"], "outcome_unknown")

        class NonStoppingClient:
            def job_status(self, **_kwargs):
                return {"state": "outcome_unknown"}
            def cancel_worker(self, **_kwargs):
                return result

        with (
            patch.object(cli, "_pid_running", return_value=True),
            patch.object(cli, "_list_job_processes", return_value={810: f"python /cli_jobs/{job_id}/supervisor"}),
        ):
            decision = reconcile_chunk_intent(
                record={"chunk_id": "body_0006", "job_id": job_id, "model_id": "provider/model",
                        "attempt_input_sha": "input-sha-123", "state": "outcome_unknown"},
                project_root=self.root,
                worker_slot="translator:body_0006",
                client=NonStoppingClient(),
            )
        self.assertEqual(decision.action, ACTION_BLOCK_UNKNOWN)

    def test_interrupted_job_is_not_reattached_as_an_unresolved_worker(self):
        job_id = "cli-" + "7" * 32
        record, paths = self._job_fixture(job_id=job_id, pid=0, state="interrupted")
        record.update({
            "state": "interrupted", "model_id": "provider/model",
            "input_signature": "input-sha-123", "artifact_path": None, "result_path": None,
        })
        paths["record"].write_text(json.dumps(record), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        found = client._find_active_worker(
            self.root, role="translator", worker_slot="translator:body_0006",
            model_id="provider/model", input_signature="input-sha-123",
            task_sha256="task-sha-123", agent_policy_sha256="agent-sha-123",
            artifact_path=None, result_path=None,
        )
        self.assertIsNone(found)


    def test_completed_job_result_is_recovered_instead_of_marked_retryable(self):
        job_id = "cli-" + "a" * 32
        result_file = self.root / "completed-result.md"
        result_file.write_text("completed translation", encoding="utf-8")
        record, paths = self._job_fixture(job_id=job_id, pid=0, state="completed")
        record["result_path"] = str(result_file)
        record["final_text_sha256"] = cli._sha256(b"completed translation")
        paths["record"].write_text(json.dumps(record), encoding="utf-8")
        sidecar_path = paths["directory"] / f"{job_id}.supervisor.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["child_exit_code"] = 0
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        paths["events"].write_text(
            json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}) + "\n",
            encoding="utf-8",
        )
        client = cli.OpenCodeCLIClient()
        decision = reconcile_chunk_intent(
            record={
                "chunk_id": "body_0006", "job_id": job_id, "model_id": "provider/model",
                "attempt_input_sha": "input-sha-123", "state": "outcome_unknown",
            },
            project_root=self.root,
            worker_slot="translator:body_0006",
            client=client,
        )
        self.assertEqual(decision.action, "RESUME_JOB")
        self.assertEqual(result_file.read_text(encoding="utf-8"), "completed translation")
        self.assertEqual(json.loads(paths["record"].read_text(encoding="utf-8"))["state"], "completed")

    def test_windows_job_directory_path_is_normalized_for_legacy_process_matching(self):
        job_id = "cli-" + "8" * 32
        windows_command = rf"python.exe --state-dir C:\Agent\data\runtime\opencode\cli_jobs\{job_id}"
        self.assertTrue(cli._job_command_line_matches(Path("C:/Agent"), job_id, windows_command))
        self.assertFalse(cli._job_command_line_matches(Path("C:/Agent"), "cli-" + "9" * 32, windows_command))

    def test_lifecycle_scan_reads_actual_job_json_record(self):
        from scripts.worker_lifecycle import _scan_local_cli_jobs_with_status

        job_id = "cli-" + "9" * 32
        job_dir = self.root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(json.dumps({
            "job_id": job_id,
            "role": "translator",
            "worker_slot": "translator:body_0006",
            "input_signature": "input-sha-123",
            "model_id": "provider/model",
            "state": "running",
        }), encoding="utf-8")
        matches, scan_ok = _scan_local_cli_jobs_with_status(
            self.root,
            worker_slot="translator:body_0006",
            input_signature="input-sha-123",
            model_id="provider/model",
        )
        self.assertTrue(scan_ok)
        self.assertEqual([item["job_id"] for item in matches], [job_id])


if __name__ == "__main__":
    unittest.main()
