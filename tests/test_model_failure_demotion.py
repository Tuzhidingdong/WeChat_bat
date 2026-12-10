"""Regression tests for per-model failure demotion and exponential cooldown backoff."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import worker_orchestrator as wo


class ModelFailureDemotionTests(unittest.TestCase):
    def setUp(self) -> None:
        wo._reset_worker_throttle_state()

    def tearDown(self) -> None:
        wo._reset_worker_throttle_state()

    def test_empty_output_applies_exponential_backoff(self):
        model_id = "nvidia/stepfun-ai/step-5-preview"
        with patch.object(wo, "_persist_model_cooldown_locked"):
            wo._note_worker_rate_limit(None, model_id=model_id, reason_code="EMPTY_OUTPUT", remote_state="interrupted")
            blocked1, rem1, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertTrue(blocked1)
            self.assertGreater(rem1, 100.0)
            self.assertLessEqual(rem1, 125.0)

            wo._note_worker_rate_limit(None, model_id=model_id, reason_code="EMPTY_OUTPUT", remote_state="interrupted")
            blocked2, rem2, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertTrue(blocked2)
            self.assertGreater(rem2, 550.0)
            self.assertLessEqual(rem2, 605.0)

            wo._note_worker_rate_limit(None, model_id=model_id, reason_code="EMPTY_OUTPUT", remote_state="interrupted")
            blocked3, rem3, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertTrue(blocked3)
            self.assertGreater(rem3, 2900.0)
            self.assertLessEqual(rem3, 3005.0)

    def test_expired_cooldown_still_demotes_failed_model_behind_healthy_models(self):
        candidates = [
            {"model_id": "m-bad-2x"},
            {"model_id": "m-bad-1x"},
            {"model_id": "m-healthy-a"},
            {"model_id": "m-healthy-b"},
        ]
        with patch.object(wo, "_persist_model_cooldown_locked"):
            wo._note_worker_rate_limit(None, model_id="m-bad-2x", reason_code="EMPTY_OUTPUT", remote_state="interrupted")
            wo._note_worker_rate_limit(None, model_id="m-bad-2x", reason_code="EMPTY_OUTPUT", remote_state="interrupted")
            wo._note_worker_rate_limit(None, model_id="m-bad-1x", reason_code="EMPTY_OUTPUT", remote_state="interrupted")

        # Simulate cooldown expiry while failure penalties remain within the 6h decay window.
        with wo._WORKER_DISPATCH_LOCK:
            wo._MODEL_UNAVAILABLE_UNTIL.clear()

        ordered = [item["model_id"] for item in wo._order_available_candidates(candidates)]
        self.assertEqual(ordered, ["m-healthy-a", "m-healthy-b", "m-bad-1x", "m-bad-2x"])

        # Clearing penalty after verified success restores original priority.
        wo._clear_model_failure_penalty("m-bad-2x")
        ordered_after = [item["model_id"] for item in wo._order_available_candidates(candidates)]
        self.assertEqual(ordered_after, ["m-bad-2x", "m-healthy-a", "m-healthy-b", "m-bad-1x"])

    def test_transient_504_cools_and_demotes_and_content_error_demotes_only(self):
        candidates = [{"model_id": "m-504"}, {"model_id": "m-val"}, {"model_id": "m-ok"}]
        with patch.object(wo, "_persist_model_cooldown_locked"):
            applied_504 = wo._note_worker_rate_limit(
                "provider.internal error code: 504 timeout",
                model_id="m-504",
                remote_state="failed",
            )
            self.assertTrue(applied_504)
            blocked, rem, _ = wo._is_model_temporarily_unavailable("m-504")
            self.assertTrue(blocked)
            self.assertGreater(rem, 50.0)

            applied_val = wo._note_worker_rate_limit(
                "DOI_MISMATCH",
                model_id="m-val",
                reason_code="DOI_MISMATCH",
                remote_state="completed",
            )
            self.assertFalse(applied_val)
            blocked_val, _, _ = wo._is_model_temporarily_unavailable("m-val")
            self.assertFalse(blocked_val)

        ordered = [item["model_id"] for item in wo._order_available_candidates(candidates)]
        self.assertEqual(ordered, ["m-ok", "m-val", "m-504"])

    def test_persisted_failure_count_survives_restart_after_cooldown_expires(self):
        with tempfile.TemporaryDirectory() as temp:
            cache_file = Path(temp) / "model_cooldowns.json"
            with patch.object(wo, "_MODEL_COOLDOWN_CACHE_PATH", cache_file):
                with wo._WORKER_DISPATCH_LOCK:
                    wo._MODEL_COOLDOWN_DISK_ENABLED = True
                    wo._MODEL_COOLDOWN_DISK_LOADED = False
                    wo._persist_model_cooldown_locked("m-flaky", 0.0, "EMPTY_OUTPUT", failure_count=2)

                # Simulate fresh process state loading from disk.
                with wo._WORKER_DISPATCH_LOCK:
                    wo._MODEL_UNAVAILABLE_UNTIL.clear()
                    wo._MODEL_FAILURE_PENALTIES.clear()
                    wo._MODEL_COOLDOWN_DISK_LOADED = False

                candidates = [{"model_id": "m-flaky"}, {"model_id": "m-fresh"}]
                ordered = [item["model_id"] for item in wo._order_available_candidates(candidates)]
                self.assertEqual(ordered, ["m-fresh", "m-flaky"])

    def test_worker_activity_tracker_and_cancel_stalled_worker_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            review_path = Path(tmp) / "translation_review.md"
            tracker = wo._WorkerActivityTracker(
                project_root=tmp,
                job_id="cli-test-reviewer",
                artifact_path=review_path,
                max_wall_seconds=480.0,
            )
            self.assertIsNone(tracker.check_stall(now=tracker.started_mono + 10.0))
            hit = tracker.check_stall(now=tracker.started_mono + 500.0)
            self.assertIsNotNone(hit)
            self.assertIn("WORKER_", hit)

            calls = []
            with patch.object(wo.core.CLIENT, "cancel_worker", side_effect=lambda **kw: calls.append(kw), create=True):
                self.assertTrue(wo._cancel_stalled_worker(tmp, "cli-test-reviewer", "timeout"))
            self.assertEqual(len(calls), 1)

            with patch.object(wo.core.CLIENT, "cancel_worker", side_effect=RuntimeError("boom"), create=True):
                self.assertFalse(wo._cancel_stalled_worker(tmp, "cli-test-reviewer", "timeout"))

    def test_note_worker_rate_limit_persists_under_model_id_not_reason_code(self):
        with tempfile.TemporaryDirectory() as temp:
            cache_file = Path(temp) / "model_cooldowns.json"
            with patch.object(wo, "_MODEL_COOLDOWN_CACHE_PATH", cache_file):
                with wo._WORKER_DISPATCH_LOCK:
                    wo._MODEL_COOLDOWN_DISK_ENABLED = True
                    wo._MODEL_COOLDOWN_DISK_LOADED = True
                wo._note_worker_rate_limit(
                    "WORKER_MAX_WALL_TIMEOUT (480s)",
                    model_id="nvidia/minimaxai/minimax-m3.1-flash",
                    reason_code="EMPTY_OUTPUT",
                )
                blocked, rem_s, reason = wo._is_model_temporarily_unavailable("nvidia/minimaxai/minimax-m3.1-flash")
                self.assertTrue(blocked)
                self.assertGreater(rem_s, 100.0)
                self.assertEqual(reason, "EMPTY_OUTPUT")
                saved = json.loads(cache_file.read_text(encoding="utf-8"))
                self.assertIn("nvidia/minimaxai/minimax-m3.1-flash", saved)
                self.assertNotIn("EMPTY_OUTPUT", saved)


if __name__ == "__main__":
    unittest.main()
