"""P0 Offline Counterexample & Lifecycle Closure Verification Suite.

Tests P0 scenarios against real workspace modules
using temporary directories and fake CLI/Supervisor artifacts (zero model calls).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts import opencode_cli_runner as runner
from scripts import translation_validator as tv


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _jobs_root(tmp_path: Path) -> Path:
    return tmp_path / "data" / "runtime" / "opencode" / "cli_jobs"


def _valid_events_jsonl(text: str = "Translated text with CO2 and 100 mA cm-2.") -> str:
    ev1 = {"type": "step_start", "sessionID": "ses_test_1"}
    ev2 = {"type": "text", "part": {"text": text}}
    ev3 = {
        "type": "step_finish",
        "part": {
            "reason": "stop",
            "tokens": {"input": 100, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "cost": 0.0,
        },
    }
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in (ev1, ev2, ev3)) + "\n"


def test_p0_1_and_2_supervisor_completed_job_json_stale(tmp_path: Path) -> None:
    """Scenario 1 & 2: Supervisor completed + events.jsonl complete, job.json still running."""
    job_id = "cli-00000000000000000000000000000001"
    job_dir = _jobs_root(tmp_path) / job_id
    _write_json(
        job_dir / "job.json",
        {
            "job_id": job_id,
            "attempt_id": "att-1",
            "state": "running",
            "pid": 999999,
            "supervisor_pid": 999998,
            "supervisor_start_token": "tok-sup-1",
            "session_id": "ses_test_1",
            "events_path": str(job_dir / "events.jsonl"),
            "stderr_path": str(job_dir / "stderr.log"),
        },
    )
    _write_json(
        job_dir / ".supervisor.json",
        {
            "job_id": job_id,
            "attempt_id": "att-1",
            "supervisor_pid": 999998,
            "supervisor_start_token": "tok-sup-1",
            "remote_state": "completed",
            "local_state": "result_collected",
            "child_exit_code": 0,
            "events_ready": True,
        },
    )
    (job_dir / "events.jsonl").write_text(_valid_events_jsonl(), encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")

    client = runner.OpenCodeCLIClient()
    res = client.wait_result(job_id=job_id, raw_root=str(tmp_path), timeout_sec=5, poll_interval=0.1)
    assert res["state"] == "completed"
    assert res["terminal_state"] == "completed"


def test_p0_3_supervisor_identity_mismatch_ignored(tmp_path: Path) -> None:
    """Scenario 3: .supervisor.json attempt_id/token mismatch must not overwrite current running attempt."""
    job_id = "cli-00000000000000000000000000000003"
    job_dir = _jobs_root(tmp_path) / job_id
    _write_json(
        job_dir / "job.json",
        {
            "job_id": job_id,
            "attempt_id": "att-current",
            "state": "running",
            "pid": os.getpid(),
            "supervisor_pid": os.getpid(),
            "supervisor_start_token": "tok-current",
            "session_id": "ses_test_3",
            "events_path": str(job_dir / "events.jsonl"),
            "stderr_path": str(job_dir / "stderr.log"),
        },
    )
    _write_json(
        job_dir / ".supervisor.json",
        {
            "job_id": job_id,
            "attempt_id": "att-stale",
            "supervisor_pid": 11111,
            "supervisor_start_token": "tok-stale",
            "remote_state": "completed",
            "local_state": "result_collected",
            "child_exit_code": 0,
        },
    )
    (job_dir / "events.jsonl").write_text(_valid_events_jsonl(), encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")

    client = runner.OpenCodeCLIClient()
    st = client.job_result(job_id=job_id, raw_root=str(tmp_path))
    assert st["state"] != "completed"


def test_p0_4_exit_zero_corrupt_events(tmp_path: Path) -> None:
    """Scenario 4: CLI exit_code=0 but events.jsonl is truncated/corrupt -> must NOT be completed."""
    job_id = "cli-00000000000000000000000000000004"
    job_dir = _jobs_root(tmp_path) / job_id
    _write_json(
        job_dir / "job.json",
        {
            "job_id": job_id,
            "attempt_id": "att-4",
            "state": "running",
            "pid": 999997,
            "supervisor_pid": 999996,
            "supervisor_start_token": "tok-4",
            "session_id": "ses_test_4",
            "events_path": str(job_dir / "events.jsonl"),
            "stderr_path": str(job_dir / "stderr.log"),
        },
    )
    _write_json(
        job_dir / ".supervisor.json",
        {
            "job_id": job_id,
            "attempt_id": "att-4",
            "supervisor_pid": 999996,
            "supervisor_start_token": "tok-4",
            "remote_state": "completed",
            "local_state": "result_collected",
            "child_exit_code": 0,
        },
    )
    (job_dir / "events.jsonl").write_text(json.dumps({"type": "step_start"}) + "\n", encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")

    client = runner.OpenCodeCLIClient()
    st = client.job_result(job_id=job_id, raw_root=str(tmp_path))
    assert st["state"] != "completed"


def test_p0_5_translation_validator_cjk_co2_and_real_error() -> None:
    """Scenario 5: CJK-adjacent CO2/CO2RR passes; real numeric mismatch still fails."""
    src = "The CO2RR performance with CO2 reaches 100 mA cm-2."
    good_zh = "采用CO2进行CO2RR反应的性能达到100 mA cm-2。"
    bad_zh = "采用CO进行CO2RR反应的性能达到999 mA cm-2。"

    res_good = tv.validate_translation_chunk_v2(src, good_zh)
    assert res_good.is_valid is True

    res_bad = tv.validate_translation_chunk_v2(src, bad_zh)
    assert res_bad.is_valid is False


def test_p0_8_wait_timeout_does_not_mark_failed(tmp_path: Path) -> None:
    """Scenario 8: wait_result timeout keeps running/outcome_unknown, never marks failed."""
    job_id = "cli-00000000000000000000000000000008"
    job_dir = _jobs_root(tmp_path) / job_id
    _write_json(
        job_dir / "job.json",
        {
            "job_id": job_id,
            "attempt_id": "att-8",
            "state": "running",
            "pid": os.getpid(),
            "supervisor_pid": os.getpid(),
            "supervisor_start_token": "tok-8",
            "session_id": "ses_test_8",
            "events_path": str(job_dir / "events.jsonl"),
            "stderr_path": str(job_dir / "stderr.log"),
        },
    )
    (job_dir / "events.jsonl").write_text("", encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")

    client = runner.OpenCodeCLIClient()
    res = client.wait_result(job_id=job_id, raw_root=str(tmp_path), timeout_sec=0.3, poll_interval=0.1)
    assert res["state"] in {"running", "outcome_unknown"}
