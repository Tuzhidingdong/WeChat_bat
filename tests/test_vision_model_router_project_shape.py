"""Regression tests for reading the current Model API price and identity shape."""
from __future__ import annotations

import unittest

from scripts.opencode_model_router import extract_model_prices, rank_models


def _project_model(
    provider_id: str,
    local_id: str,
    *,
    cost=None,
    input_modalities=("text", "image"),
    context: int = 8192,
    output: int = 4096,
    status: str = "active",
) -> dict:
    return {
        "providerID": provider_id,
        "id": local_id,
        "name": local_id,
        "type": "chat",
        "status": status,
        "enabled": True,
        "capabilities": {"input": list(input_modalities), "output": ["text"]},
        "limit": {"context": context, "output": output},
        "cost": cost
        if cost is not None
        else [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
    }


def _go_model(local_id: str) -> dict:
    return {
        "id": local_id,
        "name": local_id,
        "cost": {
            "text": {
                "input": {"price": 0, "cache": {"read": 0, "write": 0}},
                "output": {"price": 0},
            }
        },
        "context_length": 32768,
        "max_output_tokens": 4096,
        "modalities": {"input": ["text"], "output": ["text"]},
    }


def _policy() -> dict:
    return {
        "paid_fallback_enabled": False,
        "roles": {
            "translator": {
                "allow_paid_fallback": False,
                "allowed_model_ids": [],
                "allowed_paid_model_ids": [],
                "preferred_model_ids": ["provider-a/preferred-free"],
            }
        },
    }


class RouterProjectShapeTests(unittest.TestCase):
    def test_cost_list_tiers_are_parsed_and_worst_tier_wins(self):
        model = _project_model(
            "provider-a",
            "tiered",
            cost=[
                {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
                {"input": 1.5, "output": 3.0, "cache": {"read": 0.1, "write": 0.2}},
            ],
        )
        prices = extract_model_prices(model)
        self.assertEqual(prices["input"], 1.5)
        self.assertEqual(prices["output"], 3.0)
        self.assertEqual(prices["cache_read"], 0.1)
        self.assertEqual(prices["cache_write"], 0.2)

    def test_legacy_go_cost_object_still_parses(self):
        prices = extract_model_prices(_go_model("iceman-contributor-free"))
        self.assertEqual(prices["input"], 0.0)
        self.assertEqual(prices["output"], 0.0)
        self.assertEqual(prices["cache_read"], 0.0)
        self.assertEqual(prices["cache_write"], 0.0)

    def test_malformed_cost_list_fails_closed(self):
        model = _project_model("provider-a", "broken", cost=[{"input": None}])
        prices = extract_model_prices(model)
        self.assertTrue(all(value is None for value in prices.values()))

    def test_rank_models_emits_provider_qualified_identity_and_modalities(self):
        ranked = rank_models(
            [
                _project_model("provider-a", "image-model"),
                _project_model("provider-b", "text-model", input_modalities=("text",)),
            ],
            role="translator",
            policy=_policy(),
        )
        by_id = {item["model_id"]: item for item in ranked}
        self.assertIn("provider-a/image-model", by_id)
        self.assertEqual(by_id["provider-a/image-model"]["provider_id"], "provider-a")
        self.assertEqual(by_id["provider-a/image-model"]["model_local_id"], "image-model")
        self.assertEqual(
            by_id["provider-a/image-model"]["input_modalities"], ["text", "image"]
        )
        self.assertEqual(by_id["provider-a/image-model"]["pricing_class"], "free")
        self.assertEqual(by_id["provider-b/text-model"]["input_modalities"], ["text"])

    def test_rank_models_prefers_policy_preferred_free_model(self):
        ranked = rank_models(
            [
                _project_model("provider-a", "catalog-order-free"),
                _project_model("provider-a", "preferred-free"),
            ],
            role="translator",
            policy=_policy(),
        )
        self.assertEqual([item["model_id"] for item in ranked][0], "provider-a/preferred-free")

    def test_go_catalogue_records_keep_unqualified_ids(self):
        ranked = rank_models([_go_model("iceman-contributor-free")], "translator", _policy())
        self.assertEqual([item["model_id"] for item in ranked], ["iceman-contributor-free"])
        self.assertIsNone(ranked[0]["provider_id"])

    def test_disabled_project_record_is_excluded(self):
        ranked = rank_models(
            [_project_model("provider-a", "off", status="disabled")],
            "translator",
            _policy(),
        )
        self.assertEqual(ranked, [])


if __name__ == "__main__":
    unittest.main()