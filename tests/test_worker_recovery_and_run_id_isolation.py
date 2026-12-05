import json
from pathlib import Path
from unittest.mock import patch

import scripts.run_autonomous as run_autonomous
import scripts.windows_launcher as windows_launcher


def test_reconcile_completed_no_artifact_marks_recovery_required(tmp_path: Path):
    manifest_path = tmp_path / "chunks_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chunks": [
                    {
                        "chunk_id": "body_0001_abc",
                        "job_id": "cli-9222b2a4a7434375ae9955ea0b1b6c23",
                        "session_id": "ses_e1e58a727ffeMreSmiX1lTgXQY",
                        "state": "outcome_unknown",
                        "output_path": str(tmp_path / "missing.zh.md"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    records = [
        {
            "job_id": "cli-9222b2a4a7434375ae9955ea0b1b6c23",
            "role": "translator",
            "model_id": "longcat-2.5-free",
            "session_id": "ses_e1e58a727ffeMreSmiX1lTgXQY",
            "record_kind": "translation_chunk_manifest",
            "record_path": str(manifest_path),
            "output_path": str(tmp_path / "missing.zh.md"),
            "remote_job_state": "completed",
        }
    ]
    with (
        patch("scripts.run_autonomous._collect_worker_jobs", return_value={"cli-9222b2a4a7434375ae9955ea0b1b6c23": records[0]}),
        patch("scripts.worker_orchestrator.core.CLIENT.job_result", return_value={"state": "completed", "usage": {}}),
    ):
        results = run_autonomous._monitor_worker_jobs([], run_dir, timeout_seconds=0)

    assert len(results) == 1
    assert results[0]["remote_job_state"] == "completed_no_artifact"
    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    chunk = updated["chunks"][0]
    assert chunk["state"] == "RECOVERY_REQUIRED"
    assert chunk["job_id"] == "cli-9222b2a4a7434375ae9955ea0b1b6c23"
    assert chunk["session_id"] == "ses_e1e58a727ffeMreSmiX1lTgXQY"


def test_new_run_creates_unique_controller_id_even_with_incomplete_run(tmp_path: Path):
    old_dir = tmp_path / "2026-11-16" / "20261116T010001-oldrun"
    old_dir.mkdir(parents=True)
    (old_dir / "controller_manifest.json").write_text(
        json.dumps(
            {
                "controller_run_id": "20261116T010001-oldrun",
                "status": "NEEDS_RECOVERY",
                "failed_stage": "阶段 1/8：环境检查",
                "preflight_error": "old preflight error",
                "accounts": {},
            }
        ),
        encoding="utf-8",
    )

    with (
        patch("scripts.run_autonomous._controller_root", return_value=tmp_path),
        patch("scripts.run_autonomous._acquire_lock", side_effect=RuntimeError("stop_after_init")),
    ):
        try:
            run_autonomous.run_controller(resume_dir=None)
        except RuntimeError:
            pass

    manifests = list(tmp_path.glob("**/controller_manifest.json"))
    run_ids = {json.loads(p.read_text(encoding="utf-8"))["controller_run_id"] for p in manifests}
    assert len(run_ids) == 2
    assert "20261116T010001-oldrun" in run_ids


def test_explicit_resume_preserves_id_and_clears_stale_preflight_errors(tmp_path: Path):
    old_dir = tmp_path / "2026-11-16" / "20261116T010001-oldrun"
    old_dir.mkdir(parents=True)
    manifest_path = old_dir / "controller_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "controller_run_id": "20261116T010001-oldrun",
                "status": "PREFLIGHT_FAILED",
                "failed_stage": "阶段 1/8：环境检查",
                "preflight_error": "old preflight error",
                "accounts": {},
            }
        ),
        encoding="utf-8",
    )

    with (
        patch("scripts.run_autonomous._controller_root", return_value=tmp_path),
        patch("scripts.run_autonomous._acquire_lock", side_effect=RuntimeError("stop_after_init")),
    ):
        try:
            run_autonomous.run_controller(resume_dir=old_dir)
        except RuntimeError:
            pass

    updated = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert updated["controller_run_id"] == "20261116T010001-oldrun"
    assert updated["status"] == "RECOVERING"
    assert "failed_stage" not in updated
    assert "preflight_error" not in updated


def test_format_failure_summary_isolates_old_preflight_and_reports_stage_6(tmp_path: Path):
    manifest = {
        "controller_run_id": "20261116T093000-newrun",
        "status": "NEEDS_RECOVERY",
        "failed_stage": "阶段 1/8：环境检查",
        "preflight_error": "RuntimeError: config/browser.json is missing live UI selectors",
        "accounts": {
            "guoke_lowcarbon": {
                "label": "国科低碳视界",
                "status": "RECOVERY_REQUIRED",
                "failed_stage": "阶段 6/8：文章审核与排版",
                "error": "RuntimeError: Translator job cli-9222b2a4a7434375ae9955ea0b1b6c23",
            }
        },
    }
    preflight = {"status": "PREFLIGHT_PASSED"}
    summary = windows_launcher.format_failure_summary(
        manifest=manifest,
        preflight=preflight,
        run_dir=tmp_path,
        log_path=tmp_path / "run.log",
        error_path=tmp_path / "latest_error.txt",
        preflight_path=tmp_path / "preflight_last.json",
        exit_code=2,
        launch_error=None,
    )
    assert "阶段 6/8：文章审核与排版" in summary
    assert "阶段 1/8：环境检查" not in summary
    assert "missing live UI selectors" not in summary
