from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.worker_orchestrator import (
    _resolve_figure_caption,
    _slot_cache_signature,
    _split_translation_chunks,
    _translation_chunk_is_valid,
)


class WriterSlotCacheSafetyTests(unittest.TestCase):
    def test_translation_numeric_multiset_must_match_exactly(self):
        source = "容量达到 120 mAh g-1，循环 500 次，效率 99.5%。"
        self.assertTrue(_translation_chunk_is_valid(
            source, "容量达到 120 mAh g-1，循环 500 次，效率 99.5%。"
        ))
        self.assertFalse(_translation_chunk_is_valid(
            source, "容量达到 120 mAh g-1，循环 500 次。"
        ))
        self.assertFalse(_translation_chunk_is_valid(
            source, "容量达到 120 mAh g-1，循环 500 次，效率 99.5%，另一个 99.5%。"
        ))
        self.assertFalse(_translation_chunk_is_valid(
            source, "容量达到 120 mAh g-1，循环 500 次，效率 99.4%。"
        ))

    def test_translation_numeric_allows_cjk_adjacent_and_glued_citations(self):
        source = (
            "> **Total Pages**: 15 | **Total Figures**: 6 | **Total Words Extracted**: 11280\n"
            "## --- Page 1 ---\n"
            "https://doi.org/10.1038/s41467-026-78930-x\n"
            "Received: 9 January 2026\n"
            "Accepted: 8 October 2026\n"
            "1234567890():,;\n"
            "5DSTEM of Cu18 during OER30 in wastewater1.\n"
        )
        translated = (
            "> **总页数**：15 | **总图数**：6 | **提取总字数**：11280\n"
            "## --- 第 1 页 ---\n"
            "https://doi.org/10.1038/s41467-026-78930-x\n"
            "收稿日期：2026年一月9日\n"
            "接受日期：2026年10月8日\n"
            "1234567890():,;\n"
            "废水1中Cu18在OER过程中的重构30的5DSTEM。\n"
        )
        self.assertTrue(_translation_chunk_is_valid(source, translated))

    def test_translation_numeric_allows_range_hyphens_dim_words_and_per_unit(self):
        source = (
            "A 2D real space × 2D reciprocal space dataset shows "
            "44.2%-62.4% removal per g NO3−-N."
        )
        translated = (
            "二维实空间 × 二维倒易空间数据集显示，"
            "每去除 1 g NO3−-N 的去除率为 44.2%–62.4%。"
        )
        self.assertTrue(_translation_chunk_is_valid(source, translated))
        # Genuine omission must still fail
        self.assertFalse(_translation_chunk_is_valid(
            source,
            "二维实空间 × 二维倒易空间数据集显示，每去除 1 g NO3−-N 的去除率为 44.2%。",
        ))

    def test_translation_numeric_handles_ion_charges_and_paragraph_breaks(self):
        source = (
            "The calibrated pixel size was 0.018 Å-1.\n\n"
            "5DSTEM data analysis of PO4\n3− and SO4\n2−."
        )
        translated = (
            "校准像素尺寸为 0.018 Å-1。\n\n"
            "针对 PO43− 和 SO42− 的 5DSTEM 数据分析。"
        )
        self.assertTrue(_translation_chunk_is_valid(source, translated))

    def test_translation_numeric_accepts_pure_numeric_table_without_english_prose(self):
        numeric_src = "113 \n0.8304 \n61.59 \n1.000 \n668.33\n"
        numeric_tr = "113 \n0.8304 \n61.59 \n1.000 \n668.33"
        self.assertTrue(_translation_chunk_is_valid(numeric_src, numeric_tr))
        self.assertFalse(_translation_chunk_is_valid("Capacity is 113 mAh.", "113"))

    def test_split_translation_chunks_avoids_mid_sentence_break(self):
        p1 = "First complete sentence. Figure 3b shows UEC was 22 times lower at current densities of"
        p2 = "2.5-10 mA/cm2 than Cu/CER."
        chunks = _split_translation_chunks(f"{p1}\n\n{p2}", max_chars=95)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[0].endswith("First complete sentence."))
        self.assertTrue(chunks[1].startswith("Figure 3b shows"))

    def test_resolve_figure_caption_recovers_truncated_cross_column_tail(self):
        figure = {
            "fig_id": 4,
            "subpanels_detected": ["a", "h", "i", "j"],
            "full_caption": "Fig. 4 | Mechanism. a Setup. h Transfer. i Time-dependent changes in Ag+",
        }
        source_text = (
            "Fig. 4 | Mechanism. a Setup. h Transfer. i Time-dependent changes in Ag+\n\n"
            "and K+ concentrations in the C-chamber. j Changes in NH4+ and PO4 3- concentrations.\n"
            "Source data for Fig. 4 are provided as a Source Data file.\n\n"
            "## --- Page 8 ---\n\nNext body paragraph."
        )
        resolved = _resolve_figure_caption(figure, source_text)
        self.assertIn("and K+ concentrations in the C-chamber.", resolved)
        self.assertIn("j Changes in NH4+ and PO4 3- concentrations.", resolved)
        self.assertTrue(resolved.endswith("Source data for Fig. 4 are provided as a Source Data file."))

        complete_fig = {
            "fig_id": 1,
            "subpanels_detected": ["a", "b"],
            "full_caption": "Fig. 1 | Complete. a First. b Second.",
        }
        self.assertEqual(_resolve_figure_caption(complete_fig, source_text), "Fig. 1 | Complete. a First. b Second.")

    def test_slot_signature_changes_when_plan_changes(self):
        base = {"slot": 1, "topic_name": "Topic A", "collection_pillar_id": "literature_manuscript"}
        first = _slot_cache_signature(base, None, None, None, None, ["writer-a"])
        changed = _slot_cache_signature(
            {**base, "topic_name": "Topic B"}, None, None, None, None, ["writer-a"]
        )
        self.assertNotEqual(first, changed)

    def test_slot_signature_changes_when_translation_or_model_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            translation = Path(temp) / "translation.md"
            captions = Path(temp) / "captions.md"
            translation.write_text("translation v1", encoding="utf-8")
            captions.write_text("captions v1", encoding="utf-8")
            base = {"slot": 1, "topic_name": "Academic"}
            first = _slot_cache_signature(
                base, None, translation, captions, {1: "https://cdn/fig1"}, ["writer-a"]
            )
            translation.write_text("translation v2", encoding="utf-8")
            changed_translation = _slot_cache_signature(
                base, None, translation, captions, {1: "https://cdn/fig1"}, ["writer-a"]
            )
            changed_model = _slot_cache_signature(
                base, None, translation, captions, {1: "https://cdn/fig1"}, ["writer-b"]
            )
            self.assertNotEqual(first, changed_translation)
            self.assertNotEqual(changed_translation, changed_model)


