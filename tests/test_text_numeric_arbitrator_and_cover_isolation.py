from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import text_numeric_arbitrator, translation_validator, worker_orchestrator
from scripts.literature_typesetter import (
    _match_uploaded_file_item,
    validate_uploaded_assets_isolation,
)


def test_parse_arbitration_response_structured():
    raw = """
<<<ARBITRATION_DECISION>>>
{"decisions": [{"item": "300 K vs 30 K", "choice": "source", "final_value": "300 K", "reason": "译文漏写0"}]}
<<<END_ARBITRATION_DECISION>>>
<<<ARBITRATED_SENTENCE_ZH>>>
该催化剂在 300 K 下表现出 95.2% 的法拉第效率。
<<<END_ARBITRATED_SENTENCE_ZH>>>
"""
    sent, decisions, _ = text_numeric_arbitrator.parse_arbitration_response(raw)
    assert sent == "该催化剂在 300 K 下表现出 95.2% 的法拉第效率。"
    assert len(decisions) == 1
    assert decisions[0]["choice"] == "source"
    assert decisions[0]["final_value"] == "300 K"


def test_arbitrate_numeric_mismatch_failover_without_vision(tmp_path: Path):
    calls: list[str] = []

    def fake_invoker(*, model_id: str, prompt: str, **kwargs):
        calls.append(model_id)
        assert "300 K" in prompt
        assert "30 K" in prompt
        if model_id == "prov/model-a":
            return {"model_id": model_id, "provider": "prov", "timeout_hit": True, "elapsed_s": 5.0}
        return {
            "model_id": model_id,
            "provider": "prov",
            "timeout_hit": False,
            "elapsed_s": 1.2,
            "session_id": "sess-1",
            "usage": {"input": 100, "output": 40},
            "assistant_text": (
                "<<<ARBITRATION_DECISION>>>\n"
                '{"decisions": [{"item": "temperature", "choice": "source", "final_value": "300 K", "reason": "typo"}]}\n'
                "<<<END_ARBITRATION_DECISION>>>\n"
                "<<<ARBITRATED_SENTENCE_ZH>>>\n"
                "该反应在 300 K 下稳定进行。\n"
                "<<<END_ARBITRATED_SENTENCE_ZH>>>"
            ),
        }

    ev = text_numeric_arbitrator.arbitrate_numeric_mismatch_via_text_model(
        target_id="chunk_01",
        source_text="The reaction runs stably at 300 K.",
        candidate_translation="该反应在 30 K 下稳定进行。",
        out_dir=tmp_path / "diag",
        project_root=tmp_path,
        validation_failure={"reason_code": "NUMERIC_MISMATCH", "summary": "300 K vs 30 K"},
        model_invoker=fake_invoker,
        candidate_models=[{"model_id": "prov/model-a"}, {"model_id": "prov/model-b"}],
    )
    assert calls == ["prov/model-a", "prov/model-b"]
    assert ev is not None
    assert ev["recovery_mode"] == "TEXT_NUMERIC_ARBITRATION"
    assert ev["vision_disabled"] is True
    assert ev["arbitrated_sentence_zh"] == "该反应在 300 K 下稳定进行。"
    assert (tmp_path / "diag" / "chunk_01.text_arbitration.json").is_file()


def test_worker_orchestrator_uses_text_arbitration_and_splices_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source_text = "First sentence is fine. The yield reached 98.5% at 450 K. Third sentence is fine."
    candidate_zh = "第一句没有问题。产率在 45 K 下达到 98.5%。第三句没有问题。"
    val = SimpleNamespace(
        is_valid=False,
        reason_code="NUMERIC_MISMATCH",
        summary="450 K vs 45 K",
        mismatch_locations=[
            {"side": "source", "paragraph_index": 0, "char_start": source_text.index("450")},
            {"side": "translation", "paragraph_index": 0, "char_start": candidate_zh.index("45")},
        ],
    )

    def fake_arbitrate(**kwargs):
        assert kwargs["scope"] is not None
        assert "450 K" in kwargs["scope"]["source_target_text"]
        assert "45 K" in kwargs["scope"]["translation_target_text"]
        return {
            "schema_version": 3,
            "sub_id": kwargs["target_id"],
            "recovery_mode": "TEXT_NUMERIC_ARBITRATION",
            "vision_disabled": True,
            "source_target_text": kwargs["scope"]["source_target_text"],
            "arbitrated_sentence_zh": "产率在 450 K 下达到 98.5%。",
            "arbitration_decisions": [
                {"item": "450 K vs 45 K", "choice": "source", "final_value": "450 K", "reason": "译文漏0"}
            ],
            "model_id": "opencode/free-text-model",
            "provider": "opencode",
            "called_at": "2026-12-03T06:00:00Z",
            "attempts": [{"model_id": "opencode/free-text-model", "status": "ARBITRATED_ACCEPTED"}],
        }

    monkeypatch.setattr(translation_validator, "NUMERIC_VALIDATION_ENABLED", True)
    monkeypatch.setattr(
        text_numeric_arbitrator,
        "arbitrate_numeric_mismatch_via_text_model",
        fake_arbitrate,
    )

    out_path = tmp_path / "chunk_01.zh.md"
    rec, final_zh, _ = worker_orchestrator._attempt_chunk_pdf_vision_recovery(
        project_root=tmp_path,
        pdf_path=tmp_path / "nonexistent.pdf",
        target_id="chunk_01",
        source_text=source_text,
        input_sha="deadbeef",
        out_path=out_path,
        evidence_dir=tmp_path / "diag",
        original_validation=val,
        candidate_translation=candidate_zh,
    )

    assert rec is not None
    assert rec["recovery_mode"] == "TEXT_NUMERIC_ARBITRATION"
    assert rec["post_recovery_validation"]["reason_code"] == "SKIPPED_BY_USER_REQUEST"
    assert final_zh == "第一句没有问题。产率在 450 K 下达到 98.5%。第三句没有问题。"
    assert out_path.read_text(encoding="utf-8").strip() == final_zh
    assert Path(rec["vision_evidence_path"]).is_file()


