"""Automated tests for mandatory PDF vision recovery on numeric translation validation failures."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import pdf_vision_fallback as pvf
from scripts import worker_orchestrator as wo
from scripts.translation_validator import TranslationValidationResult, validate_translation_chunk


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_candidates() -> list[dict[str, Any]]:
    return [
        {
            "model_id": "opencode-go/mock-free-text",
            "free": True,
            "is_free": True,
            "cost_usd": 0.0,
            "estimated_cost_usd": 0.0,
        }
    ]


def _setup_fake_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        wo,
        "load_model_policy",
        lambda *_a, **_kw: {"catalog": {}, "roles": {"translator": {"allow_paid": False}}},
    )
    monkeypatch.setattr(
        wo,
        "load_model_catalog",
        lambda **_kw: SimpleNamespace(
            models=[{"id": "opencode-go/mock-vision", "modalities": {"input": ["image", "text"]}, "free": True}],
            source="mock",
        ),
    )


def _make_fake_pdf(tmp_path: Path) -> Path:
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%fake-pdf-content\n")
    return pdf_path


def _install_vision_success_mock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    visual_source: str,
    visual_zh: str,
    calls: list[dict[str, Any]],
) -> None:
    def _fake_recover(
        *,
        pdf_path: Path,
        sub_id: str,
        sub_text: str,
        out_dir: Path,
        models: list[dict[str, Any]],
        policy: dict[str, Any],
        project_root: Path = ROOT,
        registry_path: Path | None = None,
        max_candidates: int = 4,
        timeout_seconds: int = 120,
        context_brief: str = "",
        failure_out: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append({"sub_id": sub_id, "sub_text": sub_text, "pdf_path": str(pdf_path)})
        pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        ev = {
            "schema_version": 2,
            "sub_id": sub_id,
            "recovery_mode": "PDF_VISION_FALLBACK",
            "pdf_path": str(pdf_path),
            "pdf_sha256": pdf_sha,
            "original_pymupdf_text": sub_text,
            "original_pymupdf_sha256": _sha256(sub_text),
            "visual_source_transcription": visual_source,
            "visual_source_sha256": _sha256(visual_source),
            "visual_translation_zh": visual_zh,
            "visual_translation_sha256": _sha256(visual_zh),
            "completeness_check": {"ok": True, "reason": "OK", "len_ratio": 1.0},
            "region": {"page_number": 3, "filtered_headers": []},
            "page_numbers": [3],
            "used_png": str(out_dir / f"{sub_id}_p03.png"),
            "provider": "opencode-go",
            "model_id": "opencode-go/mock-vision",
            "session_id": "sess-vision-1",
            "called_at": "2026-11-29T03:00:00Z",
            "elapsed_s": 1.2,
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "validator_reason": "PASS",
            "attempts": [{"model_id": "opencode-go/mock-vision", "status": "PASS", "elapsed_s": 1.2}],
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{sub_id}.vision_recovery.json").write_text(
            json.dumps(ev, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return ev

    monkeypatch.setattr(pvf, "recover_subchunk_via_pdf_vision", _fake_recover)


def test_1_guoke_sticky_citation_numeric_mismatch_triggers_vision_without_corruption_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 1: Guoke sticky citation cm−2.20 / water.21 where detect_pdf_extraction_corruption is False."""
    pymupdf_src = (
        "The current density reached 120 mA cm−2.20 during electrocatalysis in pure water.21 "
        "under ambient pressure at 25 °C."
    )
    corrupt_hit, _ = pvf.detect_pdf_extraction_corruption(pymupdf_src)
    assert corrupt_hit is False

    visual_src = (
        "The current density reached 120 mA cm^-2 [20] during electrocatalysis in pure water [21] "
        "under ambient pressure at 25 °C."
    )
    # Deliberately contradict the visual source: the user requested direct acceptance
    # of the visual model's Chinese translation without translation content validation.
    visual_zh = "在25 °C和常压下，纯水[21]中的电催化过程电流密度达到121 mA cm^-2 [20]。"

    pdf_path = _make_fake_pdf(tmp_path)
    out_dir = tmp_path / "translation" / "sections"
    out_dir.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)
    vision_calls: list[dict[str, Any]] = []
    _install_vision_success_mock(monkeypatch, visual_source=visual_src, visual_zh=visual_zh, calls=vision_calls)

    def _fake_attempt(**kwargs: Any) -> dict[str, Any]:
        val = validate_translation_chunk(
            pymupdf_src,
            "在25 °C和常压下，纯水[21]中的电催化过程电流密度达到120 mA cm^-2 [20]。",
        )
        assert val.is_valid is False
        assert val.reason_code == "NUMERIC_MISMATCH"
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-init-1",
            "session_id": "sess-1",
            "remote_state": "completed",
            "remote_error": None,
            "candidate_text": "在25 °C和常压下，纯水[21]中的电催化过程电流密度达到120 mA cm^-2 [20]。",
            "validation": val,
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _fake_attempt)
    monkeypatch.setattr(
        wo,
        "_attempt_deterministic_local_repair",
        lambda *_a, **_kw: pytest.fail("numeric mismatch must enter PDF vision before deterministic repair"),
    )

    translated, records = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=pymupdf_src,
        output_dir=out_dir,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        pdf_path=pdf_path,
    )

    assert len(vision_calls) == 1
    # The visual translation is accepted verbatim even though 121 contradicts 120.
    assert "121 mA cm^-2 [20]" in translated
    rec = records[0]
    assert rec["recovery_mode"] == "PDF_VISION_FALLBACK"
    assert rec["validation_source_mode"] == "chunk_vision_recovery"
    assert rec["visual_source_sha256"] == _sha256(visual_src)
    assert rec["pdf_sha256"] == hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    assert rec["page_numbers"] == [3]
    ev_path = Path(rec["vision_evidence_path"])
    assert ev_path.is_file()
    ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev_data["original_validation_failure"]["reason_code"] == "NUMERIC_MISMATCH"
    assert ev_data["post_recovery_validation"]["is_valid"] is None
    assert ev_data["post_recovery_validation"]["reason_code"] == "SKIPPED_BY_USER_REQUEST"
    assert ev_data["vision_translation_unvalidated"] is True
    assert rec["vision_translation_unvalidated"] is True
    assert rec["post_recovery_validation"]["reason_code"] == "SKIPPED_BY_USER_REQUEST"


