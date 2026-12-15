from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import opencode_cli_runner as ocr


def _write_dead_outcome_unknown_job(
    root: Path,
    job_id: str,
    *,
    worker_slot: str,
    created_at_iso: str,
    model_id: str = "free/model-a",
    input_signature: str = "sig-old",
    result_path: Path | None = None,
) -> Path:
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    events_path = job_dir / "events.jsonl"
    stderr_path = job_dir / "stderr.log"
    events_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")
    record = {
        "schema_version": 1,
        "engine": "opencode_cli",
        "job_id": job_id,
        "attempt_id": job_id,
        "role": "reviewer",
        "worker_slot": worker_slot,
        "model_id": model_id,
        "input_signature": input_signature,
        "task_sha256": "task-old",
        "agent_policy_sha256": "policy-v1",
        "requested_session_id": None,
        "result_path": str(result_path.resolve()) if result_path else None,
        "artifact_path": None,
        "events_path": str(events_path.resolve()),
        "stderr_path": str(stderr_path.resolve()),
        "pid": 999991,
        "supervisor_pid": 999991,
        "process_start_token": "windows:111111",
        "state": "outcome_unknown",
        "exit_code": 0,
        "final_text_sha256": None,
        "session_id": "ses_hist_001",
        "error": None,
        "cancelled_by_controller": False,
        "created_at": created_at_iso,
        "started_at": created_at_iso,
        "finished_at": None,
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
        "remote_state": "completed",
        "local_state": "result_collected",
        "child_exit_code": 0,
        "output_path": str(events_path.resolve()),
        "updated_at": created_at_iso,
    }
    (job_dir / "job.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    (job_dir / f"{job_id}.supervisor.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    return job_dir


def test_archive_stale_dead_cli_jobs_uses_created_at_even_when_job_json_mtime_is_recent(
    tmp_path: Path,
):
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(hours=36)).isoformat().replace("+00:00", "Z")
    recent_iso = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    old_job_id = "cli-469429f531e045899ef4ec329af39afc"
    recent_job_id = "cli-fbd133e17bd145309d5d6b021eda0aa1"

    old_dir = _write_dead_outcome_unknown_job(
        tmp_path,
        old_job_id,
        worker_slot="sentence_repair_body_0017_a662a599d0_iss_002",
        created_at_iso=old_iso,
    )
    recent_dir = _write_dead_outcome_unknown_job(
        tmp_path,
        recent_job_id,
        worker_slot="sentence_repair_body_0017_a662a599d0_iss_002",
        created_at_iso=recent_iso,
    )
    # Note: both job.json files have mtime == now (just written), mimicking daily status refresh.
    assert old_dir.is_dir() and recent_dir.is_dir()

    summary = ocr.archive_stale_dead_cli_jobs(
        tmp_path,
        max_age_hours=24.0,
        now_ts=time.time(),
        pid_running_fn=lambda pid: False,
    )
    assert old_job_id in summary["archived"]
    assert not old_dir.exists()
    assert recent_job_id in summary["skipped_recent"]
    assert recent_dir.is_dir()


def test_empty_dead_outcome_unknown_job_does_not_block_different_model_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    now = datetime.now(timezone.utc)
    iso = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    slot = "sentence_repair_body_0017_a662a599d0_iss_002"
    shared_result = tmp_path / "work" / "review_report.md"

    _write_dead_outcome_unknown_job(
        tmp_path,
        "cli-469429f531e045899ef4ec329af39afc",
        worker_slot=slot,
        created_at_iso=iso,
        model_id="free/model-a",
        input_signature="sig-round1",
        result_path=shared_result,
    )

    monkeypatch.setattr(ocr, "_pid_running", lambda pid: False)
    monkeypatch.setattr(ocr, "recover_cli_job_session_export", lambda root, obs: obs)

    runner = ocr.OpenCodeCLIClient()
    # Different model/input on the same slot & result_path must NOT be blocked when the dead job produced zero output.
    res = runner._find_active_worker(
        tmp_path,
        role="reviewer",
        worker_slot=slot,
        model_id="free/model-b",
        input_signature="sig-round2",
        task_sha256="task-new",
        agent_policy_sha256="policy-v1",
        artifact_path=None,
        result_path=str(shared_result),
        requested_session_id=None,
    )
    assert res is None

    # Same exact input + model still fails closed so duplicate blind retries are prevented.
    with pytest.raises(ocr.OpenCodeCLIError):
        runner._find_active_worker(
            tmp_path,
            role="reviewer",
            worker_slot=slot,
            model_id="free/model-a",
            input_signature="sig-round1",
            task_sha256="task-old",
            agent_policy_sha256="policy-v1",
            artifact_path=None,
            result_path=str(shared_result),
            requested_session_id=None,
        )

    # If an unverified output file actually exists on disk, it MUST still fail closed even for a different model.
    shared_result.parent.mkdir(parents=True, exist_ok=True)
    shared_result.write_text("unverified partial output", encoding="utf-8")
    with pytest.raises(ocr.OpenCodeCLIError):
        runner._find_active_worker(
            tmp_path,
            role="reviewer",
            worker_slot=slot,
            model_id="free/model-b",
            input_signature="sig-round2",
            task_sha256="task-new",
            agent_policy_sha256="policy-v1",
            artifact_path=None,
            result_path=str(shared_result),
            requested_session_id=None,
        )


def test_completed_dead_reviewer_job_with_archived_result_does_not_block_round2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Reproduces 2026-12-15 guoke_lowcarbon cli-8a7a7fd:
    Round 1 Reviewer completed, review_report.md was archived to round1.fail.md,
    and session export mismatch flagged DEAD_OUTPUT_AMBIGUOUS. Round 2 must NOT be blocked."""
    now = datetime.now(timezone.utc)
    iso = (now - timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    slot = "lead_reviewer_4d093268"
    shared_result = tmp_path / "work" / "review_report.md"  # does NOT exist on disk (already archived)

    job_dir = _write_dead_outcome_unknown_job(
        tmp_path,
        "cli-8a7a7fdda433482e8c0c015ab3317fdb",
        worker_slot=slot,
        created_at_iso=iso,
        model_id="opencode/nemotron-3.5-lightning-free",
        input_signature="sig-round1",
        result_path=shared_result,
    )
    rec_path = job_dir / "job.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["state"] = "completed"
    rec["finished_at"] = iso
    rec_path.write_text(json.dumps(rec, indent=2), encoding="utf-8")

    monkeypatch.setattr(ocr, "_pid_running", lambda pid: False)
    monkeypatch.setattr(
        ocr,
        "recover_cli_job_session_export",
        lambda root, obs: {
            **obs,
            "state": "DEAD_OUTPUT_AMBIGUOUS",
            "reason": "session_export_not_identical_to_complete_job_event_text",
            "final_text": "some round1 text",
        },
    )

    runner = ocr.OpenCodeCLIClient()
    res = runner._find_active_worker(
        tmp_path,
        role="reviewer",
        worker_slot=slot,
        model_id="opencode/nemotron-3.5-lightning-free",
        input_signature="sig-round2",
        task_sha256="task-round2",
        agent_policy_sha256="policy-v1",
        artifact_path=None,
        result_path=str(shared_result),
        requested_session_id=None,
    )
    assert res is None