def test_cover_and_figure_upload_isolation_helpers():
    seen = {"2001"}
    latest = [
        {"file_id": "2001", "name": "cover_sub_chenghue_s4.png", "cdn_url": "https://mmbiz.qpic.cn/c4"},
    ]
    assert _match_uploaded_file_item(latest, "paper_chenghue_fig1.png", seen) is None
    latest.insert(0, {"file_id": "2002", "name": "paper_chenghue_fig1.png", "cdn_url": "https://mmbiz.qpic.cn/f1"})
    hit = _match_uploaded_file_item(latest, "paper_chenghue_fig1.png", seen)
    assert hit is not None and hit["file_id"] == "2002"

    covers = {"slot4": {"cdn_url": "https://mmbiz.qpic.cn/c4"}}
    validate_uploaded_assets_isolation({1: "https://mmbiz.qpic.cn/f1"}, covers)
    with pytest.raises(AssertionError, match="ASSET_ISOLATION_VIOLATION"):
        validate_uploaded_assets_isolation({1: "https://mmbiz.qpic.cn/c4"}, covers)


def test_numeric_validation_disabled_by_default_and_skips_arbitration(tmp_path: Path):
    assert translation_validator.NUMERIC_VALIDATION_ENABLED is False
    assert translation_validator.DOI_VALIDATION_ENABLED is False
    assert translation_validator.PLACEHOLDER_VALIDATION_ENABLED is False

    # Numeric, percentage, unit, scientific notation, chemical formula, and DOI diffs do NOT block
    res = translation_validator.validate_translation_chunk(
        "The yield reached 98.5% at 450 K with 1.2e-4 mol/L CO2. See 10.1038/s41467-024-45990-w.",
        "产率在 45 K 下达到 98%，二氧化碳浓度为 1.2 mol/L。详情见 10.1038/wrong-doi。",
    )
    assert res.is_valid is True
    assert res.reason_code == "PASS"
    assert res.blocking_errors == []

    # Placeholder mismatches in validate_translation_chunk_v2 do NOT block either
    from scripts.scientific_protection import protect_high_risk_identifiers

    protected_src, manifest = protect_high_risk_identifiers(
        "See 10.1038/s41467-024-45990-w.",
        chunk_id="chunk_01",
        attempt_id="att_1",
    )
    res_v2 = translation_validator.validate_translation_chunk_v2(
        protected_src,
        "详情请见相关文献。",
        protection_manifest=manifest,
    )
    assert res_v2.is_valid is True
    assert res_v2.reason_code == "PASS"

    # Deterministic local repair is bypassed
    repaired_txt, repairs = worker_orchestrator._attempt_deterministic_local_repair(
        "See 10.1038/s41467-024-45990-w.",
        "详情请见 ⟦ P01 ⟧。",
        res_v2,
        manifest,
    )
    assert repaired_txt == "详情请见 ⟦ P01 ⟧。"
    assert repairs == []

    # Non-numeric structural checks still block
    res_empty = translation_validator.validate_translation_chunk("Hello world.", "   ")
    assert res_empty.is_valid is False
    assert res_empty.reason_code == "EMPTY_OUTPUT"

    # Orchestrator numeric failure check & recovery/arbitration are completely bypassed
    fake_num_fail = SimpleNamespace(is_valid=False, reason_code="NUMERIC_MISMATCH", blocking_errors=["NUMERIC_MISMATCH"])
    assert worker_orchestrator._is_numeric_validation_failure(fake_num_fail) is False

    failure_out: dict = {}
    rec, zh, src = worker_orchestrator._attempt_chunk_pdf_vision_recovery(
        project_root=tmp_path,
        pdf_path=tmp_path / "nonexistent.pdf",
        target_id="chunk_01",
        source_text="At 450 K.",
        input_sha="abc",
        out_path=tmp_path / "out.md",
        evidence_dir=tmp_path / "diag",
        failure_out=failure_out,
    )
    assert rec is None and zh is None and src is None
    assert failure_out["reason"] == "NUMERIC_VALIDATION_DISABLED"