def test_2_repair_and_subchunk_paths_trigger_mandatory_vision_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 2: Both repair-phase numeric mismatch and sub-chunk numeric mismatch trigger vision recovery."""
    # Subtest 2A: Repair path triggers vision recovery when initial failed non-numeric and repair fails numeric
    pymupdf_src = "The Faradaic efficiency reached 95% at 1.5 V with 10 mg catalyst."
    visual_src = "The Faradaic efficiency reached 95% at 1.5 V with 10 mg catalyst."
    visual_zh = "在1.5 V电压和10 mg催化剂条件下，法拉第效率达到95%。"

    pdf_path = _make_fake_pdf(tmp_path)
    out_dir_rep = tmp_path / "repair_run" / "translation" / "sections"
    out_dir_rep.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)
    vision_calls_rep: list[dict[str, Any]] = []
    _install_vision_success_mock(monkeypatch, visual_source=visual_src, visual_zh=visual_zh, calls=vision_calls_rep)

    def _fake_attempt_repair_trigger(**kwargs: Any) -> dict[str, Any]:
        kind = kwargs.get("attempt_kind")
        if kind == "initial":
            return {
                "valid": False,
                "model_id": "opencode-go/mock-free-text",
                "job_id": "job-init",
                "session_id": "sess-init",
                "remote_state": "completed",
                "remote_error": None,
                "candidate_text": "部分译文...",
                "validation": TranslationValidationResult(
                    is_valid=False, reason_code="TRUNCATED_OUTPUT", summary="truncated"
                ),
                "usage": {},
            }
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-rep",
            "session_id": "sess-rep",
            "remote_state": "completed",
            "remote_error": None,
            "candidate_text": "法拉第效率达到98%。",
            "validation": TranslationValidationResult(
                is_valid=False,
                reason_code="PERCENTAGE_MISMATCH",
                summary="percentage mismatch",
                percentage_mismatches={"missing": ["95%"], "extra": ["98%"]},
            ),
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _fake_attempt_repair_trigger)
    monkeypatch.setattr(wo, "_decide_translation_recovery_action", lambda **_kw: "TARGETED_PATCH_REPAIR")

    translated_rep, records_rep = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=pymupdf_src,
        output_dir=out_dir_rep,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        pdf_path=pdf_path,
    )
    assert len(vision_calls_rep) == 1
    assert "95%" in translated_rep
    assert records_rep[0]["recovery_mode"] == "PDF_VISION_FALLBACK"

    # Subtest 2B: Sub-chunk path in _recover_chunk_fine_grained triggers vision recovery on numeric failure
    sub_dir_root = tmp_path / "sub_run" / "translation" / "sections"
    diag_root = sub_dir_root.parent / "diagnostics"
    sub_dir_root.mkdir(parents=True)
    _make_fake_pdf(tmp_path / "sub_run")
    para1 = "Paragraph one explains synthesis at 300 K for 2 h. " * 25
    para2 = "Paragraph two reports 120 mA cm−2.20 in water.21 at 25 °C. " * 25
    long_chunk = para1.strip() + "\n\n" + para2.strip()

    vision_calls_sub: list[dict[str, Any]] = []
    _install_vision_success_mock(
        monkeypatch,
        visual_source="Paragraph reported 120 mA cm^-2 [20] in water [21] at 25 °C.",
        visual_zh="该段报道在25 °C纯水[21]中电流密度为120 mA cm^-2 [20]。",
        calls=vision_calls_sub,
    )

    def _fake_sub_attempt(**kwargs: Any) -> dict[str, Any]:
        cid = str(kwargs.get("chunk_id") or "")
        out_p = Path(kwargs["output_path"])
        if cid.endswith("_01_" + _sha256(para1.strip())[:8]) or "sub_01" in cid:
            zh = "第一段描述在300 K下合成2小时。"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(zh, encoding="utf-8")
            return {
                "valid": True,
                "model_id": "opencode-go/mock-free-text",
                "job_id": "job-sub1",
                "session_id": "sess-sub1",
                "remote_state": "completed",
                "candidate_text": zh,
                "validation": TranslationValidationResult(is_valid=True, reason_code="PASS", summary="ok"),
                "usage": {},
            }
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-sub2",
            "session_id": "sess-sub2",
            "remote_state": "completed",
            "candidate_text": "该段报道在25 °C纯水[21]中电流密度为120 mA cm^-2 [20]。",
            "validation": TranslationValidationResult(
                is_valid=False,
                reason_code="NUMERIC_MISMATCH",
                summary="sticky citation numeric mismatch",
                missing_numbers={"2.2": 1},
            ),
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _fake_sub_attempt)
    monkeypatch.setattr(
        wo,
        "validate_translation_chunk",
        lambda src, zh, **_kw: TranslationValidationResult(is_valid=True, reason_code="PASS", summary="ok")
        if ("cm^-2 [20]" in src or "300 K" in src and "Paragraph two" not in src)
        else TranslationValidationResult(is_valid=False, reason_code="NUMERIC_MISMATCH", summary="mismatch"),
    )

    monkeypatch.setattr(
        wo,
        "_attempt_deterministic_local_repair",
        lambda *_a, **_kw: pytest.fail("subchunk numeric mismatch must enter PDF vision before deterministic repair"),
    )

    rec_sub = wo._recover_chunk_fine_grained(
        project_root=tmp_path,
        asset_name="body",
        chunk_id="body_0002_test",
        source_chunk=long_chunk,
        input_sha=_sha256(long_chunk),
        output_path=sub_dir_root / "body_0002_test.zh.md",
        diagnostics_root=diag_root,
        ordered_candidates=_make_candidates(),
        slot_scope="test",
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        attempt_history=[],
        repair_count=0,
    )
    assert rec_sub is not None
    assert rec_sub["validation_source_mode"] == "subchunk_vision_composite"
    assert len(vision_calls_sub) == 1


@pytest.mark.parametrize(
    "reason_code",
    [
        "NUMERIC_MISMATCH",
        "PERCENTAGE_MISMATCH",
        "SCIENTIFIC_NOTATION_MISMATCH",
        "UNIT_MISMATCH",
    ],
)
def test_3_all_numeric_error_codes_trigger_vision_recovery(
    reason_code: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 3: NUMERIC_MISMATCH, PERCENTAGE_MISMATCH, SCIENTIFIC_NOTATION_MISMATCH, UNIT_MISMATCH all trigger."""
    src = "The yield was 85% at 1.2e-3 mol/L and 50 mV."
    vis_zh = "产率为85%，浓度为1.2×10^-3 mol/L，电位为50 mV。"
    pdf_path = _make_fake_pdf(tmp_path)
    out_dir = tmp_path / reason_code / "translation" / "sections"
    out_dir.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)
    vision_calls: list[dict[str, Any]] = []
    _install_vision_success_mock(monkeypatch, visual_source=src, visual_zh=vis_zh, calls=vision_calls)

    def _fake_attempt(**kwargs: Any) -> dict[str, Any]:
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": f"job-{reason_code}",
            "session_id": "sess-1",
            "remote_state": "completed",
            "candidate_text": "产率为80%。",
            "validation": TranslationValidationResult(
                is_valid=False,
                reason_code=reason_code,
                summary=f"simulated {reason_code}",
            ),
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _fake_attempt)

    _, records = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=src,
        output_dir=out_dir,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        pdf_path=pdf_path,
    )
    assert len(vision_calls) == 1
    assert records[0]["recovery_mode"] == "PDF_VISION_FALLBACK"
    assert records[0]["original_validation_failure"]["reason_code"] == reason_code


