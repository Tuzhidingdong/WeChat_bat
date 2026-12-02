from __future__ import annotations

import json
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from scripts.pdf_vision_fallback import (
    _model_supports_image_metadata,
    record_vision_outcome,
    select_vision_candidates,
    invoke_vision_model,
)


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
                        },
                        "provider-a/verified-high-usage": {
                            "provider": "provider-a",
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 10,
                        },
                        "provider-a/cooling-model": {
                            "provider": "provider-a",
                            "actual_image_support": True,
                            "success_count": 1,
                            "call_count": 0,
                            "cooldown_until": now + 600,
                        },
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

        self.assertEqual(
            [item["model_local_id"] for item in candidates],
            [
                "verified-low-usage",
                "verified-high-usage",
                "unknown-history",
                "cooling-model",
            ],
        )

    def test_model_directory_changes_are_filtered_dynamically(self):
        for generation, size in enumerate((1, 4, 2), start=1):
            with self.subTest(generation=generation, directory_size=size):
                models = [
                    _model(
                        f"provider-{generation}-{index}",
                        f"model-{generation}-{index}",
                    )
                    for index in range(size)
                ]
                candidates = select_vision_candidates(
                    models=models,
                    policy=_policy(),
                    registry_path=self.root / f"registry-{generation}.json",
                )
                expected = {
                    f"provider-{generation}-{index}/model-{generation}-{index}"
                    for index in range(size)
                }
                self.assertEqual({item["model_id"] for item in candidates}, expected)
                self.assertEqual(len(candidates), len(models))

    def test_vision_cli_dispatch_uses_shared_translator_route_authorization(self):
        with patch(
            "scripts.opencode_model_router.load_runtime_model_routes",
            return_value=(None, {}, {"translator": [{"model_id": "provider-a/allowed-model"}]}),
        ):
            with self.assertRaisesRegex(ValueError, "not authorized"):
                invoke_vision_model(
                    model_id="provider-b/same-local-model",
                    png_path=self.root / "unused.png",
                    project_root=self.root,
                    out_dir=self.root,
                    sub_id="vision-auth",
                    prompt="test",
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

