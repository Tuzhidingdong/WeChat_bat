"""Regression tests for dynamic vision model selection on the Project Model API.

These tests lock in the fix for the NO_VISION_MODELS_AVAILABLE termination: vision
candidates must be read from the current Model API shape (`capabilities.input`),
admitted only as provider-qualified free models, and fail closed on malformed metadata.
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.pdf_vision_fallback import (
    _authorize_vision_model,
    _model_supports_image_metadata,
    invoke_vision_model,
    record_vision_outcome,
    select_vision_candidates,
)
from scripts.opencode_model_catalog import ModelCatalogSnapshot


def _model(
    provider_id: str,
    local_id: str,
    *,
    schema: str = "capabilities",
    input_value=None,
    context: int = 4096,
    output: int = 1024,
    input_price: float = 0.0,
    status: str = "active",
) -> dict:
    record = {
        "providerID": provider_id,
        "id": local_id,
        "type": "chat",
        "status": status,
        "limit": {"context": context, "output": output},
        "cost": [
            {
                "input": input_price,
                "output": 0.0,
                "cache": {"read": 0.0, "write": 0.0},
            }
        ],
    }
    if schema == "capabilities":
        record["capabilities"] = {
            "input": ["text", "image"] if input_value is None else input_value,
            "output": ["text"],
        }
    elif schema == "modalities":
        record["modalities"] = {
            "input": ["text", "image"] if input_value is None else input_value,
            "output": ["text"],
        }
    elif schema != "missing":
        raise ValueError(f"Unknown fixture schema: {schema}")
    return record


def _policy() -> dict:
    return {
        "paid_fallback_enabled": False,
        "roles": {
            "translator": {
                "allow_paid_fallback": False,
                "min_context_tokens": 1024,
                "min_output_tokens": 256,
            }
        },
    }


def _read_registry(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _catalog_snapshot(models: list[dict], source: str = "live") -> ModelCatalogSnapshot:
    return ModelCatalogSnapshot(
        models=list(models),
        source=source,
        fetched_at="2026-12-02T00:00:00+00:00",
        attempted_at="2026-12-02T00:00:00+00:00",
        snapshot_sha256="test",
    )


class PDFVisionDynamicSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_current_capabilities_input_image_metadata_is_selected(self):
        model = _model("provider-a", "model-alpha")
        path = self.root / "registry.json"

        candidates = select_vision_candidates(
            models=[model],
            policy=_policy(),
            registry_path=path,
        )

        self.assertEqual(
            [item["model_id"] for item in candidates],
            ["provider-a/model-alpha"],
        )
        self.assertTrue(candidates[0]["metadata_image"])
        registry = _read_registry(path)["models"]
        self.assertIn("provider-a/model-alpha", registry)
        self.assertEqual(registry["provider-a/model-alpha"]["provider"], "provider-a")
        self.assertNotIn("model-alpha", registry)

    def test_legacy_modalities_input_remains_supported(self):
        model = _model(
            "provider-b",
            "model-beta",
            schema="modalities",
            input_value=["text", "image/jpeg"],
        )
        candidates = select_vision_candidates(
            models=[model],
            policy=_policy(),
            registry_path=self.root / "registry.json",
        )
        self.assertEqual(
            [item["model_id"] for item in candidates],
            ["provider-b/model-beta"],
        )

    def test_missing_or_malformed_image_capability_metadata_fails_closed(self):
        models = [
            _model("provider-a", "missing-input", schema="missing"),
            _model("provider-b", "string-input", input_value="image"),
            _model("provider-c", "mixed-input", input_value=["text", "image", 7]),
            _model(
                "provider-d",
                "malformed-legacy",
                schema="modalities",
                input_value={"input": ["image"]},
            ),
        ]
        self.assertTrue(all(not _model_supports_image_metadata(model) for model in models))
        candidates = select_vision_candidates(
            models=models,
            policy=_policy(),
            registry_path=self.root / "registry.json",
        )
        self.assertEqual(candidates, [])

    def test_historical_bare_id_migrates_only_to_recorded_provider(self):
        local_id = "shared-model"
        models = [
            _model("provider-a", local_id),
            _model("provider-b", local_id),
        ]
        path = self.root / "registry.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "models": {
                        local_id: {
                            "provider": "provider-a",
                            "model_id": local_id,
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 9,
                            "consecutive_failures": 0,
                            "cooldown_until": time.time() + 600,
                            "avg_elapsed_s": 4.0,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        candidates = select_vision_candidates(
            models=models,
            policy=_policy(),
            registry_path=path,
        )

        # Only provider-a inherits the old cooldown and verified-support record.
        self.assertEqual(
            [item["model_id"] for item in candidates],
            [f"provider-b/{local_id}", f"provider-a/{local_id}"],
        )
        self.assertEqual(candidates[1]["vision_registry"]["call_count"], 9)
        registry = _read_registry(path)["models"]
        self.assertNotIn(local_id, registry)
        self.assertEqual(registry[f"provider-a/{local_id}"]["provider"], "provider-a")
        self.assertIsNone(registry[f"provider-b/{local_id}"].get("call_count"))
        self.assertIsNone(registry[f"provider-b/{local_id}"].get("actual_image_support"))

    def test_providerless_legacy_record_is_not_guessed_even_when_name_is_unique(self):
        local_id = "unattributed-model"
        path = self.root / "registry.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "models": {
                        local_id: {
                            "model_id": local_id,
                            "actual_image_support": False,
                            "success_count": 0,
                            "call_count": 12,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        candidates = select_vision_candidates(
            models=[_model("provider-a", local_id)],
            policy=_policy(),
            registry_path=path,
        )

        self.assertEqual(len(candidates), 1)
        self.assertIsNone(candidates[0]["vision_registry"].get("actual_image_support"))
        self.assertIsNone(candidates[0]["vision_registry"].get("call_count"))
        self.assertIn(local_id, _read_registry(path)["models"])

    def test_vision_filter_keeps_existing_policy_and_rotation_order(self):
        model_ids = [
            "verified-low-usage",
            "verified-high-usage",
            "unknown-history",
            "cooling-model",
            "paid-model",
            "small-context",
            "small-output",
            "disabled-model",
            "text-only-model",
        ]
        models = [
            _model(
                "provider-a",
                local_id,
                input_price=0.01 if local_id == "paid-model" else 0.0,
                context=512 if local_id == "small-context" else 4096,
                output=128 if local_id == "small-output" else 1024,
                status="disabled" if local_id == "disabled-model" else "active",
                input_value=["text"] if local_id == "text-only-model" else ["text", "image"],
            )
            for local_id in model_ids
        ]
        path = self.root / "registry.json"
        now = time.time()
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "models": {
                        "provider-a/verified-low-usage": {
                            "provider": "provider-a",
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 2,
                            "consecutive_failures": 0,
                            "avg_elapsed_s": 1.0,
                        },
                        "provider-a/verified-high-usage": {
                            "provider": "provider-a",
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 5,
                            "consecutive_failures": 0,
                            "avg_elapsed_s": 1.0,
                        },
                        "provider-a/cooling-model": {
                            "provider": "provider-a",
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 0,
                            "consecutive_failures": 0,
                            "cooldown_until": now + 900,
                            "avg_elapsed_s": 1.0,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        candidates = select_vision_candidates(
            models=models,
            policy=_policy(),
            registry_path=path,
        )
        self.assertEqual(
            [item["model_id"] for item in candidates],
            [
                "provider-a/verified-low-usage",
                "provider-a/verified-high-usage",
                "provider-a/unknown-history",
                "provider-a/cooling-model",
            ],
        )
        self.assertTrue(all(item["metadata_image"] for item in candidates))
        registry = _read_registry(path)["models"]
        self.assertIn("provider-a/text-only-model", registry)
        self.assertFalse(registry["provider-a/text-only-model"]["metadata_image"])
        self.assertEqual(
            registry["provider-a/text-only-model"]["disabled_reason"],
            "METADATA_NO_IMAGE_MODALITY",
        )
        for excluded in ("provider-a/paid-model", "provider-a/small-context",
                         "provider-a/small-output", "provider-a/disabled-model"):
            self.assertNotIn(excluded, registry | {"x": 1})

    def test_fresh_provider_qualified_generation_is_admitted_dynamically(self):
        models = [
            _model(f"provider-{gen}-{index}", f"model-{gen}-{index}")
            for gen in range(2)
            for index in range(3)
        ]
        path = self.root / "registry.json"
        candidates = select_vision_candidates(
            models=models,
            policy=_policy(),
            registry_path=path,
        )
        expected = {
            f"provider-{generation}-{index}/model-{generation}-{index}"
            for generation in range(2)
            for index in range(3)
        }
        self.assertEqual({item["model_id"] for item in candidates}, expected)
        self.assertEqual(len(candidates), len(models))

    def test_vision_dispatch_rejects_unqualified_model_id(self):
        with self.assertRaisesRegex(ValueError, "provider-qualified"):
            invoke_vision_model(
                model_id="bare-model-id",
                png_path=self.root / "unused.png",
                project_root=self.root,
                out_dir=self.root,
                sub_id="vision-auth",
                prompt="test",
            )

    def test_vision_dispatch_rejects_model_outside_live_catalogue(self):
        with patch(
            "scripts.opencode_model_catalog.load_project_model_catalog",
            return_value=_catalog_snapshot([_model("provider-a", "allowed-model")]),
        ):
            with self.assertRaisesRegex(ValueError, "not in the current OpenCode project model catalogue"):
                invoke_vision_model(
                    model_id="provider-b/same-local-model",
                    png_path=self.root / "unused.png",
                    project_root=self.root,
                    out_dir=self.root,
                    sub_id="vision-auth",
                    prompt="test",
                )

    def test_vision_dispatch_rejects_paid_model(self):
        with patch(
            "scripts.opencode_model_catalog.load_project_model_catalog",
            return_value=_catalog_snapshot(
                [_model("provider-a", "paid-model", input_price=0.02)]
            ),
        ):
            with self.assertRaisesRegex(ValueError, "not zero-cost"):
                invoke_vision_model(
                    model_id="provider-a/paid-model",
                    png_path=self.root / "unused.png",
                    project_root=self.root,
                    out_dir=self.root,
                    sub_id="vision-auth",
                    prompt="test",
                )

    def test_vision_dispatch_rejects_stale_catalogue(self):
        with patch(
            "scripts.opencode_model_catalog.load_project_model_catalog",
            return_value=_catalog_snapshot([], source="stale_cache"),
        ):
            with self.assertRaisesRegex(ValueError, "Live OpenCode project model catalogue"):
                invoke_vision_model(
                    model_id="provider-a/allowed-model",
                    png_path=self.root / "unused.png",
                    project_root=self.root,
                    out_dir=self.root,
                    sub_id="vision-auth",
                    prompt="test",
                )

    def test_authorize_vision_model_accepts_live_free_model(self):
        with patch(
            "scripts.opencode_model_catalog.load_project_model_catalog",
            return_value=_catalog_snapshot([_model("provider-a", "allowed-model")]),
        ):
            self.assertEqual(
                _authorize_vision_model("provider-a/allowed-model", project_root=self.root),
                "provider-a/allowed-model",
            )

    def test_recorded_outcome_uses_exact_provider_qualified_identity(self):
        path = self.root / "registry.json"
        record_vision_outcome(
            model_id="provider-a/nested/model-id",
            provider_id="provider-a",
            success=True,
            actual_image_support=True,
            elapsed_s=3.5,
            registry_path=path,
        )

        entry = _read_registry(path)["models"]["provider-a/nested/model-id"]
        self.assertEqual(entry["provider"], "provider-a")
        self.assertEqual(entry["provider_id"], "provider-a")
        self.assertEqual(entry["model_id"], "nested/model-id")
        self.assertEqual(entry["qualified_model_id"], "provider-a/nested/model-id")
        self.assertEqual(entry["success_count"], 1)

    def test_recorded_outcome_migrates_only_matching_provider_history(self):
        local_id = "historical-outcome"
        path = self.root / "registry.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "models": {
                        local_id: {
                            "provider": "provider-a",
                            "model_id": local_id,
                            "call_count": 4,
                            "success_count": 1,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        record_vision_outcome(
            model_id=f"provider-a/{local_id}",
            provider_id="provider-a",
            success=False,
            error_class="TIMEOUT",
            registry_path=path,
        )
        registry = _read_registry(path)["models"]
        self.assertNotIn(local_id, registry)
        self.assertEqual(registry[f"provider-a/{local_id}"]["call_count"], 5)

    def test_vision_recovery_uses_project_shape_free_image_models(self):
        from scripts.pdf_vision_fallback import recover_subchunk_via_pdf_vision

        project_models = [
            {
                "providerID": "opencode",
                "id": "hy4-flash-free",
                "type": "chat",
                "status": "active",
                "enabled": True,
                "capabilities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1048576, "output": 65536},
                "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
            },
            {
                "providerID": "nvidia",
                "id": "paid-vl",
                "type": "chat",
                "status": "active",
                "enabled": True,
                "capabilities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 262144, "output": 65536},
                "cost": [{"input": 2, "output": 6, "cache": {"read": 0.2, "write": 0}}],
            },
            {
                "providerID": "opencode",
                "id": "text-only",
                "type": "chat",
                "status": "active",
                "enabled": True,
                "capabilities": {"input": ["text"], "output": ["text"]},
                "limit": {"context": 262144, "output": 65536},
                "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
            },
        ]
        policy = {"paid_fallback_enabled": False, "roles": {"translator": {}}}

        pdf_path = self.root / "paper.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 dummy")
        png_path = self.root / "region.png"
        png_path.write_bytes(b"\x89PNG\r\n\x1a\n")

        with (
            patch(
                "scripts.pdf_vision_fallback.locate_and_render_pdf_region",
                return_value={
                    "pdf_path": str(self.root / "paper.pdf"),
                    "page_number": 7,
                    "primary_png": str(self.root / "region.png"),
                    "full_png": str(self.root / "region.png"),
                    "dpi": 300,
                },
            ),
            patch(
                "scripts.pdf_vision_fallback.invoke_vision_model",
                side_effect=lambda **kwargs: {
                    "model_id": kwargs["model_id"],
                    "qualified_model": kwargs["model_id"],
                    "provider": kwargs["model_id"].split("/", 1)[0],
                    "session_id": "ses-project-shape",
                    "returncode": 0,
                    "elapsed_s": 4.0,
                    "errors": [],
                    "usage": {"input": 128, "output": 64},
                    "stderr_tail": "",
                    "called_at": "2026-12-03T00:00:00Z",
                    "assistant_text": (
                        "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n"
                        "Displacement was 0.015 A at 298 K.\n"
                        "<<<VISUAL_TRANSLATION_ZH>>>\n"
                        "298 K 下的位移为 0.015 A。"
                    ),
                },
            ),
        ):
            ev = recover_subchunk_via_pdf_vision(
                pdf_path=self.root / "paper.pdf",
                sub_id="body_0003__sub_01",
                sub_text="R\ni\nf\ni\nl\nd\nDisplacement was 0.015 A at 298 K.",
                out_dir=self.root,
                models=project_models,
                policy=policy,
                project_root=self.root,
                registry_path=self.root / "registry.json",
            )

        self.assertIsNotNone(ev)
        self.assertEqual(ev["model_id"], "opencode/hy4-flash-free")
        registry = _read_registry(self.root / "registry.json")["models"]
        self.assertIn("opencode/hy4-flash-free", registry)
        self.assertNotIn("nvidia/paid-vl", registry)
        self.assertEqual(
            registry["opencode/text-only"]["disabled_reason"],
            "METADATA_NO_IMAGE_MODALITY",
        )
        self.assertEqual(registry["opencode/hy4-flash-free"]["success_count"], 1)


if __name__ == "__main__":
    unittest.main()