def test_4_visual_source_used_for_validation_and_provenance_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 4: Subsequent validation and provenance gate use corrected visual source, not broken PyMuPDF source."""
    broken_src = "Density was 120 mA cm−2.20."
    fixed_src = "Density was 120 mA cm^-2 [20]."
    vis_zh = "电流密度为120 mA cm^-2 [20]。"

    pdf_path = _make_fake_pdf(tmp_path)
    out_dir = tmp_path / "translation" / "sections"
    out_dir.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)
    _install_vision_success_mock(monkeypatch, visual_source=fixed_src, visual_zh=vis_zh, calls=[])

    val_calls: list[tuple[str, str]] = []
    orig_val = wo.validate_translation_chunk

    def _spy_val(src_t: str, zh_t: str, **kw: Any) -> Any:
        val_calls.append((src_t, zh_t))
        return orig_val(src_t, zh_t, **kw)

    monkeypatch.setattr(wo, "validate_translation_chunk", _spy_val)
    monkeypatch.setattr(
        wo,
        "_execute_translation_attempt",
        lambda **_kw: {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-1",
            "session_id": "sess-1",
            "remote_state": "completed",
            "candidate_text": vis_zh,
            "validation": orig_val(broken_src, vis_zh),
            "usage": {},
        },
    )

    _, records = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=broken_src,
        output_dir=out_dir,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        pdf_path=pdf_path,
    )
    # PR #14/#58: the visual translation is never sent through the strict content validator.
    assert not any(src_t == fixed_src and zh_t == vis_zh for src_t, zh_t in val_calls)
    val_src_file = out_dir.parent / "diagnostics" / records[0]["chunk_id"] / "validation_source.md"
    assert val_src_file.is_file()
    assert val_src_file.read_text(encoding="utf-8").strip() == fixed_src
    assert records[0]["validation_source_sha256"] == _sha256(fixed_src)
    assert records[0]["validation_source_sha256"] != _sha256(broken_src)


def test_5_incomplete_or_failing_vision_never_passes_and_persists_source_recovery_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 5: Incomplete vision transcription or post-recovery validation failure raises SourceRecoveryRequiredError."""
    src = "Current density reached 120 mA cm−2.20."
    pdf_path = _make_fake_pdf(tmp_path)
    out_dir = tmp_path / "translation" / "sections"
    out_dir.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)

    def _failing_recover(**kwargs: Any) -> None:
        if isinstance(kwargs.get("failure_out"), dict):
            kwargs["failure_out"].update({
                "reason": "VALIDATOR_NUMERIC_MISMATCH",
                "pdf_path": str(pdf_path),
                "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                "page_numbers": [3],
                "attempts": [{"model_id": "opencode-go/mock-vision", "status": "VALIDATOR_NUMERIC_MISMATCH"}],
            })
        return None

    monkeypatch.setattr(pvf, "recover_subchunk_via_pdf_vision", _failing_recover)
    monkeypatch.setattr(
        wo,
        "_execute_translation_attempt",
        lambda **_kw: {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-1",
            "session_id": "sess-1",
            "remote_state": "completed",
            "candidate_text": "电流密度为999。",
            "validation": TranslationValidationResult(
                is_valid=False, reason_code="NUMERIC_MISMATCH", summary="mismatch"
            ),
            "usage": {},
        },
    )

    with pytest.raises(wo.SourceRecoveryRequiredError) as exc_info:
        wo._translate_text_asset(
            project_root=tmp_path,
            asset_name="body",
            source_text=src,
            output_dir=out_dir,
            model_candidates=_make_candidates(),
            catalog_source="mock",
            allow_over_limit=False,
            timeout_seconds=60,
            pdf_path=pdf_path,
        )
    assert exc_info.value.status == "SOURCE_RECOVERY_REQUIRED"
    progress = json.loads((out_dir / "chunks_manifest.json").read_text(encoding="utf-8"))
    assert progress["chunks"][0]["state"] == "SOURCE_RECOVERY_REQUIRED"
    srr_path = Path(progress["chunks"][0]["source_recovery_required_path"])
    assert srr_path.is_file()
    assert json.loads(srr_path.read_text(encoding="utf-8"))["status"] == "SOURCE_RECOVERY_REQUIRED"


