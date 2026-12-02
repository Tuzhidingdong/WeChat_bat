"""Offline mock/fixture regression tests for unified Worker Dispatch & Recovery."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.worker_lifecycle import (  # noqa: E402
    ACTION_BLOCK_UNKNOWN,
    ACTION_RESUME_JOB,
    ACTION_RETRY_NEW_ATTEMPT,
    STAGE_FAILED,
    STAGE_REJECTED_BEFORE_SUBMISSION,
    STAGE_SUBMITTED,
    STAGE_UNKNOWN,
    is_proven_pre_submission_error,
    new_attempt_id,
    reconcile_chunk_intent,
)


class _DummyClient:
    def __init__(self, status_map: dict[str, dict] | None = None):
        self.status_map = status_map or {}

    def job_status(self, *, job_id: str, raw_root: str) -> dict:
        return self.status_map.get(job_id, {"state": "running"})


class TestWorkerLifecycleRecovery(unittest.TestCase):
    def test_attempt_id_unique(self):
        ids = {new_attempt_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        for aid in ids:
            self.assertTrue(aid.startswith("att-"))

    def test_persisted_job_id_resumes_when_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = reconcile_chunk_intent(
                record={"chunk_id": "c1", "job_id": "cli-abc123", "state": "running"},
                project_root=tmp,
                worker_slot="paper:c1",
                client=_DummyClient({"cli-abc123": {"state": "running"}}),
            )
            self.assertEqual(dec.action, ACTION_RESUME_JOB)
            self.assertEqual(dec.job_id, "cli-abc123")
            self.assertEqual(dec.submission_stage, STAGE_SUBMITTED)

    def test_persisted_job_id_retries_when_remote_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = reconcile_chunk_intent(
                record={"chunk_id": "c1", "job_id": "cli-abc123", "state": "outcome_unknown"},
                project_root=tmp,
                worker_slot="paper:c1",
                client=_DummyClient({"cli-abc123": {"state": "failed"}}),
            )
            self.assertEqual(dec.action, ACTION_RETRY_NEW_ATTEMPT)
            self.assertEqual(dec.reason, "REMOTE_JOB_TERMINAL_FAILED")
            self.assertEqual(dec.submission_stage, STAGE_FAILED)

    def test_proven_pre_submission_flags_allow_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rec in (
                {"chunk_id": "c1", "submission_stage": STAGE_REJECTED_BEFORE_SUBMISSION},
                {"chunk_id": "c1", "error_category": "PRE_SUBMISSION_REJECTED"},
                {"chunk_id": "c1", "process_started": False},
                {"chunk_id": "c1", "remote_error": "Model blocked by the Dispatch free-model whitelist"},
            ):
                dec = reconcile_chunk_intent(
                    record=rec,
                    project_root=tmp,
                    worker_slot="paper:c1",
                )
                self.assertEqual(dec.action, ACTION_RETRY_NEW_ATTEMPT)
                self.assertEqual(dec.reason, "PROVEN_PRE_SUBMISSION_REJECTION")

    def test_reconcile_from_local_cli_job_record_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "data" / "runtime" / "opencode" / "cli_jobs" / "cli-local1"
            job_dir.mkdir(parents=True)
            (job_dir / "record.json").write_text(
                json.dumps({
                    "job_id": "cli-local1",
                    "worker_slot": "paper:c1",
                    "input_signature": "sig-1",
                    "model_id": "beam-free",
                    "state": "running",
                }),
                encoding="utf-8",
            )
            dec = reconcile_chunk_intent(
                record={"chunk_id": "c1", "attempt_input_sha": "sig-1", "model_id": "beam-free", "state": "starting"},
                project_root=tmp,
                worker_slot="paper:c1",
            )
            self.assertEqual(dec.action, ACTION_RESUME_JOB)
            self.assertEqual(dec.job_id, "cli-local1")
            self.assertEqual(dec.reason, "RECONCILED_LOCAL_CLI_JOB")

    def test_reconcile_from_local_cli_job_record_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "data" / "runtime" / "opencode" / "cli_jobs" / "cli-local2"
            job_dir.mkdir(parents=True)
            (job_dir / "record.json").write_text(
                json.dumps({
                    "job_id": "cli-local2",
                    "worker_slot": "paper:c2",
                    "input_signature": "sig-2",
                    "model_id": "beam-free",
                    "state": "failed",
                }),
                encoding="utf-8",
            )
            dec = reconcile_chunk_intent(
                record={"chunk_id": "c2", "attempt_input_sha": "sig-2", "model_id": "beam-free", "state": "starting"},
                project_root=tmp,
                worker_slot="paper:c2",
            )
            self.assertEqual(dec.action, ACTION_RETRY_NEW_ATTEMPT)
            self.assertEqual(dec.reason, "RECONCILED_FAILED_CLI_JOB")

    def test_legacy_outcome_unknown_reconciled_from_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            diag_dir = Path(tmp) / "diagnostics" / "body_0001_5df4e8d362"
            diag_dir.mkdir(parents=True)
            (diag_dir / "attempt_01.json").write_text(
                json.dumps({
                    "model_id": "hy4-flash-free",
                    "job_id": None,
                    "remote_error": "Model 'hy4-flash-free' was blocked by the Dispatch free-model whitelist.",
                }),
                encoding="utf-8",
            )
            dec = reconcile_chunk_intent(
                record={
                    "chunk_id": "body_0001_5df4e8d362",
                    "model_id": "hy4-flash-free",
                    "state": "outcome_unknown",
                    "job_id": None,
                },
                project_root=tmp,
                worker_slot="guoke:body_0001_5df4e8d362",
                diagnostics_dir=diag_dir,
            )
            self.assertEqual(dec.action, ACTION_RETRY_NEW_ATTEMPT)
            self.assertEqual(dec.reason, "RECONCILED_PRE_SUBMISSION_FROM_LOGS")

    def test_ambiguous_unknown_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = reconcile_chunk_intent(
                record={
                    "chunk_id": "body_9999_deadbeef",
                    "model_id": "beam-free",
                    "state": "outcome_unknown",
                    "job_id": None,
                },
                project_root=tmp,
                worker_slot="paper:body_9999_deadbeef",
            )
            self.assertEqual(dec.action, ACTION_BLOCK_UNKNOWN)
            self.assertEqual(dec.submission_stage, STAGE_UNKNOWN)

    def test_is_proven_pre_submission_error_markers(self):
        self.assertTrue(is_proven_pre_submission_error("OpenCode CLI was not found on PATH."))
        self.assertTrue(is_proven_pre_submission_error("not in the authorized free-model snapshot"))
        self.assertFalse(is_proven_pre_submission_error("Connection reset by peer"))

    def test_legacy_unknown_migrated_when_cli_jobs_scan_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli_jobs_dir = Path(tmp) / "data" / "runtime" / "opencode" / "cli_jobs"
            cli_jobs_dir.mkdir(parents=True, exist_ok=True)
            dec = reconcile_chunk_intent(
                record={
                    "chunk_id": "body_0001_5df4e8d362",
                    "model_id": "hy4-flash-free",
                    "state": "outcome_unknown",
                    "job_id": None,
                },
                project_root=tmp,
                worker_slot="translator_body_1_15f3515e",
            )
            self.assertEqual(dec.action, ACTION_RETRY_NEW_ATTEMPT)
            self.assertEqual(dec.reason, "LEGACY_UNKNOWN_NO_CLI_JOB_RECORD")
            self.assertEqual(dec.submission_stage, STAGE_REJECTED_BEFORE_SUBMISSION)

    def test_legacy_unknown_with_pid_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli_jobs_dir = Path(tmp) / "data" / "runtime" / "opencode" / "cli_jobs"
            cli_jobs_dir.mkdir(parents=True, exist_ok=True)
            dec = reconcile_chunk_intent(
                record={
                    "chunk_id": "body_0001_5df4e8d362",
                    "model_id": "hy4-flash-free",
                    "state": "outcome_unknown",
                    "job_id": None,
                    "pid": 12345,
                },
                project_root=tmp,
                worker_slot="translator_body_1_15f3515e",
            )
            self.assertEqual(dec.action, ACTION_BLOCK_UNKNOWN)
            self.assertEqual(dec.submission_stage, STAGE_UNKNOWN)


if __name__ == "__main__":
    unittest.main()



def test_refresh_reconciles_completed_supervisor_and_rejects_stale_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_refresh() reconciles valid .supervisor.json child_exit_code=0 and rejects stale .supervisor.json."""
    import json
    import scripts.opencode_cli_runner as cli_runner

    monkeypatch.setattr(cli_runner, "_session_export_summary", lambda *a, **kw: {})
    monkeypatch.setattr(cli_runner, "_pid_running", lambda _pid: False)
    monkeypatch.setattr(cli_runner, "_recorded_pid_matches", lambda _rec: False)

    client = cli_runner.OpenCodeCLIClient()

    # Case 1: valid .supervisor.json with child_exit_code=0 while job.json is still running
    job_id_1 = "cli-11111111111111111111111111111111"
    job_dir_1 = tmp_path / "data" / "runtime" / "opencode" / "cli_jobs" / job_id_1
    job_dir_1.mkdir(parents=True, exist_ok=True)
    events_1 = job_dir_1 / "events.jsonl"
    events_1.write_text(
        "\n".join([
            json.dumps({"type": "step_start", "sessionID": "ses_1"}),
            json.dumps({"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": "完整译文"}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_1", "part": {"type": "step-finish", "reason": "stop"}}),
        ]) + "\n",
        encoding="utf-8",
    )
    (job_dir_1 / "job.json").write_text(json.dumps({
        "job_id": job_id_1,
        "state": "running",
        "pid": 99991,
        "supervisor_pid": 99991,
        "created_at": "2026-11-17T10:41:22+00:00",
        "events_path": str(events_1),
        "stderr_path": str(job_dir_1 / "stderr.log"),
    }), encoding="utf-8")
    (job_dir_1 / f"{job_id_1}.supervisor.json").write_text(json.dumps({
        "job_id": job_id_1,
        "supervisor_pid": 99991,
        "child_pid": 99992,
        "child_exit_code": 0,
        "remote_state": "completed",
        "local_state": "result_collected",
        "updated_at": "2026-11-17T10:42:06+00:00",
    }), encoding="utf-8")

    _, rec1 = client._refresh(tmp_path, job_id_1)
    assert rec1["state"] == "completed"
    assert "supervisor_identity_warning" not in rec1

    # Case 2: stale .supervisor.json (updated_at < created_at) must not be trusted
    job_id_2 = "cli-22222222222222222222222222222222"
    job_dir_2 = tmp_path / "data" / "runtime" / "opencode" / "cli_jobs" / job_id_2
    job_dir_2.mkdir(parents=True, exist_ok=True)
    events_2 = job_dir_2 / "events.jsonl"
    events_2.write_text(json.dumps({"type": "step_start", "sessionID": "ses_2"}) + "\n", encoding="utf-8")
    (job_dir_2 / "job.json").write_text(json.dumps({
        "job_id": job_id_2,
        "state": "running",
        "pid": 88881,
        "supervisor_pid": 88881,
        "created_at": "2026-11-17T10:40:00+00:00",
        "events_path": str(events_2),
        "stderr_path": str(job_dir_2 / "stderr.log"),
    }), encoding="utf-8")
    (job_dir_2 / f"{job_id_2}.supervisor.json").write_text(json.dumps({
        "job_id": job_id_2,
        "supervisor_pid": 12676,
        "child_pid": 2492,
        "child_exit_code": 1,
        "remote_state": "failed",
        "local_state": "terminal_failure",
        "updated_at": "2026-11-17T10:11:32+00:00",
    }), encoding="utf-8")

    _, rec2 = client._refresh(tmp_path, job_id_2)
    assert rec2["state"] == "outcome_unknown"
    assert "stale_supervisor" in str(rec2.get("supervisor_identity_warning", ""))



def test_refresh_pid_reuse_sets_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When recorded PID is alive but _recorded_pid_matches() is False (PID reuse), _refresh() must return outcome_unknown."""
    import json
    import scripts.opencode_cli_runner as cli_runner

    monkeypatch.setattr(cli_runner, "_pid_running", lambda _pid: True)
    monkeypatch.setattr(cli_runner, "_recorded_pid_matches", lambda _rec: False)

    client = cli_runner.OpenCodeCLIClient()
    job_id = "cli-33333333333333333333333333333333"
    job_dir = tmp_path / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    events = job_dir / "events.jsonl"
    events.write_text("", encoding="utf-8")
    (job_dir / "job.json").write_text(json.dumps({
        "job_id": job_id,
        "state": "running",
        "pid": 77777,
        "process_start_token": "windows:old-token",
        "events_path": str(events),
        "stderr_path": str(job_dir / "stderr.log"),
    }), encoding="utf-8")

    _, rec = client._refresh(tmp_path, job_id)
    assert rec["state"] == "outcome_unknown"
    assert "creation identity" in str(rec.get("error", ""))