def test_check_duplicate_checks_written_title_even_when_source_title_differs():
    from scripts.dedup_checker import check_duplicate

    history = [
        {
            "account": "guoke_lowcarbon",
            "date": "2026-11-26",
            "title": "当审稿人追问能否放大：一封高命中率Rebuttal的认知翻译术",
            "source_title": "Unrelated taxonomy direction",
        }
    ]
    proxy_from_stage6 = {
        "slot": 3,
        "title": "从毫克级酶催化到中试放大：一封高命中率Rebuttal的成长复盘",
        "source_title": "Completely different English paper or topic title",
        "raw_markdown": "# 从毫克级酶催化到中试放大：一封高命中率Rebuttal的成长复盘\n\n正文内容。",
    }
    is_dup, reason = check_duplicate(
        proxy_from_stage6,
        "guoke_lowcarbon",
        records_override=history,
    )
    assert is_dup is True
    assert "标题高相似度变体拦截" in reason


def test_round3_sentence_repair_retains_valid_chinese_and_resolves_overlapping_spans(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    from scripts import worker_orchestrator

    t_dir = tmp_path / "translation"
    t_dir.mkdir(parents=True, exist_ok=True)
    chunk_path = t_dir / "body_0001.zh.md"
    chunk_path.write_text("第一句催化剂表现优异并且稳定性极佳。第二句实验结果完全一致。\n", encoding="utf-8")
    rep_text = "AUDIT_STATUS: FAIL"
    rep_sha = worker_orchestrator._sha256_bytes(rep_text.encode("utf-8"))
    (t_dir / "translation_review_job.json").write_text(
        json.dumps(
            {
                "state": "completed",
                "job_id": "job_test",
                "translation_dir": str(t_dir),
                "verdict": "FAIL",
                "input_signature": "sig_test",
                "review_round": 2,
                "report_sha256": rep_sha,
                "output_sha256": rep_sha,
            }
        ),
        encoding="utf-8",
    )

    body_records = [
        {"chunk_id": "body_0001", "output_path": str(chunk_path), "source_text": "Sentence 1. Sentence 2."}
    ]

    # Case 1: Worker returns no valid output -> Round 3 retains valid Chinese sentence instead of failing
    monkeypatch.setattr(
        worker_orchestrator,
        "_validate_reviewer_report",
        lambda _rep: {
            "status": "VALID_FAIL",
            "issues": [
                {
                    "issue_id": "iss_1",
                    "chunk_id": "body_0001",
                    "action": "REPLACE",
                    "current_zh": "第一句催化剂表现优异并且稳定性极佳。",
                    "reason": "polish",
                    "english_evidence": "Sentence 1.",
                }
            ],
        },
    )
    res1 = worker_orchestrator._apply_sentence_level_review_repairs(
        project_root=str(tmp_path),
        translation_dir=t_dir,
        issues=[
            {
                "issue_id": "iss_1",
                "chunk_id": "body_0001",
                "action": "REPLACE",
                "current_zh": "第一句催化剂表现优异并且稳定性极佳。",
                "reason": "polish",
                "english_evidence": "Sentence 1.",
            }
        ],
        body_records=body_records,
        translator_candidates=[],  # forces new_sent is None
        catalog_source="test",
        allow_over_limit=False,
        timeout_seconds=10,
        review_report=rep_text,
        expected_review_signature="sig_test",
        expected_review_round=2,
        allow_retain_on_repair_failure=True,
    )
    assert res1["failed_issues"] == []
    assert res1["unlocated_issues"] == []
    assert res1["retained_count"] == 1
    assert "第一句催化剂表现优异并且稳定性极佳。" in chunk_path.read_text(encoding="utf-8")

    # Case 2: Overlapping spans in same chunk -> keep wider edit and skip shadowed overlap
    issues2 = [
        {
            "issue_id": "iss_2",
            "chunk_id": "body_0001",
            "action": "DELETE",
            "current_zh": "第一句催化剂表现优异并且稳定性极佳。",
            "reason": "wider",
        },
        {
            "issue_id": "iss_3",
            "chunk_id": "body_0001",
            "action": "DELETE",
            "current_zh": "催化剂表现优异",
            "reason": "narrow_overlap",
        },
    ]
    monkeypatch.setattr(
        worker_orchestrator,
        "_validate_reviewer_report",
        lambda _rep: {"status": "VALID_FAIL", "issues": issues2},
    )
    res2 = worker_orchestrator._apply_sentence_level_review_repairs(
        project_root=str(tmp_path),
        translation_dir=t_dir,
        issues=issues2,
        body_records=body_records,
        translator_candidates=[],
        catalog_source="test",
        allow_over_limit=False,
        timeout_seconds=10,
        review_report=rep_text,
        expected_review_signature="sig_test",
        expected_review_round=2,
        allow_retain_on_repair_failure=True,
    )
    assert res2["failed_issues"] == []
    assert res2["deleted_count"] == 1
    assert res2["retained_count"] == 1
    assert "第二句实验结果完全一致。" in chunk_path.read_text(encoding="utf-8")