def test_6_missing_pdf_fails_closed_with_structured_source_recovery_required_in_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 6: Missing PDF or unavailable vision does not crash unhandled; persists SOURCE_RECOVERY_REQUIRED."""
    paper_dir = tmp_path / "data" / "literature_cache" / "demo_paper"
    extracted_dir = paper_dir / "extracted"
    extracted_dir.mkdir(parents=True)
    # Intentionally do NOT create paper_dir / "paper.pdf"
    bundle_path = extracted_dir / "full_paper_bundle.json"
    source_path = extracted_dir / "full_text_extracted.md"
    source_text = "Current density reached 120 mA cm−2.20."
    source_path.write_text(source_text, encoding="utf-8")
    bundle_path.write_text(
        json.dumps(
            {
                "doi": "10.1021/demo.001",
                "title": "Demo Paper",
                "full_text_path": str(source_path),
                "figures": [],
            }
        ),
        encoding="utf-8",
    )

    _setup_fake_catalog(monkeypatch)
    monkeypatch.setattr(wo, "HAS_OPENCODE", True)
    monkeypatch.setattr(
        wo,
        "_adjudicate_and_filter_pdf_tail_pollution",
        lambda *, source_text, **_kw: (source_text, {}),
    )
    monkeypatch.setattr(
        wo,
        "_execute_translation_attempt",
        lambda **_kw: {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-1",
            "session_id": "sess-1",
            "remote_state": "completed",
            "candidate_text": "电流密度为999。",
            "validation": TranslationValidationResult(
                is_valid=False, reason_code="NUMERIC_MISMATCH", summary="mismatch"
            ),
            "usage": {},
        },
    )

    res = wo.run_full_translation_worker(
        project_root=str(tmp_path),
        paper_bundle_path=bundle_path,
        translator_candidates=_make_candidates(),
        reviewer_candidates=_make_candidates(),
        catalog_source="mock",
    )
    assert res["success"] is False
    assert res["status"] == "SOURCE_RECOVERY_REQUIRED"
    manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["status"] == "SOURCE_RECOVERY_REQUIRED"
    assert manifest["complete"] is False
    assert manifest["review_status"] == "BLOCKED"
    assert manifest["source_recovery_required"]["chunk_vision_failure"]["reason"] == "PDF_MISSING"


def test_7_resume_reuses_vision_recovered_chunk_against_visual_source_without_model_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario 7: Resume validates cached translation against visual_source_transcription, with 0 model/vision calls."""
    broken_src = "Current density reached 120 mA cm−2.20."
    fixed_src = "Current density reached 120 mA cm^-2 [20]."
    vis_zh = "电流密度达到120 mA cm^-2 [20]。"

    pdf_path = _make_fake_pdf(tmp_path)
    out_dir = tmp_path / "translation" / "sections"
    out_dir.mkdir(parents=True)
    _setup_fake_catalog(monkeypatch)
    vision_calls: list[dict[str, Any]] = []
    _install_vision_success_mock(monkeypatch, visual_source=fixed_src, visual_zh=vis_zh, calls=vision_calls)

    worker_calls = 0

    def _first_run_attempt(**kwargs: Any) -> dict[str, Any]:
        nonlocal worker_calls
        worker_calls += 1
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-1",
            "session_id": "sess-1",
            "remote_state": "completed",
            "candidate_text": vis_zh,
            "validation": validate_translation_chunk(broken_src, vis_zh),
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _first_run_attempt)
    _, records_1 = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=broken_src,
        output_dir=out_dir,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        pdf_path=pdf_path,
    )
    assert worker_calls >= 1
    assert len(vision_calls) == 1

    # Second run (resume): forbid any text worker or vision call!
    def _no_call(**_kw: Any) -> Any:
        raise AssertionError("Model/vision call must not happen on verified vision-recovered resume")

    monkeypatch.setattr(wo, "_execute_translation_attempt", _no_call)
    monkeypatch.setattr(pvf, "recover_subchunk_via_pdf_vision", _no_call)

    translated_2, records_2 = wo._translate_text_asset(
        project_root=tmp_path,
        asset_name="body",
        source_text=broken_src,
        output_dir=out_dir,
        model_candidates=_make_candidates(),
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        previous_records=records_1,
        pdf_path=pdf_path,
    )
    assert "120 mA cm^-2 [20]" in translated_2
    assert records_2[0]["output_sha256"] == records_1[0]["output_sha256"]


