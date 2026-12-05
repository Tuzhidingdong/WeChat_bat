from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts import worker_orchestrator as wo
from scripts.worker_artifacts import prepare_worker_artifact, worker_artifact_paths


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_chunk(tmp_path: Path):
    chunk_id = "body_0004_1f272fe254"
    source_chunk = "The DOI is 10.1038/s41586-026-11282-0.1 and the sample showed 12.5% efficiency."
    output_path = tmp_path / "sections" / "body_0004_1f272fe254.zh.md"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    progress_path = tmp_path / "progress.json"
    base_draft = "该论文的 DOI 为 10.1038/s41586 026 11282 0.1，样品效率为 12.5%。"
    valid_patch = (
        "<<<PATCH_START>>>\n"
        "<<<FIND>>>\n"
        "10.1038/s41586 026 11282 0.1\n"
        "<<<REPLACE>>>\n"
        "10.1038/s41586-026-11282-0.1\n"
        "<<<PATCH_END>>>"
    )
    return chunk_id, source_chunk, output_path, progress_path, base_draft, valid_patch


def _call_attempt(
    tmp_path: Path,
    *,
    chunk_id: str,
    source_chunk: str,
    sig: str,
    output_path: Path,
    progress_path: Path,
    active_resume: dict | None,
    base_draft: str,
):
    return wo._execute_translation_attempt(
        project_root=str(tmp_path),
        asset_name="paper_body",
        chunk_id=chunk_id,
        source_chunk=source_chunk,
        source_input_sha=_sha256(source_chunk),
        attempt_input_sig=sig,
        output_path=output_path,
        progress_path=progress_path,
        new_records=[],
        candidate={"model_id": "free-model"},
        attempt_index=1,
        attempt_kind="repair",
        repair_round=1,
        worker_slot="translator_body_4_r1",
        prompt="repair prompt with ⟦P01⟧",
        catalog_source="cache",
        allow_over_limit=False,
        timeout_seconds=1,
        active_resume=active_resume,
        base_draft_for_patch=base_draft,
    )


def _patch_env(mock_client):
    return (
        patch.object(wo.core, "CLIENT", mock_client),
        patch.object(wo, "_throttle_worker_dispatch", return_value=None),
        patch.object(wo, "_record_model_attempt", return_value=None),
        patch.object(wo, "_reconcile_worker_usage", return_value=None),
        patch.object(wo, "_note_worker_rate_limit", return_value=None),
        patch(
            "scripts.translation_validator.validate_translation_chunk_v2",
            side_effect=lambda src, txt, **kw: SimpleNamespace(
                is_valid=("10.1038/s41586-026-11282-0.1" in txt and "<<<PATCH_START>>>" not in txt),
                reason_code="OK" if ("10.1038/s41586-026-11282-0.1" in txt and "<<<PATCH_START>>>" not in txt) else "DOI_MISMATCH",
                summary="ok" if "10.1038/s41586-026-11282-0.1" in txt else "doi mismatch",
            ),
        ),
    )


def test_deadline_running_then_job_result_completed_consumes_artifact(tmp_path: Path):
    chunk_id, source_chunk, output_path, progress_path, base_draft, valid_patch = _make_chunk(tmp_path)
    job_id = "cli-race-test-1"
    sig = wo._sha256_bytes(b"sig-1")

    calls = {"n": 0}

    def fake_wait_result(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"job_id": job_id, "state": "running", "terminal_state": "running"}
        prepare_worker_artifact(
            output_path, content=valid_patch, role="translator",
            model_id="free-model", input_signature=sig,
        )
        return {"job_id": job_id, "state": "completed", "terminal_state": "completed"}

    def fake_job_result(**kwargs):
        return {"job_id": job_id, "state": "completed", "terminal_state": "completed", "usage": {}}

    mock_client = SimpleNamespace(
        start_worker=lambda **kw: {"job_id": job_id, "session_id": "ses-1", "pid": 123},
        wait_result=fake_wait_result,
        job_result=fake_job_result,
        cancel_worker=lambda **kw: None,
    )

    p0, p1, p2, p3, p4, p5 = _patch_env(mock_client)
    with p0, p1, p2, p3, p4, p5:
        res = _call_attempt(
            tmp_path, chunk_id=chunk_id, source_chunk=source_chunk, sig=sig,
            output_path=output_path, progress_path=progress_path,
            active_resume=None, base_draft=base_draft,
        )

    assert res["valid"] is True
    assert output_path.is_file()
    assert "10.1038/s41586-026-11282-0.1" in output_path.read_text(encoding="utf-8")
    assert worker_artifact_paths(output_path)["receipt"].is_file()