class DiagnosticValidatorAndAutoRecoveryTests(unittest.TestCase):
    def test_validator_handles_legitimate_scientific_formatting_variants(self):
        from scripts.translation_validator import validate_translation_chunk

        source = (
            "Experiments were performed in October 2026 using labeled-18O water.\n"
            "Raman bands shifted from 1407 to 1388 cm−1 across 10 to 20% strain.\n"
            "The 2D heterostructure yielded 1.25×10^-3 S cm-1 per g catalyst.\n"
            "DOI: https://doi.org/10.1038/s41467-026-78207-3\n"
        )
        translated = (
            "实验于 2026 年 10 月采用标记的 18O 水完成。\n"
            "在 10% 至 20% 应变下，拉曼峰从 1407 cm-1 移动至 1388 cm-1。\n"
            "该二维异质结构实现了每 1 g 催化剂 1.25×10^-3 S cm-1 的电导率。\n"
            "DOI：10.1038/s41467-026-78207-3。\n"
        )
        res = validate_translation_chunk(source, translated)
        self.assertTrue(res.is_valid, res.format_diagnostic_report())
        self.assertEqual(res.reason_code, "PASS")

    def test_validator_diagnoses_numeric_unit_percentage_sci_doi_and_untranslated_errors(self):
        from scripts.translation_validator import validate_translation_chunk

        # Missing/altered numeric value
        r_num = validate_translation_chunk(
            "Fig. 2b and Supplementary Figs. 13–18 show 216 nuclei.",
            "图 2b 显示了 216 个晶核。",
        )
        self.assertFalse(r_num.is_valid)
        self.assertEqual(r_num.reason_code, "NUMERIC_MISMATCH")
        self.assertIn("13", r_num.missing_numbers)
        self.assertIn("18", r_num.missing_numbers)

        # Unit scale mismatch (mV -> V)
        r_unit = validate_translation_chunk(
            "Overpotential was 250 mV at 10 mA cm-2.",
            "在 10 mA cm-2 下过电位为 250 V。",
        )
        self.assertFalse(r_unit.is_valid)
        self.assertEqual(r_unit.reason_code, "UNIT_MISMATCH")
        self.assertTrue(r_unit.unit_mismatches)

        # Percentage mismatch
        r_pct = validate_translation_chunk(
            "Faradaic efficiency reached 99.5%.",
            "法拉第效率达到 99.4%。",
        )
        self.assertFalse(r_pct.is_valid)
        self.assertEqual(r_pct.reason_code, "PERCENTAGE_MISMATCH")
        self.assertIn("99.5%", r_pct.percentage_mismatches["missing"])

        # Scientific notation mismatch
        r_sci = validate_translation_chunk(
            "Rate constant was 1.5e-3 s-1.",
            "速率常数为 1.5e-4 s-1。",
        )
        self.assertFalse(r_sci.is_valid)
        self.assertEqual(r_sci.reason_code, "SCIENTIFIC_NOTATION_MISMATCH")

        # DOI mismatch
        r_doi = validate_translation_chunk(
            "See 10.1038/s41467-026-78207-3 for details.",
            "详情见 10.1038/s41467-026-00000-0。",
        )
        self.assertFalse(r_doi.is_valid)
        self.assertEqual(r_doi.reason_code, "DOI_MISMATCH")

        # Untranslated English prose paragraph
        en_para = (
            "Crucially, high-resolution imaging reveals that these early-stage nuclei "
            "preferentially populate along the one-dimensional nanotube axis and grow "
            "across multiple interlayer boundaries under sustained high pressure and temperature."
        )
        r_untr = validate_translation_chunk(en_para, en_para)
        self.assertFalse(r_untr.is_valid)
        self.assertEqual(r_untr.reason_code, "NO_CHINESE_OUTPUT")

        r_partial = validate_translation_chunk(
            "First sentence with 10 nm.\n\n" + en_para,
            "第一句包含 10 nm。\n\n" + en_para,
        )
        self.assertFalse(r_partial.is_valid)
        self.assertEqual(r_partial.reason_code, "UNTRANSLATED_PROSE")
        self.assertEqual(len(r_partial.untranslated_spans), 1)

    def test_auto_repair_succeeds_and_isolates_failed_candidate_draft(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        source = (
            "At 20 GPa and 2273 K, diamond nuclei grow into extended domains "
            "(right inset of Fig. 2b and Supplementary Figs. 13–18)."
        )

        class RepairingClient:
            def __init__(self):
                self.calls = []

            def start_worker(
                self, raw_root, role, task, model_id, worker_slot,
                session_strategy, allow_over_limit, artifact_path=None, input_signature=None,
            ):
                self.calls.append((model_id, worker_slot, task))
                if len(self.calls) == 1:
                    # First attempt omits 13-18; must be isolated and NOT left in official cache.
                    bad_text = (
                        "在 20 GPa 和 2273 K 下，金刚石晶核生长为扩展晶畴（图 2b 右插图）。"
                        + "进一步表征确认了晶格结构演化特征和层间键合机制的连续演变过程。" * 2
                    )
                    prepare_worker_artifact(
                        artifact_path, content=bad_text, role=role,
                        model_id=model_id, input_signature=input_signature,
                    )
                else:
                    # Targeted repair prompt contains the exact diagnostic missing numbers.
                    assert "TARGETED TRANSLATION REPAIR" in task
                    assert "13" in task and "18" in task
                    good_text = (
                        "在 20 GPa 和 2273 K 下，金刚石晶核生长为扩展晶畴"
                        "（图 2b 右插图及补充图 13–18）。"
                    )
                    prepare_worker_artifact(
                        artifact_path, content=good_text, role=role,
                        model_id=model_id, input_signature=input_signature,
                    )
                return {"job_id": f"job-{len(self.calls)}", "session_id": f"ses-{len(self.calls)}"}

            def wait_result(self, job_id, raw_root, timeout_seconds, poll_interval):
                return {"state": "completed"}

            def job_result(self, job_id, raw_root):
                return {"state": "completed", "usage_so_far": {"input_tokens": 120, "output_tokens": 90}}

            def cancel_worker(self, job_id, raw_root):
                return {"success": True}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sections_dir = root / "translation" / "sections"
            sections_dir.mkdir(parents=True)
            client = RepairingClient()
            candidates = [
                {"model_id": "model-a", "pricing_class": "free", "estimated_cost_usd": 0.0},
                {"model_id": "model-b", "pricing_class": "free", "estimated_cost_usd": 0.0},
            ]
            with patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                 patch.object(worker_orchestrator, "_throttle_worker_dispatch"):
                translated, records = worker_orchestrator._translate_text_asset(
                    project_root=str(root),
                    asset_name="body",
                    source_text=source,
                    output_dir=sections_dir,
                    model_candidates=candidates,
                    catalog_source="test",
                    allow_over_limit=False,
                    timeout_seconds=120,
                )
                # Re-running with the same input reuses the verified chunk without dispatching Workers.
                translated_again, _ = worker_orchestrator._translate_text_asset(
                    project_root=str(root),
                    asset_name="body",
                    source_text=source,
                    output_dir=sections_dir,
                    model_candidates=candidates,
                    catalog_source="test",
                    allow_over_limit=False,
                    timeout_seconds=120,
                )

            self.assertEqual(len(client.calls), 2)
            self.assertEqual(records[0]["model_id"], "model-a")
            self.assertEqual(records[0]["repair_count"], 1)
            self.assertEqual(records[0]["recovery_count"], 1)
            self.assertIn("13–18", translated)
            self.assertEqual(translated, translated_again)
            chunk_id = records[0]["chunk_id"]
            diag_dir = root / "translation" / "diagnostics" / chunk_id
            self.assertTrue((diag_dir / "attempt_01_initial_model-a.validation.json").is_file())
            self.assertTrue((diag_dir / "attempt_01_initial_model-a.zh.md").is_file())
            usage_lines = (root / "data" / "runtime" / "opencode" / "model_usage.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(usage_lines), 2)
            self.assertIn("completed_numeric_mismatch", usage_lines[0])
            self.assertIn('"state":"completed"', usage_lines[1])

    def test_multi_model_fallback_recovers_after_rate_limit_and_invalid_output(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        source = "Capacity reached 245 mAh g-1 at 25 °C across 500 cycles."

        class MultiModelClient:
            def __init__(self):
                self.calls = []

            def start_worker(
                self, raw_root, role, task, model_id, worker_slot,
                session_strategy, allow_over_limit, artifact_path=None, input_signature=None,
            ):
                self.calls.append(model_id)
                idx = len(self.calls)
                if model_id == "model-a":
                    # Rate limit / remote failure with no output
                    return {"job_id": f"job-{idx}"}
                if model_id == "model-b" and self.calls.count("model-b") == 1:
                    prepare_worker_artifact(
                        artifact_path,
                        content="在 25 °C 下经过 500 次循环，容量达到 240 mAh g-1。",
                        role=role, model_id=model_id, input_signature=input_signature,
                    )
                else:
                    prepare_worker_artifact(
                        artifact_path,
                        content="在 25 °C 下经过 500 次循环，容量达到 245 mAh g-1。",
                        role=role, model_id=model_id, input_signature=input_signature,
                    )
                return {"job_id": f"job-{idx}"}

            def wait_result(self, job_id, raw_root, timeout_seconds, poll_interval):
                if job_id == "job-1":
                    return {"state": "failed"}
                return {"state": "completed"}

            def job_result(self, job_id, raw_root):
                if job_id == "job-1":
                    return {"state": "failed", "error": "Provider rate-limit exceeded (429)", "usage": {}}
                return {"state": "completed", "usage_so_far": {"input_tokens": 50, "output_tokens": 40}}

            def cancel_worker(self, job_id, raw_root):
                return {"success": True}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sections_dir = root / "translation" / "sections"
            sections_dir.mkdir(parents=True)
            client = MultiModelClient()
            candidates = [
                {"model_id": "model-a", "pricing_class": "free", "estimated_cost_usd": 0.0},
                {"model_id": "model-b", "pricing_class": "free", "estimated_cost_usd": 0.0},
                {"model_id": "model-c", "pricing_class": "free", "estimated_cost_usd": 0.0},
            ]
            with patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                 patch.object(worker_orchestrator, "_throttle_worker_dispatch"):
                translated, records = worker_orchestrator._translate_text_asset(
                    project_root=str(root),
                    asset_name="body",
                    source_text=source,
                    output_dir=sections_dir,
                    model_candidates=candidates,
                    catalog_source="test",
                    allow_over_limit=False,
                    timeout_seconds=120,
                )

            self.assertEqual(client.calls, ["model-a", "model-b", "model-b"])
            self.assertEqual(records[0]["model_id"], "model-b")
            self.assertEqual(records[0]["recovery_count"], 2)
            self.assertIn("245", translated)

    def test_exhausted_models_stop_boundedly_without_writing_official_cache(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        source = "Conductivity was 1.25 mS cm-1 at 25 °C."

        class AlwaysBadClient:
            def __init__(self):
                self.calls = 0

            def start_worker(
                self, raw_root, role, task, model_id, worker_slot,
                session_strategy, allow_over_limit, artifact_path=None, input_signature=None,
            ):
                self.calls += 1
                prepare_worker_artifact(
                    artifact_path,
                    content="在 25 °C 下电导率为 9.99 mS cm-1。" + "详细测量实验数据结果分析。" * 5,
                    role=role, model_id=model_id, input_signature=input_signature,
                )
                return {"job_id": f"bad-{self.calls}"}

            def wait_result(self, job_id, raw_root, timeout_seconds, poll_interval):
                return {"state": "completed"}

            def job_result(self, job_id, raw_root):
                return {"state": "completed", "usage_so_far": {"input_tokens": 30, "output_tokens": 20}}

            def cancel_worker(self, job_id, raw_root):
                return {"success": True}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sections_dir = root / "translation" / "sections"
            sections_dir.mkdir(parents=True)
            client = AlwaysBadClient()
            candidates = [
                {"model_id": "model-a", "pricing_class": "free", "estimated_cost_usd": 0.0},
                {"model_id": "model-b", "pricing_class": "free", "estimated_cost_usd": 0.0},
            ]
            with patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                 patch.object(worker_orchestrator, "_throttle_worker_dispatch"):
                with self.assertRaisesRegex(RuntimeError, "failed across all authorized models"):
                    worker_orchestrator._translate_text_asset(
                        project_root=str(root),
                        asset_name="body",
                        source_text=source,
                        output_dir=sections_dir,
                        model_candidates=candidates,
                        catalog_source="test",
                        allow_over_limit=False,
                        timeout_seconds=120,
                    )

            # Bounded: at most 4 attempts (2 initial + 2 repairs)
            self.assertLessEqual(client.calls, 4)
            # Official cache file must NOT exist!
            self.assertEqual(list(sections_dir.glob("*.zh.md")), [])
            manifest = json.loads((sections_dir / "chunks_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["chunks"][0]["state"], "failed")
            chunk_id = manifest["chunks"][0]["chunk_id"]
            self.assertTrue((root / "translation" / "diagnostics" / chunk_id).is_dir())


class WorkerThroughputGovernorTests(unittest.TestCase):
    def test_throttle_enforces_interval_rpm_tpm_and_rate_limit_cooldown(self):
        import os
        from unittest.mock import patch
        from scripts import worker_orchestrator

        now = [100.0]
        sleeps = []

        def fake_monotonic():
            return now[0]

        def fake_sleep(seconds):
            sleeps.append(round(seconds, 2))
            now[0] += seconds

        worker_orchestrator._reset_worker_throttle_state()
        try:
            with patch.dict(os.environ, {
                "WECHAT_WORKER_DISPATCH_INTERVAL": "15.0",
                "WECHAT_WORKER_MAX_RPM": "2",
                "WECHAT_WORKER_MAX_CHARS_PER_MIN": "5000",
                "WECHAT_WORKER_RATE_LIMIT_COOLDOWN": "30.0",
            }), patch("scripts.worker_orchestrator.time.monotonic", side_effect=fake_monotonic), \
                 patch("scripts.worker_orchestrator.time.sleep", side_effect=fake_sleep):
                # 1st dispatch: no sleep
                worker_orchestrator._throttle_worker_dispatch(payload_chars=3000, force=True)
                self.assertEqual(sleeps, [])

                # 2nd dispatch 5s later: must wait 10s for min_interval=15s
                now[0] += 5.0
                worker_orchestrator._throttle_worker_dispatch(payload_chars=1500, force=True)
                self.assertEqual(sleeps[-1], 10.0)

                # 3rd dispatch 15s later: RPM=2 in rolling 60s window -> must wait ~45.05s until 1st ages out
                now[0] += 15.0
                worker_orchestrator._throttle_worker_dispatch(payload_chars=1000, force=True)
                self.assertGreaterEqual(sleeps[-1], 30.0)

                # Rate-limit error triggers 30s cooldown
                self.assertTrue(worker_orchestrator._note_worker_rate_limit("HTTP 429 rate-limit exceeded"))
                worker_orchestrator._throttle_worker_dispatch(payload_chars=500, force=True)
                self.assertGreaterEqual(sleeps[-1], 30.0)
        finally:
            worker_orchestrator._reset_worker_throttle_state()

    def test_collect_sources_defaults_to_low_concurrency(self):
        src_text = (Path(__file__).resolve().parents[1] / "scripts" / "collect_sources.py").read_text(encoding="utf-8")
        self.assertIn("default=2", src_text)
        self.assertIn("min(a.max_workers,3)", src_text)

    def test_translation_validator_distinguishes_scientific_values_and_linewrap_dois(self):
        from scripts.translation_validator import validate_translation_chunk

        # PDF line-wrapped DOI + Supplementary Fig + citations should pass cleanly
        src_ok = (
            "As shown in Supplementary Fig. 3b and refs [12, 13], the capacity reached "
            "245 mAh g-1 with 98.4% retention (10.1016/j.jpow-\nsour.2022.232564)."
        )
        zh_ok = (
            "如补充图3b及文献[12, 13]所示，容量达到 245 mAh g-1，保持率为 98.4%（10.1016/j.jpowsour.2022.232564）。"
        )
        res_ok = validate_translation_chunk(src_ok, zh_ok)
        self.assertTrue(res_ok.is_valid, res_ok.format_diagnostic_report())
        self.assertTrue(any("doi_linewrap:" in n for n in res_ok.notes))

        # True scientific mismatch must still fail with exact classification and line locations
        src_bad = "Line one.\nThe peak voltage was 3.85 V at 25 °C.\nLine three."
        zh_bad = "第一行。\n峰值电压在 25 °C 时为 3.82 V。\n第三行。"
        res_bad = validate_translation_chunk(src_bad, zh_bad)
        self.assertFalse(res_bad.is_valid)
        self.assertIn("scientific_value", res_bad.mismatch_classification)
        self.assertTrue(any(loc["line"] == 2 and loc["token"] == "3.85" for loc in res_bad.mismatch_locations))

    def test_surgical_patch_repair_and_diagnostic_preservation(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        class SurgicalRepairClient:
            def __init__(self):
                self.calls = []
                self._jobs = {}
                self._seq = 0

            def start_worker(self, raw_root, role, task, model_id, worker_slot, session_strategy, allow_over_limit, artifact_path=None, result_path=None, input_signature=None):
                self._seq += 1
                job_id = f"job-surg-{self._seq}"
                self.calls.append({"model_id": model_id, "worker_slot": worker_slot, "task": task})
                p = Path(artifact_path)
                if "_r1" in worker_slot:
                    body = (
                        "<<<PATCH_START>>>\n"
                        "<<<FIND>>>\n"
                        "第 2 段：峰值电压为 3.82 V。\n"
                        "<<<REPLACE>>>\n"
                        "第 2 段：峰值电压为 3.85 V。\n"
                        "<<<PATCH_END>>>\n"
                    )
                else:
                    body = "第 1 段：保持了 99.1% 的容量。\n\n第 2 段：峰值电压为 3.82 V。\n\n第 3 段：循环 500 次。"
                prepare_worker_artifact(
                    p,
                    content=body,
                    role=role,
                    model_id=model_id,
                    input_signature=input_signature or "",
                )
                self._jobs[job_id] = {"state": "completed"}
                return {"job_id": job_id, "session_id": f"ses_{self._seq}"}

            def wait_result(self, job_id, raw_root, timeout_seconds=45, poll_interval=5.0):
                return self._jobs[job_id]

            def job_result(self, job_id, raw_root):
                return {**self._jobs[job_id], "usage": {"input_tokens": 500, "output_tokens": 200}}

            def cancel_worker(self, job_id, raw_root):
                return True

        client = SurgicalRepairClient()
        candidates = [{"model_id": "iceman-contributor-free", "pricing_class": "free", "estimated_cost_usd": 0.0}]
        src = "Paragraph 1: retained 99.1% capacity.\n\nParagraph 2: peak voltage is 3.85 V.\n\nParagraph 3: 500 cycles."
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            out_dir = root / "sections"
            out_dir.mkdir(parents=True)
            worker_orchestrator._reset_worker_throttle_state()
            with patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                 patch.object(worker_orchestrator, "_record_model_attempt"):
                zh_text, records = worker_orchestrator._translate_text_asset(
                    project_root=str(root),
                    asset_name="body",
                    source_text=src,
                    output_dir=out_dir,
                    model_candidates=candidates,
                    catalog_source="test",
                    allow_over_limit=False,
                    timeout_seconds=120,
                )
            self.assertIn("3.85 V", zh_text)
            self.assertIn("保持了 99.1% 的容量", zh_text)
            self.assertIn("循环 500 次", zh_text)
            self.assertEqual(records[0]["repair_count"], 1)
            diag_dirs = list((root / "diagnostics").iterdir())
            self.assertEqual(len(diag_dirs), 1)
            self.assertTrue((diag_dirs[0] / "source_chunk.txt").is_file())
            self.assertTrue(any(p.name.endswith(".validation.json") for p in diag_dirs[0].iterdir()))

    def test_rolling_2m_tpm_limit_and_usage_reconciliation(self):
        import os
        from unittest.mock import patch
        from scripts import worker_orchestrator

        now = [1000.0]
        sleeps = []

        def fake_monotonic():
            return now[0]

        def fake_sleep(seconds):
            sleeps.append(round(seconds, 2))
            now[0] += seconds

        worker_orchestrator._reset_worker_throttle_state()
        try:
            with patch.dict(os.environ, {
                "WECHAT_WORKER_DISPATCH_INTERVAL": "0.0",
                "WECHAT_WORKER_MAX_RPM": "10",
                "WECHAT_WORKER_MAX_CHARS_PER_MIN": "0",
                "WECHAT_WORKER_MAX_TPM": "2000000",
                "WECHAT_WORKER_TPM_SAFETY_FACTOR": "0.80",
                "WECHAT_WORKER_MODEL_MAX_RPM": "10",
                "WECHAT_WORKER_MODEL_MAX_TPM": "1600000",
            }), patch("scripts.worker_orchestrator.time.monotonic", side_effect=fake_monotonic), \
                 patch("scripts.worker_orchestrator.time.sleep", side_effect=fake_sleep):
                # 1st dispatch estimated 900k tokens (well under 1.6M effective TPM)
                worker_orchestrator._throttle_worker_dispatch(
                    payload_chars=1000, force=True, model_id="m1", role="translator", estimated_tokens=900_000
                )
                self.assertEqual(sleeps, [])
                # Reconcile with actual OpenCode Go token usage = 1,400,000 tokens
                reconciled = worker_orchestrator._reconcile_worker_usage(
                    "m1",
                    {
                        "input_tokens": 1_000_000,
                        "output_tokens": 200_000,
                        "reasoning_tokens": 100_000,
                        "cache_read_tokens": 50_000,
                        "cache_write_tokens": 50_000,
                    },
                )
                self.assertEqual(reconciled, 1_400_000)

                # 2nd dispatch needs 300k tokens -> 1.4M + 300k = 1.7M > 1.6M effective limit -> must wait 60s window
                now[0] += 10.0
                worker_orchestrator._throttle_worker_dispatch(
                    payload_chars=1000, force=True, model_id="m1", role="translator", estimated_tokens=300_000
                )
                self.assertTrue(sleeps and sleeps[-1] >= 50.0, sleeps)
        finally:
            worker_orchestrator._reset_worker_throttle_state()

    def test_controlled_concurrency_serializes_worker_dispatches(self):
        import os
        import threading
        from unittest.mock import patch
        from scripts import worker_orchestrator

        clock = [500.0]
        clock_lock = threading.Lock()
        dispatched_at = []

        def fake_monotonic():
            with clock_lock:
                return clock[0]

        def fake_sleep(seconds):
            with clock_lock:
                clock[0] += seconds

        worker_orchestrator._reset_worker_throttle_state()
        try:
            with patch.dict(os.environ, {
                "WECHAT_WORKER_DISPATCH_INTERVAL": "5.0",
                "WECHAT_WORKER_MAX_RPM": "3",
                "WECHAT_WORKER_MAX_CHARS_PER_MIN": "0",
                "WECHAT_WORKER_MAX_TPM": "2000000",
                "WECHAT_WORKER_TPM_SAFETY_FACTOR": "0.80",
            }), patch("scripts.worker_orchestrator.time.monotonic", side_effect=fake_monotonic), \
                 patch("scripts.worker_orchestrator.time.sleep", side_effect=fake_sleep):
                def _worker():
                    worker_orchestrator._throttle_worker_dispatch(
                        payload_chars=500, force=True, model_id="m-conc", role="translator"
                    )
                    with clock_lock:
                        dispatched_at.append(clock[0])

                threads = [threading.Thread(target=_worker) for _ in range(3)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)

            self.assertEqual(len(dispatched_at), 3)
            dispatched_at.sort()
            self.assertGreaterEqual(dispatched_at[1] - dispatched_at[0], 5.0)
            self.assertGreaterEqual(dispatched_at[2] - dispatched_at[1], 5.0)
        finally:
            worker_orchestrator._reset_worker_throttle_state()

    def test_transient_errors_and_long_retry_after_ms_model_isolation(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        # First chunk: longcat returns retryAfterMs=63846000 (isolated for >60s); beam returns EMPTY_OUTPUT;
        # pass-2 transient retry or fallback succeeds on beam without waiting hours on longcat.
        # Second chunk: longcat is skipped immediately because it is marked temporarily unavailable.
        class TransientFallbackClient:
            def __init__(self):
                self.calls = []
                self._jobs = {}
                self._seq = 0
                self.beam_calls = 0

            def start_worker(self, raw_root, role, task, model_id, worker_slot, session_strategy, allow_over_limit, artifact_path=None, result_path=None, input_signature=None):
                self._seq += 1
                job_id = f"job-tr-{self._seq}"
                self.calls.append((model_id, worker_slot))
                p = Path(artifact_path)
                if model_id == "longcat-2.5-free":
                    self._jobs[job_id] = {
                        "state": "failed",
                        "error": "429 Too Many Requests; retryAfterMs=63846000",
                    }
                elif model_id == "beam-free":
                    self.beam_calls += 1
                    if self.beam_calls == 1:
                        # Pass 1: transient busy / empty output
                        self._jobs[job_id] = {"state": "failed", "error": "503 service temporarily busy"}
                    else:
                        content = "第一块容量为 245 mAh g-1。\n" if "245" in task else "第二块循环寿命为 800 次。\n"
                        prepare_worker_artifact(
                            p,
                            content=content,
                            role=role,
                            model_id=model_id,
                            input_signature=input_signature or "",
                        )
                        self._jobs[job_id] = {"state": "completed"}
                return {"job_id": job_id, "session_id": f"ses_{self._seq}"}

            def wait_result(self, job_id, raw_root, timeout_seconds=45, poll_interval=5.0):
                return self._jobs[job_id]

            def job_result(self, job_id, raw_root):
                return {**self._jobs[job_id], "usage": {"input_tokens": 100, "output_tokens": 50}}

            def cancel_worker(self, job_id, raw_root):
                return True

        client = TransientFallbackClient()
        candidates = [
            {"model_id": "longcat-2.5-free", "pricing_class": "free", "estimated_cost_usd": 0.0},
            {"model_id": "beam-free", "pricing_class": "free", "estimated_cost_usd": 0.0},
        ]
        # Force 2 chunks by making chunk 1 + chunk 2 exceed _split_translation_chunks limit or patching _split_translation_chunks
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            out_dir = root / "sections"
            out_dir.mkdir(parents=True)
            worker_orchestrator._reset_worker_throttle_state()
            try:
                with patch.dict(os.environ, {
                    "WECHAT_TRANSIENT_BACKOFF_SECONDS": "0.01",
                    "WECHAT_WORKER_RATE_LIMIT_COOLDOWN": "0.0",
                }), patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                     patch.object(worker_orchestrator, "_record_model_attempt"), \
                     patch.object(
                         worker_orchestrator,
                         "_split_translation_chunks",
                         return_value=["Chunk one capacity 245 mAh g-1.", "Chunk two cycle life 800 cycles."],
                     ):
                    zh_text, records = worker_orchestrator._translate_text_asset(
                        project_root=str(root),
                        asset_name="body",
                        source_text="dummy",
                        output_dir=out_dir,
                        model_candidates=candidates,
                        catalog_source="test",
                        allow_over_limit=False,
                        timeout_seconds=120,
                    )
                self.assertIn("245", zh_text)
                self.assertIn("800", zh_text)
                self.assertEqual(len(records), 2)
                # longcat-2.5-free should only be called ONCE (on chunk 1); chunk 2 must skip it immediately
                longcat_calls = [m for m, _ in client.calls if m == "longcat-2.5-free"]
                self.assertEqual(len(longcat_calls), 1, client.calls)
                blocked, rem_s, _ = worker_orchestrator._is_model_temporarily_unavailable("longcat-2.5-free")
                self.assertTrue(blocked)
                self.assertGreater(rem_s, 100.0)
            finally:
                worker_orchestrator._reset_worker_throttle_state()

    def test_checkpoint_reuses_valid_chunks_on_resume(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        class ResumeChunkClient:
            def __init__(self):
                self.calls = []
                self._jobs = {}
                self._seq = 0
                self.fail_second = True

            def start_worker(self, raw_root, role, task, model_id, worker_slot, session_strategy, allow_over_limit, artifact_path=None, result_path=None, input_signature=None):
                self._seq += 1
                job_id = f"job-res-{self._seq}"
                self.calls.append(worker_slot)
                p = Path(artifact_path)
                if "111" in task:
                    prepare_worker_artifact(
                        p,
                        content="第 1 块参数为 111 nm。\n",
                        role=role,
                        model_id=model_id,
                        input_signature=input_signature or "",
                    )
                    self._jobs[job_id] = {"state": "completed"}
                elif self.fail_second:
                    self._jobs[job_id] = {"state": "failed", "error": "temporary fail"}
                else:
                    prepare_worker_artifact(
                        p,
                        content="第 2 块参数为 222 nm。\n",
                        role=role,
                        model_id=model_id,
                        input_signature=input_signature or "",
                    )
                    self._jobs[job_id] = {"state": "completed"}
                return {"job_id": job_id, "session_id": f"ses_{self._seq}"}

            def wait_result(self, job_id, raw_root, timeout_seconds=45, poll_interval=5.0):
                return self._jobs[job_id]

            def job_result(self, job_id, raw_root):
                return {**self._jobs[job_id], "usage": {"input_tokens": 50, "output_tokens": 30}}

            def cancel_worker(self, job_id, raw_root):
                return True

        client = ResumeChunkClient()
        candidates = [{"model_id": "m-reuse", "pricing_class": "free", "estimated_cost_usd": 0.0}]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            out_dir = root / "sections"
            out_dir.mkdir(parents=True)
            worker_orchestrator._reset_worker_throttle_state()
            with patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True), \
                 patch.object(worker_orchestrator, "_record_model_attempt"), \
                 patch.object(
                     worker_orchestrator,
                     "_split_translation_chunks",
                     return_value=["Chunk 1: 111 nm.", "Chunk 2: 222 nm."],
                 ):
                with self.assertRaises(RuntimeError):
                    worker_orchestrator._translate_text_asset(
                        project_root=str(root),
                        asset_name="body",
                        source_text="dummy",
                        output_dir=out_dir,
                        model_candidates=candidates,
                        catalog_source="test",
                        allow_over_limit=False,
                        timeout_seconds=120,
                    )
                calls_before_resume = len(client.calls)
                client.fail_second = False
                zh_text, records = worker_orchestrator._translate_text_asset(
                    project_root=str(root),
                    asset_name="body",
                    source_text="dummy",
                    output_dir=out_dir,
                    model_candidates=candidates,
                    catalog_source="test",
                    allow_over_limit=False,
                    timeout_seconds=120,
                )
            self.assertIn("111 nm", zh_text)
            self.assertIn("222 nm", zh_text)
            self.assertEqual(len(records), 2)
            # On resume, only chunk 2 should be dispatched; chunk 1 was reused from hash-verified checkpoint
            self.assertEqual(len(client.calls) - calls_before_resume, 1)


if __name__ == "__main__":
    unittest.main()