def test_8_strict_numeric_validator_rules_remain_intact() -> None:
    """Scenario 8: Strict validator still blocks numeric, percentage, scientific-notation, and unit mismatches."""
    assert validate_translation_chunk("Density is 120 mA.", "密度为125 mA。").reason_code == "NUMERIC_MISMATCH"
    assert validate_translation_chunk("Yield is 95%.", "产率为85%。").reason_code == "PERCENTAGE_MISMATCH"
    assert (
        validate_translation_chunk("Rate is 1.2 × 10^-3 s^-1.", "速率为2.5 × 10^-3 s^-1。").reason_code
        == "SCIENTIFIC_NOTATION_MISMATCH"
    )
    assert validate_translation_chunk("Loading is 5 mg.", "负载量为5 g。").reason_code == "UNIT_MISMATCH"


def test_9_numeric_pending_chunk_does_not_prevent_later_chunk_processing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unresolved numeric recovery is checkpointed, then sibling chunks continue before the asset is held."""
    first = "The first paragraph reports 120 mA cm−2.20."
    second = "The second paragraph reports 222 nm."
    pdf_path = _make_fake_pdf(tmp_path)
    output_dir = tmp_path / "translation" / "sections"
    output_dir.mkdir(parents=True)
    chunks_called: list[str] = []
    first_chunk_models: list[str] = []

    monkeypatch.setattr(wo, "_split_translation_chunks", lambda *_a, **_kw: [first, second])

    def _vision_failure(**kwargs: Any) -> tuple[None, None, None]:
        kwargs["failure_out"].update({
            "reason": "VISION_MODELS_FAILED",
            "pdf_path": str(pdf_path),
            "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
            "page_numbers": [1],
            "attempts": [],
        })
        return None, None, None

    monkeypatch.setattr(wo, "_attempt_chunk_pdf_vision_recovery", _vision_failure)

    def _attempt(**kwargs: Any) -> dict[str, Any]:
        source = kwargs["source_chunk"]
        chunks_called.append(source)
        if source == first:
            first_chunk_models.append(kwargs["candidate"]["model_id"])
        if source == first and kwargs["candidate"]["model_id"] == "mock-free-1":
            return {
                "valid": False,
                "model_id": kwargs["candidate"]["model_id"],
                "job_id": "job-numeric-" + kwargs["candidate"]["model_id"],
                "session_id": "sess-numeric",
                "remote_state": "completed",
                "candidate_text": "第一段电流密度为125 mA cm^-2。",
                "validation": TranslationValidationResult(
                    is_valid=False,
                    reason_code="NUMERIC_MISMATCH",
                    summary="numeric mismatch",
                    missing_numbers={"120": 1},
                    extra_numbers={"125": 1},
                ),
                "usage": {},
            }
        out_path = Path(kwargs["output_path"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        text = "第二段参数为222 nm。"
        out_path.write_text(text + "\n", encoding="utf-8")
        return {
            "valid": True,
            "model_id": kwargs["candidate"]["model_id"],
            "job_id": "job-second",
            "session_id": "sess-second",
            "remote_state": "completed",
            "candidate_text": text,
            "validation": TranslationValidationResult(is_valid=True, reason_code="PASS", summary="ok"),
            "record": {
                "chunk_id": kwargs["chunk_id"],
                "input_sha256": kwargs["source_input_sha"],
                "output_path": str(out_path),
                "output_sha256": hashlib.sha256(out_path.read_bytes()).hexdigest(),
                "model_id": kwargs["candidate"]["model_id"],
                "state": "complete",
                "remote_job_state": "completed",
            },
            "usage": {},
        }

    monkeypatch.setattr(wo, "_execute_translation_attempt", _attempt)
    candidates = [
        {"model_id": "mock-free-1"},
        {"model_id": "mock-free-2"},
    ]

    with pytest.raises(wo.SourceRecoveryRequiredError) as exc_info:
        wo._translate_text_asset(
            project_root=tmp_path,
            asset_name="body",
            source_text=first + "\n\n" + second,
            output_dir=output_dir,
            model_candidates=candidates,
            catalog_source="mock",
            allow_over_limit=False,
            timeout_seconds=60,
            pdf_path=pdf_path,
        )

    assert second in chunks_called
    assert first in chunks_called
    assert first_chunk_models == ["mock-free-1"]
    assert exc_info.value.details["status"] == "SOURCE_RECOVERY_REQUIRED"
    assert len(exc_info.value.details["pending_chunks"]) == 1
    progress = json.loads((output_dir / "chunks_manifest.json").read_text(encoding="utf-8"))
    assert progress["chunks"][0]["state"] == "SOURCE_RECOVERY_REQUIRED"
    assert progress["chunks"][1]["state"] == "complete"


def test_10_chunk_vision_resume_rejects_evidence_from_a_different_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching extracted text is not enough: the exact PDF and output hashes must also match."""
    original_source = "The current density reached 120 mA cm−2.20."
    visual_source = "The current density reached 120 mA cm^-2 [20]."
    visual_zh = "电流密度达到120 mA cm^-2 [20]。"
    pdf_path = _make_fake_pdf(tmp_path)
    output_path = tmp_path / "chunk.zh.md"
    output_path.write_text(visual_zh + "\n", encoding="utf-8")
    output_sha = hashlib.sha256(output_path.read_bytes()).hexdigest()
    evidence_path = tmp_path / "chunk.vision_recovery.json"
    evidence = {
        "original_pymupdf_sha256": _sha256(original_source),
        "visual_source_transcription": visual_source,
        "visual_source_sha256": _sha256(visual_source),
        "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        "final_translation_sha256": output_sha,
        "region": {"filtered_headers": []},
    }
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    evidence_sha = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    monkeypatch.setattr(pvf, "verify_vision_transcription_completeness", lambda *_a, **_kw: (True, {}))

    record = {
        "input_sha256": _sha256(original_source),
        "recovery_mode": "PDF_VISION_FALLBACK",
        "vision_evidence_path": str(evidence_path),
        "vision_evidence_sha256": evidence_sha,
        "visual_source_sha256": _sha256(visual_source),
        "output_sha256": output_sha,
    }
    good = wo._resolve_chunk_validation_source(
        source_chunk=original_source,
        input_sha=_sha256(original_source),
        old_record=record,
        chunk_diag_dir=tmp_path,
        chunk_id="chunk",
        pdf_path=pdf_path,
    )
    assert good["usable"] is True
    assert good["source_text"] == visual_source

    pdf_path.write_bytes(b"%PDF changed after the vision evidence was recorded")
    stale = wo._resolve_chunk_validation_source(
        source_chunk=original_source,
        input_sha=_sha256(original_source),
        old_record=record,
        chunk_diag_dir=tmp_path,
        chunk_id="chunk",
        pdf_path=pdf_path,
    )
    assert stale["usable"] is False
    assert stale["reason"] == "CHUNK_VISION_PDF_SHA_MISMATCH"


