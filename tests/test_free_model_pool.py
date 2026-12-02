from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import free_model_pool as pool_mod
import opencode_cli_runner as runner


MODEL_IDS = (
    "openai/gpt-4.1-mini",
    "anthropic/claude-haiku",
    "opencode-go/beam-free",
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FreeModelPoolTests(unittest.TestCase):
    def test_first_model_429_second_succeeds(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(models=MODEL_IDS, clock=clock, sleeper=clock.sleep)
        called = []

        def dispatch(model_id: str):
            called.append(model_id)
            if model_id == MODEL_IDS[0]:
                raise RuntimeError("HTTP 429 Too Many Requests")
            return {"ok": True, "model": model_id}

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.model_id, MODEL_IDS[1])
        self.assertEqual(called, [MODEL_IDS[0], MODEL_IDS[1]])

    def test_first_model_timeout_other_models_continue(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(models=MODEL_IDS, clock=clock, sleeper=clock.sleep)
        called = []

        def dispatch(model_id: str):
            called.append(model_id)
            if model_id == MODEL_IDS[0]:
                raise TimeoutError("Network request timed out")
            return {"ok": True, "model": model_id}

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.model_id, MODEL_IDS[1])
        self.assertEqual(called, [MODEL_IDS[0], MODEL_IDS[1]])

    def test_long_retry_after_on_one_provider_does_not_block_others(self):
        clock = FakeClock()
        models = ("opencode-go/longcat-2.5-free",) + MODEL_IDS[:2]
        pool = pool_mod.FreeModelPool(models=models, clock=clock, sleeper=clock.sleep)
        called = []

        def dispatch(model_id: str):
            called.append(model_id)
            if model_id == models[0]:
                raise RuntimeError("429 rate limit retryAfterMs=3600000")
            return {"ok": True, "model": model_id}

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.model_id, models[1])
        self.assertEqual(clock.sleeps, [])
        self.assertGreater(pool.states[models[0]].remaining_cooldown(clock()), 3500.0)

    def test_recovers_after_multiple_rounds_within_15_min(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(
            models=MODEL_IDS, min_wait_seconds=900.0, poll_interval_seconds=5.0,
            clock=clock, sleeper=clock.sleep,
        )

        def dispatch(model_id: str):
            if clock() < 1120.0:
                raise RuntimeError("429 rate limit")
            return {"recovered": model_id}

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "SUCCESS")
        self.assertGreaterEqual(clock(), 1120.0)
        self.assertLess(clock(), 1000.0 + 900.0)

    def test_returns_unavailable_only_after_full_15_min_window(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(
            models=MODEL_IDS, min_wait_seconds=900.0, poll_interval_seconds=5.0,
            clock=clock, sleeper=clock.sleep,
        )

        def dispatch(model_id: str):
            raise RuntimeError("429 rate limit")

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "MODEL_POOL_UNAVAILABLE")
        self.assertGreaterEqual(result.elapsed_seconds, 900.0)
        self.assertEqual(set(result.model_states), set(MODEL_IDS))
        self.assertTrue(all(
            state["last_error_category"] == pool_mod.PoolErrorCategory.RATE_LIMIT
            for state in result.model_states.values()
        ))

    def test_unqualified_or_unlisted_ids_are_rejected_before_cli(self):
        with self.assertRaises(ValueError):
            pool_mod.FreeModelPool(models=("gpt-4o",))
        with patch.object(runner.subprocess, "Popen") as mock_popen:
            with self.assertRaises(ValueError):
                runner.cli_model_id("openai/gpt-4o", ("openai/gpt-vision",))
            mock_popen.assert_not_called()

    def test_duplicate_pool_ids_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            pool_mod.FreeModelPool(models=("openai/model-a", "openai/model-a"))

    def test_single_model_permanent_error_isolates_only_that_model(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(models=MODEL_IDS, clock=clock, sleeper=clock.sleep)
        called = []

        def dispatch(model_id: str):
            called.append(model_id)
            if model_id == MODEL_IDS[0]:
                raise RuntimeError("HTTP 401 unauthorized for this model")
            return {"ok": True, "model": model_id}

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.model_id, MODEL_IDS[1])
        self.assertEqual(called, [MODEL_IDS[0], MODEL_IDS[1]])

    def test_global_config_error_stops_immediately(self):
        clock = FakeClock()
        pool = pool_mod.FreeModelPool(models=MODEL_IDS, clock=clock, sleeper=clock.sleep)

        def dispatch(model_id: str):
            raise RuntimeError("OpenCode CLI was not found on PATH.")

        result = pool.run_with_pool(dispatch)
        self.assertEqual(result.status, "NON_RETRYABLE_ERROR")
        self.assertEqual(result.attempts, 1)

    def test_orchestrator_dispatch_entry_uses_the_project_role_route(self):
        from scripts import worker_orchestrator as wo

        clock = FakeClock()
        called = []
        routes = {
            "translator": [
                {"model_id": model_id, "pricing_class": "free"}
                for model_id in MODEL_IDS
            ]
        }

        def fake_start(model_id: str):
            called.append(model_id)
            if model_id == MODEL_IDS[0]:
                raise RuntimeError("429 rate limit")
            return {"job_id": f"cli-{model_id}"}

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(wo, "_load_runtime_model_routes", return_value=(None, {}, routes)),
        ):
            result = wo.dispatch_with_free_model_pool(
                fake_start, temp, "translator", clock=clock, sleeper=clock.sleep,
            )
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.model_id, MODEL_IDS[1])
        self.assertEqual(called, [MODEL_IDS[0], MODEL_IDS[1]])

    def test_orchestrator_does_not_dispatch_when_no_free_model_is_authorized(self):
        from scripts import worker_orchestrator as wo

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(wo, "_load_runtime_model_routes", return_value=(None, {}, {"translator": []})),
        ):
            result = wo.dispatch_with_free_model_pool(
                lambda model_id: self.fail("must not dispatch"),
                temp,
                "translator",
            )
        self.assertEqual(result.status, "MODEL_POOL_UNAVAILABLE")
        self.assertEqual(result.attempts, 0)


if __name__ == "__main__":
    unittest.main()