def test_resume_existing_completed_artifact_without_receipt_no_start_worker(tmp_path: Path):
    chunk_id, source_chunk, output_path, progress_path, base_draft, valid_patch = _make_chunk(tmp_path)
    job_id = "cli-race-test-2"
    sig = wo._sha256_bytes(b"sig-2")
    prepare_worker_artifact(
        output_path, content=valid_patch, role="translator",
        model_id="free-model", input_signature=sig,
    )
    assert not worker_artifact_paths(output_path)["receipt"].is_file()

    def forbid_start(**kwargs):
        raise AssertionError("start_worker must not be called during resume")

    mock_client = SimpleNamespace(
        start_worker=forbid_start,
        wait_result=lambda **kw: {"job_id": job_id, "state": "completed", "terminal_state": "completed"},
        job_result=lambda **kw: {"job_id": job_id, "state": "completed", "terminal_state": "completed", "usage": {}},
        cancel_worker=lambda **kw: None,
    )

    active_resume = {
        "chunk_id": chunk_id,
        "model_id": "free-model",
        "job_id": job_id,
        "session_id": "ses-2",
        "attempt_input_sha": sig,
    }

    p0, p1, p2, p3, p4, p5 = _patch_env(mock_client)
    with p0, p1, p2, p3, p4, p5:
        res = _call_attempt(
            tmp_path, chunk_id=chunk_id, source_chunk=source_chunk, sig=sig,
            output_path=output_path, progress_path=progress_path,
            active_resume=active_resume, base_draft=base_draft,
        )

    assert res["valid"] is True
    assert worker_artifact_paths(output_path)["receipt"].is_file()


def test_completed_invalid_patch_rejected_no_success_record(tmp_path: Path):
    chunk_id, source_chunk, output_path, progress_path, base_draft, _ = _make_chunk(tmp_path)
    job_id = "cli-race-test-3"
    sig = wo._sha256_bytes(b"sig-3")

    def fake_job_result(**kwargs):
        prepare_worker_artifact(
            output_path, content="Sorry, I cannot translate this.", role="translator",
            model_id="free-model", input_signature=sig,
        )
        return {"job_id": job_id, "state": "completed", "terminal_state": "completed", "usage": {}}

    mock_client = SimpleNamespace(
        start_worker=lambda **kw: {"job_id": job_id, "session_id": "ses-3", "pid": 123},
        wait_result=lambda **kw: {"job_id": job_id, "state": "completed", "terminal_state": "completed"},
        job_result=fake_job_result,
        cancel_worker=lambda **kw: None,
    )

    p0, p1, p2, p3, p4, p5 = _patch_env(mock_client)
    with p0, p1, p2, p3, p4, p5:
        res = _call_attempt(
            tmp_path, chunk_id=chunk_id, source_chunk=source_chunk, sig=sig,
            output_path=output_path, progress_path=progress_path,
            active_resume=None, base_draft=base_draft,
        )

    assert res["valid"] is False
    assert not output_path.is_file()
    assert not worker_artifact_paths(output_path)["receipt"].is_file()


def test_running_no_artifact_stays_outcome_unknown(tmp_path: Path):
    chunk_id, source_chunk, output_path, progress_path, base_draft, _ = _make_chunk(tmp_path)
    job_id = "cli-race-test-4"
    sig = wo._sha256_bytes(b"sig-4")

    mock_client = SimpleNamespace(
        start_worker=lambda **kw: {"job_id": job_id, "session_id": "ses-4", "pid": 123},
        wait_result=lambda **kw: {"job_id": job_id, "state": "outcome_unknown", "terminal_state": "outcome_unknown"},
        job_result=lambda **kw: {"job_id": job_id, "state": "outcome_unknown", "terminal_state": "outcome_unknown"},
        cancel_worker=lambda **kw: None,
    )

    p0, p1, p2, p3, p4, p5 = _patch_env(mock_client)
    with p0, p1, p2, p3, p4, p5:
        with pytest.raises(RuntimeError, match="non-terminal Worker job"):
            _call_attempt(
                tmp_path, chunk_id=chunk_id, source_chunk=source_chunk, sig=sig,
                output_path=output_path, progress_path=progress_path,
                active_resume=None, base_draft=base_draft,
            )

    saved = json.loads(progress_path.read_text(encoding="utf-8"))
    assert saved["chunks"][-1]["state"] == "outcome_unknown"
    assert not output_path.is_file()


def test_cli_running_but_artifact_ready_consumes_without_waiting_exit(tmp_path: Path):
    chunk_id, source_chunk, output_path, progress_path, base_draft, valid_patch = _make_chunk(tmp_path)
    job_id = "cli-race-test-5"
    sig = wo._sha256_bytes(b"sig-5")
    cancel_calls = []

    def fake_wait_result(**kwargs):
        prepare_worker_artifact(
            output_path, content=valid_patch, role="translator",
            model_id="free-model", input_signature=sig,
        )
        return {"job_id": job_id, "state": "running", "terminal_state": "running"}

    mock_client = SimpleNamespace(
        start_worker=lambda **kw: {"job_id": job_id, "session_id": "ses-5", "pid": 123},
        wait_result=fake_wait_result,
        job_result=lambda **kw: {"job_id": job_id, "state": "completed", "terminal_state": "completed", "usage": {}},
        cancel_worker=lambda **kw: cancel_calls.append(kw),
    )

    p0, p1, p2, p3, p4, p5 = _patch_env(mock_client)
    with p0, p1, p2, p3, p4, p5:
        res = _call_attempt(
            tmp_path, chunk_id=chunk_id, source_chunk=source_chunk, sig=sig,
            output_path=output_path, progress_path=progress_path,
            active_resume=None, base_draft=base_draft,
        )

    assert res["valid"] is True
    assert output_path.is_file()
    assert worker_artifact_paths(output_path)["receipt"].is_file()
    assert cancel_calls == []