def test_11_vision_policy_or_catalog_failure_is_persisted_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = _make_fake_pdf(tmp_path)
    monkeypatch.setattr(wo, "load_model_policy", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("catalog config failed")))
    failure: dict[str, Any] = {}
    rec, zh, src = wo._attempt_chunk_pdf_vision_recovery(
        project_root=tmp_path,
        pdf_path=pdf_path,
        target_id="chunk",
        source_text="Current density was 120 mA cm−2.20.",
        input_sha=_sha256("Current density was 120 mA cm−2.20."),
        out_path=tmp_path / "chunk.zh.md",
        evidence_dir=tmp_path / "vision",
        failure_out=failure,
    )
    assert (rec, zh, src) == (None, None, None)
    assert failure["reason"] == "VISION_SETUP_FAILED:RuntimeError"

def test_12_parent_numeric_failure_cannot_fall_back_to_text_only_subchunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed parent vision attempt must force every fine-grained child through PDF vision."""
    para1 = "Paragraph one reports 300 K for 2 h. " * 25
    para2 = "Paragraph two reports 120 mA cm−2 at 25 °C. " * 25
    long_chunk = para1.strip() + "\\n\\n" + para2.strip()
    pdf_path = _make_fake_pdf(tmp_path)
    output_path = tmp_path / "translation" / "sections" / "body_0001.zh.md"
    output_path.parent.mkdir(parents=True)
    diagnostics_root = output_path.parent.parent / "diagnostics"
    chunk_id = "body_0001_parent_numeric"
    sub_chunks = wo._split_chunk_semantically(long_chunk, max_chars=1800)
    assert len(sub_chunks) > 1
    first_sub = sub_chunks[0]
    first_sub_sha = _sha256(first_sub)
    first_sub_id = f"{chunk_id}__sub_01_{first_sub_sha[:8]}"
    first_sub_path = diagnostics_root / chunk_id / "subchunks" / f"{first_sub_id}.zh.md"
    first_sub_path.parent.mkdir(parents=True, exist_ok=True)
    first_sub_path.write_text("cached text-only translation", encoding="utf-8")
    cached_record = {
        "sub_id": first_sub_id,
        "state": "complete",
        "input_sha256": first_sub_sha,
        "output_path": str(first_sub_path),
        "output_sha256": hashlib.sha256(first_sub_path.read_bytes()).hexdigest(),
    }
    (diagnostics_root / chunk_id / "subchunks_progress.json").write_text(
        json.dumps({"subchunks": [cached_record]}), encoding="utf-8"
    )
    monkeypatch.setattr(
        wo,
        "validate_translation_chunk",
        lambda *_a, **_kw: TranslationValidationResult(is_valid=True, reason_code="PASS", summary="cached pass"),
    )
    vision_calls: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    parent_failure = TranslationValidationResult(
        is_valid=False,
        reason_code="NUMERIC_MISMATCH",
        summary="parent chunk numeric mismatch",
        missing_numbers={"120": 1},
    )

    def _vision_failure(**kwargs: Any) -> tuple[None, None, None]:
        vision_calls.append(kwargs)
        kwargs["failure_out"].update(
            {
                "reason": "VISION_MODELS_FAILED",
                "pdf_path": str(pdf_path),
                "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                "page_numbers": [1],
                "attempts": [],
            }
        )
        return None, None, None

    monkeypatch.setattr(wo, "_attempt_chunk_pdf_vision_recovery", _vision_failure)

    def _text_must_not_run(**_kwargs: Any) -> dict[str, Any]:
        pytest.fail("parent numeric failure must not be cleared by text-only subchunk translation")

    monkeypatch.setattr(wo, "_execute_translation_attempt", _text_must_not_run)

    recovered = wo._recover_chunk_fine_grained(
        project_root=tmp_path,
        asset_name="body",
        chunk_id=chunk_id,
        source_chunk=long_chunk,
        input_sha=_sha256(long_chunk),
        output_path=output_path,
        diagnostics_root=diagnostics_root,
        ordered_candidates=_make_candidates(),
        slot_scope="test",
        catalog_source="mock",
        allow_over_limit=False,
        timeout_seconds=60,
        attempt_history=[],
        repair_count=0,
        force_pdf_vision=True,
        force_vision_validation=parent_failure,
        source_recovery_required_out=pending,
    )

    assert recovered is None
    assert len(vision_calls) == 1
    assert len(pending) == 1
    assert pending[0]["status"] == "SOURCE_RECOVERY_REQUIRED"
    sub_progress = diagnostics_root / "body_0001_parent_numeric" / "subchunks_progress.json"
    progress = json.loads(sub_progress.read_text(encoding="utf-8"))
    assert progress["subchunks"][0]["state"] == "SOURCE_RECOVERY_REQUIRED"

def test_13_parent_numeric_failure_propagates_forced_vision_to_subchunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production chunk pipeline must propagate parent numeric failure into forced subchunk vision."""
    para1 = "Paragraph one reports 300 K for 2 h. " * 25
    para2 = "Paragraph two reports 120 mA cm−2 at 25 °C. " * 25
    long_chunk = para1.strip() + "\\n\\n" + para2.strip()
    pdf_path = _make_fake_pdf(tmp_path)
    output_dir = tmp_path / "translation" / "sections"
    output_dir.mkdir(parents=True)
    attempted_sources: list[str] = []
    vision_targets: list[str] = []

    monkeypatch.setattr(wo, "_split_translation_chunks", lambda *_a, **_kw: [long_chunk])

    def _parent_numeric_failure(**kwargs: Any) -> dict[str, Any]:
        source = str(kwargs["source_chunk"])
        attempted_sources.append(source)
        if source != long_chunk:
            pytest.fail("text translation must not run on a child after parent numeric mismatch")
        return {
            "valid": False,
            "model_id": "opencode-go/mock-free-text",
            "job_id": "job-parent-numeric",
            "session_id": "sess-parent-numeric",
            "remote_state": "completed",
            "remote_error": None,
            "candidate_text": "数字不匹配的译文",
            "validation": TranslationValidationResult(
                is_valid=False,
                reason_code="NUMERIC_MISMATCH",
                summary="parent numeric mismatch",
                missing_numbers={"120": 1},
                extra_numbers={"125": 1},
            ),
            "usage": {},
        }

    def _vision_failure(**kwargs: Any) -> tuple[None, None, None]:
        vision_targets.append(str(kwargs["target_id"]))
        kwargs["failure_out"].update(
            {
                "reason": "VISION_MODELS_FAILED",
                "pdf_path": str(pdf_path),
                "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                "page_numbers": [1],
                "attempts": [],
            }
        )
        return None, None, None

    monkeypatch.setattr(wo, "_execute_translation_attempt", _parent_numeric_failure)
    monkeypatch.setattr(wo, "_attempt_chunk_pdf_vision_recovery", _vision_failure)

    with pytest.raises(wo.SourceRecoveryRequiredError) as exc_info:
        wo._translate_text_asset(
            project_root=tmp_path,
            asset_name="body",
            source_text=long_chunk,
            output_dir=output_dir,
            model_candidates=_make_candidates(),
            catalog_source="mock",
            allow_over_limit=False,
            timeout_seconds=60,
            pdf_path=pdf_path,
        )

    assert attempted_sources == [long_chunk]
    assert len(vision_targets) == 2
    assert vision_targets[1].startswith(vision_targets[0] + "__sub_")
    assert exc_info.value.status == "SOURCE_RECOVERY_REQUIRED"
    manifest = json.loads((output_dir / "chunks_manifest.json").read_text(encoding="utf-8"))
    assert manifest["chunks"][0]["state"] == "SOURCE_RECOVERY_REQUIRED"


# ---------------------------------------------------------------------------
# PR #14 / PR #58 policy regression: the strict validator still governs ordinary
# text-model translations; only visual-model output bypasses content validation.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# PR #14 / PR #58 policy regression: the strict validator still governs ordinary
# text-model translations; only visual-model output bypasses content validation.
# ---------------------------------------------------------------------------


def test_8_strict_numeric_validator_rules_remain_intact_for_ordinary_text() -> None:
    """Scenario 8: strict validation still blocks numeric, percentage, scientific-notation
    and unit mismatches for ordinary (non-visual) translations."""
    assert validate_translation_chunk("Density is 120 mA.", "密度为125 mA。").reason_code == "NUMERIC_MISMATCH"
    assert validate_translation_chunk("Yield is 95%.", "产率为85%。").reason_code == "PERCENTAGE_MISMATCH"
    assert (
        validate_translation_chunk(
            "Rate is 1.2 × 10^-3 s^-1.",
            "速率为2.5 × 10^-3 s^-1。",
        ).reason_code
        == "SCIENTIFIC_NOTATION_MISMATCH"
    )
    assert validate_translation_chunk("Loading is 5 mg.", "负载量为5 g。").reason_code == "UNIT_MISMATCH"
