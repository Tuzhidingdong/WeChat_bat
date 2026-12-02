"""Regression tests: the free model pool must take its IDs from the live shared route."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import free_model_pool as pool_mod  # noqa: E402
import worker_orchestrator as orchestrator  # noqa: E402


class _Clock:
    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class DynamicFreeModelPoolTests(unittest.TestCase):
    def test_pool_has_no_hardcoded_model_list(self):
        self.assertFalse(hasattr(pool_mod, "ALLOWED_FREE_MODELS"))

    def test_pool_requires_caller_supplied_route(self):
        with self.assertRaisesRegex(ValueError, "requires at least one authorized free model"):
            pool_mod.FreeModelPool(models=())
        with self.assertRaisesRegex(ValueError, "No authorized free-model route"):
            pool_mod.normalize_whitelist_model("provider/some-model")

    def test_pool_rejects_model_outside_route(self):
        with self.assertRaisesRegex(ValueError, "not in the authorized free-model route"):
            pool_mod.normalize_whitelist_model(
                "provider/rogue-model", ("provider/authorized-free",)
            )

    def test_pool_accepts_bare_and_qualified_route_ids(self):
        pool = pool_mod.FreeModelPool(
            models=("iceman-contributor-free", "beam-contributor"),
            clock=_Clock(),
            sleeper=_Clock().sleep,
        )
        self.assertEqual(
            set(pool.models), {"iceman-contributor-free", "beam-contributor"}
        )

    def test_orchestrator_pool_reads_live_free_route(self):
        clock = _Clock()
        routes = {
            "translator": [
                {"model_id": "iceman-contributor-free", "pricing_class": "free"},
                {"model_id": "paid-model", "pricing_class": "paid"},
                {"model_id": "beam-contributor", "pricing_class": "free"},
            ]
        }

        def dispatch_fn(model_id: str):
            return model_id

        with patch.object(
            orchestrator,
            "_load_runtime_model_routes",
            return_value=(None, {}, routes),
        ):
            result = orchestrator.dispatch_with_free_model_pool(
                dispatch_fn,
                clock=clock,
                sleeper=clock.sleep,
                project_root=str(ROOT),
                role="translator",
            )
        self.assertEqual(result.status, "SUCCESS")
        self.assertIn(result.model_id, {"iceman-contributor-free", "beam-contributor"})

    def test_orchestrator_pool_fails_closed_without_free_route(self):
        def dispatch_fn(model_id: str):
            raise AssertionError("dispatch must not run without an authorized free route")

        with patch.object(
            orchestrator,
            "_load_runtime_model_routes",
            return_value=(None, {}, {"translator": [{"model_id": "paid", "pricing_class": "paid"}]}),
        ):
            result = orchestrator.dispatch_with_free_model_pool(
                dispatch_fn,
                project_root=str(ROOT),
                role="translator",
            )
        self.assertEqual(result.status, "MODEL_POOL_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()