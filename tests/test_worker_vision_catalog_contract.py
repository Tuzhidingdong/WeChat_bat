from __future__ import annotations

import ast
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from scripts import pdf_vision_fallback as pvf
from scripts import worker_orchestrator as wo


def _policy_with_catalog() -> dict[str, Any]:
    return {
        "catalog": {
            "cache_path": "vision-cache/models.json",
            "metadata_path": "vision-cache/models.meta.json",
            "timeout_seconds": 17,
        }
    }


def _strict_catalog_loader(root: Path, calls: list[dict[str, Any]]):
    # The keyword-only signature intentionally rejects the retired api_url argument.
    def load_model_catalog(
        *,
        cache_path: str | Path,
        metadata_path: str | Path,
        project_root: str | Path,
        timeout_seconds: int,
    ) -> SimpleNamespace:
        observed_root = Path(project_root).resolve()
        if observed_root != root.resolve():
            raise AssertionError(f"Expected project_root={root.resolve()}, got {observed_root}")
        calls.append(
            {
                "cache_path": Path(cache_path),
                "metadata_path": Path(metadata_path),
                "project_root": observed_root,
                "timeout_seconds": timeout_seconds,
            }
        )
        return SimpleNamespace(
            models=[{"providerID": "test-provider", "id": "vision-model"}],
            source="live",
        )

    return load_model_catalog


class WorkerVisionCatalogContractTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _pdf(self) -> Path:
        path = self.root / "paper.pdf"
        path.write_bytes(b"%PDF-1.4\\nfake\\n")
        return path

    def test_pdf_vision_recovery_uses_project_root_and_reaches_vision(self) -> None:
        pdf_path = self._pdf()
        catalog_calls: list[dict[str, Any]] = []
        vision_calls: list[dict[str, Any]] = []

        def fake_recover(**kwargs: Any) -> dict[str, Any]:
            vision_calls.append(kwargs)
            return {
                "visual_translation_zh": "视觉模型给出的中文译文。",
                "visual_source_transcription": "The source sentence from the PDF.",
                "page_numbers": [1],
                "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                "model_id": "test-provider/vision-model",
                "called_at": "2026-12-01T00:00:00Z",
            }

        with (
            patch.object(wo, "load_model_policy", return_value=_policy_with_catalog()),
            patch.object(wo, "load_model_catalog", new=_strict_catalog_loader(self.root, catalog_calls)),
            patch.object(pvf, "recover_subchunk_via_pdf_vision", side_effect=fake_recover),
        ):
            record, translated, visual_source = wo._attempt_chunk_pdf_vision_recovery(
                project_root=self.root,
                pdf_path=pdf_path,
                target_id="chunk-001",
                source_text="The source sentence from the PDF.",
                input_sha=hashlib.sha256(b"input").hexdigest(),
                out_path=self.root / "sections" / "chunk.md",
                evidence_dir=self.root / "diagnostics" / "vision",
                failure_out={},
            )

        self.assertIsNotNone(record)
        self.assertEqual(translated, "视觉模型给出的中文译文。")
        self.assertEqual(visual_source, "The source sentence from the PDF.")
        self.assertEqual(
            catalog_calls,
            [{
                "cache_path": self.root / "vision-cache" / "models.json",
                "metadata_path": self.root / "vision-cache" / "models.meta.json",
                "project_root": self.root.resolve(),
                "timeout_seconds": 17,
            }],
        )
        self.assertEqual(len(vision_calls), 1)
        self.assertEqual(vision_calls[0]["project_root"], self.root)
        self.assertEqual(vision_calls[0]["models"], [{"providerID": "test-provider", "id": "vision-model"}])
        self.assertEqual(record["post_recovery_validation"]["reason_code"], "SKIPPED_BY_USER_REQUEST")
        self.assertTrue(record["vision_translation_unvalidated"])

    def test_successful_vision_translation_bypasses_normal_numeric_validator(self) -> None:
        pdf_path = self._pdf()
        catalog_calls: list[dict[str, Any]] = []
        vision_calls: list[dict[str, Any]] = []
        source = "The catalyst reached 120 mA cm^-2."
        candidate = "The catalyst reached 999 mA cm^-2."
        mismatch = wo.validate_translation_chunk(source, candidate)
        self.assertFalse(mismatch.is_valid)
        self.assertEqual(mismatch.reason_code, "NUMERIC_MISMATCH")

        def fake_recover(**kwargs: Any) -> dict[str, Any]:
            vision_calls.append(kwargs)
            return {
                "visual_translation_zh": "催化剂的电流密度达到120 mA cm^-2。",
                "visual_source_transcription": source,
                "page_numbers": [1],
                "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                "model_id": "test-provider/vision-model",
            }

        def unexpected_validation(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Accepted Vision translation must not enter normal numeric/content validation.")

        def fake_attempt(**_kwargs: Any) -> dict[str, Any]:
            return {
                "valid": False,
                "model_id": "test-provider/text-model",
                "job_id": "job-vision-catalog-test",
                "session_id": "session-vision-catalog-test",
                "remote_state": "completed",
                "remote_error": None,
                "candidate_text": candidate,
                "validation": mismatch,
                "usage": {},
            }

        model_candidates = [{
            "model_id": "test-provider/text-model",
            "free": True,
            "is_free": True,
            "cost_usd": 0.0,
            "estimated_cost_usd": 0.0,
        }]
        output_dir = self.root / "translation" / "sections"
        output_dir.mkdir(parents=True, exist_ok=True)

        with (
            patch.object(wo, "load_model_policy", return_value=_policy_with_catalog()),
            patch.object(wo, "load_model_catalog", new=_strict_catalog_loader(self.root, catalog_calls)),
            patch.object(pvf, "recover_subchunk_via_pdf_vision", side_effect=fake_recover),
            patch.object(wo, "_execute_translation_attempt", side_effect=fake_attempt),
            patch.object(wo, "_attempt_deterministic_local_repair", side_effect=AssertionError("Vision recovery is required first.")),
            patch.object(wo, "validate_translation_chunk", side_effect=unexpected_validation),
        ):
            translated, records = wo._translate_text_asset(
                project_root=str(self.root),
                asset_name="body",
                source_text=source,
                output_dir=output_dir,
                model_candidates=model_candidates,
                catalog_source="live",
                allow_over_limit=False,
                timeout_seconds=60,
                pdf_path=pdf_path,
            )

        self.assertIn("120 mA cm^-2", translated)
        self.assertEqual(len(vision_calls), 1)
        self.assertEqual(len(catalog_calls), 1)
        self.assertTrue(records[0]["vision_translation_unvalidated"])
        self.assertEqual(
            records[0]["validation_result_summary"]["reason_code"],
            "SKIPPED_BY_USER_REQUEST",
        )

    def test_catalog_failure_and_empty_vision_output_remain_fail_closed(self) -> None:
        pdf_path = self._pdf()
        policy = _policy_with_catalog()
        failure: dict[str, Any] = {}
        vision_calls: list[dict[str, Any]] = []

        with (
            patch.object(wo, "load_model_policy", return_value=policy),
            patch.object(
                wo,
                "load_model_catalog",
                side_effect=RuntimeError("catalog unavailable"),
            ),
            patch.object(
                pvf,
                "recover_subchunk_via_pdf_vision",
                side_effect=lambda **kwargs: vision_calls.append(kwargs),
            ),
        ):
            record, translated, visual_source = wo._attempt_chunk_pdf_vision_recovery(
                project_root=self.root,
                pdf_path=pdf_path,
                target_id="chunk-catalog-failure",
                source_text="Source sentence.",
                input_sha=hashlib.sha256(b"input").hexdigest(),
                out_path=self.root / "sections" / "failed.md",
                evidence_dir=self.root / "diagnostics" / "catalog-failure",
                failure_out=failure,
            )

        self.assertIsNone(record)
        self.assertIsNone(translated)
        self.assertIsNone(visual_source)
        self.assertEqual(failure["reason"], "VISION_SETUP_FAILED:RuntimeError")
        self.assertEqual(vision_calls, [])

        catalog_calls: list[dict[str, Any]] = []
        empty_failure: dict[str, Any] = {}

        with (
            patch.object(wo, "load_model_policy", return_value=policy),
            patch.object(wo, "load_model_catalog", new=_strict_catalog_loader(self.root, catalog_calls)),
            patch.object(
                pvf,
                "recover_subchunk_via_pdf_vision",
                return_value={
                    "visual_translation_zh": "",
                    "visual_source_transcription": "Source sentence.",
                    "page_numbers": [1],
                    "pdf_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
                },
            ),
        ):
            record, translated, visual_source = wo._attempt_chunk_pdf_vision_recovery(
                project_root=self.root,
                pdf_path=pdf_path,
                target_id="chunk-empty-vision",
                source_text="Source sentence.",
                input_sha=hashlib.sha256(b"input").hexdigest(),
                out_path=self.root / "sections" / "empty.md",
                evidence_dir=self.root / "diagnostics" / "empty-vision",
                failure_out=empty_failure,
            )

        self.assertIsNone(record)
        self.assertIsNone(translated)
        self.assertIsNone(visual_source)
        self.assertEqual(empty_failure["reason"], "EMPTY_VISION_OUTPUT")
        self.assertEqual(len(catalog_calls), 1)

    def test_pdf_page_vision_uses_project_root_catalog_contract(self) -> None:
        pdf_path = self._pdf()
        catalog_calls: list[dict[str, Any]] = []
        adjudication_calls: list[dict[str, Any]] = []

        def fake_adjudicate(**kwargs: Any) -> dict[str, Any]:
            adjudication_calls.append(kwargs)
            return {
                "status": "COMPLETED",
                "judgments": [{"span_id": "span-1", "decision": "KEEP"}],
            }

        with (
            patch.object(
                wo,
                "_detect_suspected_pdf_tail_spans",
                return_value=[{"span_id": "span-1", "page_number": 1, "text": "footer"}],
            ),
            patch.object(wo, "load_model_policy", return_value=_policy_with_catalog()),
            patch.object(wo, "load_model_catalog", new=_strict_catalog_loader(self.root, catalog_calls)),
            patch.object(pvf, "adjudicate_pdf_page_suspected_spans", side_effect=fake_adjudicate),
        ):
            text, result = wo._adjudicate_and_filter_pdf_tail_pollution(
                source_text="Body text with footer.",
                pdf_path=pdf_path,
                translation_dir=self.root / "translation",
                project_root=str(self.root),
            )

        self.assertEqual(text, "Body text with footer.")
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(catalog_calls), 1)
        self.assertEqual(catalog_calls[0]["project_root"], self.root.resolve())
        self.assertEqual(catalog_calls[0]["timeout_seconds"], 17)
        self.assertEqual(len(adjudication_calls), 1)
        self.assertEqual(adjudication_calls[0]["project_root"], self.root)
        self.assertEqual(
            adjudication_calls[0]["models"],
            [{"providerID": "test-provider", "id": "vision-model"}],
        )

    def test_all_worker_vision_catalog_calls_follow_the_new_interface(self) -> None:
        source = Path(wo.__file__).read_text(encoding="utf-8")
        module = ast.parse(source)
        expected_owners = {
            "_attempt_chunk_pdf_vision_recovery",
            "_run_chunk_provenance_gate",
            "_adjudicate_and_filter_pdf_tail_pollution",
        }
        found: dict[str, ast.Call] = {}

        class CatalogCallVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.function_stack: list[str] = []

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.function_stack.append(node.name)
                self.generic_visit(node)
                self.function_stack.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self.function_stack.append(node.name)
                self.generic_visit(node)
                self.function_stack.pop()

            def visit_Call(self, node: ast.Call) -> None:
                if isinstance(node.func, ast.Name) and node.func.id == "load_model_catalog":
                    owner = next(
                        (name for name in reversed(self.function_stack) if name in expected_owners),
                        None,
                    )
                    if owner is None:
                        raise AssertionError("Found an unexpected load_model_catalog call site.")
                    if owner in found:
                        raise AssertionError(f"Duplicate catalog call in {owner}.")
                    found[owner] = node
                self.generic_visit(node)

        CatalogCallVisitor().visit(module)
        self.assertEqual(set(found), expected_owners)
        for owner, call in found.items():
            keywords = {item.arg: item.value for item in call.keywords if item.arg}
            self.assertNotIn("api_url", keywords, owner)
            self.assertIsInstance(keywords.get("project_root"), ast.Name, owner)
            self.assertEqual(keywords["project_root"].id, "root", owner)
            self.assertTrue(
                {"cache_path", "metadata_path", "timeout_seconds"} <= set(keywords),
                owner,
            )


if __name__ == "__main__":
    unittest.main()
