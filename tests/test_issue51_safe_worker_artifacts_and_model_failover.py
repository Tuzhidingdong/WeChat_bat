from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.opencode_model_router import build_model_authorization_context
from scripts import worker_orchestrator as orchestrator


class Issue51ModelAuthorizationAndFailoverTests(unittest.TestCase):
    def test_authorization_context_is_pinned_to_the_role_candidate_snapshot(self):
        snapshot = SimpleNamespace(
            snapshot_sha256="catalog-sha",
            fetched_at="2026-12-02T10:00:00+08:00",
        )
        candidates = [
            {
                "model_id": "opencode-go/free-a",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
                "prices_per_million_tokens": {
                    "input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0,
                },
            },
            {
                "model_id": "openai/paid-b",
                "pricing_class": "paid",
                "estimated_cost_usd": 0.25,
                "prices_per_million_tokens": {
                    "input": 0.1, "output": 0.4, "cache_read": 0.01, "cache_write": 0.1,
                },
            },
        ]
        context = build_model_authorization_context(
            snapshot,
            {
                "paid_fallback_enabled": True,
                "unknown_price_policy": "exclude",
                "allow_over_limit": False,
                "roles": {
                    "writer": {
                        "allow_paid_fallback": True,
                        "allowed_paid_model_ids": ["openai/paid-b"],
                        "max_estimated_cost_usd": 0.5,
                    }
                },
            },
            "writer",
            candidates,
            "policy-sha",
        )
        self.assertEqual(
            context.allowed_model_ids,
            ("opencode-go/free-a", "openai/paid-b"),
        )
        self.assertEqual(context.catalog_snapshot_sha256, "catalog-sha")
        self.assertEqual(context.catalog_fetched_at, snapshot.fetched_at)
        self.assertEqual(context.policy_fingerprint, "policy-sha")
        self.assertTrue(context.paid_fallback_enabled)
        self.assertTrue(context.role_paid_fallback_enabled)
        self.assertEqual(context.allowed_paid_model_ids, ("openai/paid-b",))
        self.assertEqual(context.max_estimated_cost_usd, 0.5)
        self.assertEqual(context.to_dict()["allowed_model_pricing"][1]["estimated_cost_usd"], 0.25)
        self.assertEqual(context.unknown_price_policy, "exclude")
        self.assertFalse(context.allow_over_limit)

    def test_refresh_removal_is_a_typed_pre_submission_rejection(self):
        candidate = {"model_id": "opencode-go/removed", "selection_reason": "last_success"}
        with patch.object(
            orchestrator,
            "_load_runtime_model_routes",
            return_value=(None, {}, {"writer": [{"model_id": "opencode-go/other"}]}),
        ):
            with self.assertRaises(orchestrator.core.ModelNotAuthorizedError) as raised:
                orchestrator._refresh_candidate_for_dispatch(".", "writer", candidate)
        self.assertEqual(
            raised.exception.code,
            "MODEL_NOT_AUTHORIZED_PRE_SUBMISSION",
        )
        self.assertFalse(raised.exception.job_created)
        self.assertFalse(raised.exception.subprocess_started)

    def test_catalogue_refresh_failure_is_also_proven_pre_submission(self):
        with patch.object(
            orchestrator,
            "_load_runtime_model_routes",
            side_effect=RuntimeError("catalogue unavailable"),
        ):
            with self.assertRaises(orchestrator.core.ModelNotAuthorizedError) as raised:
                orchestrator._refresh_candidate_for_dispatch(
                    ".", "translator", {"model_id": "opencode-go/model-a"}
                )
        self.assertIn("authorization_snapshot_refresh_failed", raised.exception.reason)
        self.assertFalse(raised.exception.job_created)
        self.assertFalse(raised.exception.subprocess_started)

    def test_empty_output_is_not_retryable_on_the_same_model(self):
        result = orchestrator._classify_worker_error(
            "completed", None, "EMPTY_OUTPUT"
        )
        self.assertEqual(result["category"], "EMPTY_OUTPUT")
        self.assertFalse(result["retryable_same_model"])
        self.assertGreaterEqual(result["model_unavailable_seconds"], 30.0)

    def test_empty_output_applies_model_cooldown_even_without_error_text(self):
        model_id = "opencode-go/empty-output-test"
        with orchestrator._WORKER_DISPATCH_LOCK:
            orchestrator._MODEL_UNAVAILABLE_UNTIL.pop(model_id, None)
        try:
            with patch.object(orchestrator, "_persist_model_cooldown_locked"):
                applied = orchestrator._note_worker_rate_limit(
                    None,
                    model_id=model_id,
                    reason_code="EMPTY_OUTPUT",
                    remote_state="completed",
                )
            self.assertTrue(applied)
            blocked, remaining, reason = orchestrator._is_model_temporarily_unavailable(model_id)
            self.assertTrue(blocked)
            self.assertGreater(remaining, 0)
            self.assertEqual(reason, "EMPTY_OUTPUT")
        finally:
            with orchestrator._WORKER_DISPATCH_LOCK:
                orchestrator._MODEL_UNAVAILABLE_UNTIL.pop(model_id, None)


    def test_removed_model_is_resume_only_and_does_not_reenter_new_dispatch_route(self):
        current_route = [
            {"model_id": "opencode-go/current-a", "pricing_class": "free"},
            {"model_id": "openai/current-b", "pricing_class": "paid"},
        ]
        job = {
            "job_id": "already-submitted-job",
            "model_id": "opencode-go/removed-model",
            "authorization_context": {"catalog_snapshot_sha256": "old-catalog"},
            "catalog_snapshot_sha256": "old-catalog",
            "catalog_fetched_at": "2026-12-01T10:00:00+08:00",
            "policy_fingerprint": "old-policy",
        }
        ordered = orchestrator._prioritize_existing_job_for_resume(current_route, job)
        self.assertEqual(ordered[0]["model_id"], "opencode-go/removed-model")
        self.assertTrue(ordered[0]["resume_existing_job_only"])
        self.assertEqual(
            [item["model_id"] for item in ordered[1:]],
            ["opencode-go/current-a", "openai/current-b"],
        )
        self.assertEqual(
            [item["model_id"] for item in current_route],
            ["opencode-go/current-a", "openai/current-b"],
        )

        # A fresh dispatch pass without the old active Job sees only the live route.
        new_dispatch = orchestrator._prioritize_existing_job_for_resume(current_route, None)
        self.assertTrue(all(not item.get("resume_existing_job_only") for item in new_dispatch))
        self.assertNotIn("opencode-go/removed-model", [item["model_id"] for item in new_dispatch])

    def test_active_job_already_on_current_route_is_resumed_first_without_synthetic_authority(self):
        current_route = [
            {"model_id": "opencode-go/model-a"},
            {"model_id": "opencode-go/model-b"},
        ]
        ordered = orchestrator._prioritize_existing_job_for_resume(
            current_route,
            {"job_id": "job-1", "model_id": "opencode-go/model-b"},
        )
        self.assertEqual(
            [item["model_id"] for item in ordered],
            ["opencode-go/model-b", "opencode-go/model-a"],
        )
        self.assertTrue(all(not item.get("resume_existing_job_only") for item in ordered))



    def test_resume_recovers_task_and_agent_hashes_from_authoritative_cli_job_record(self):
        from scripts.opencode_cli_runner import OpenCodeCLIClient

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = OpenCodeCLIClient()
            job_id = "cli-00000000000000000000000000000051"
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            artifact = root / ".worker_attempts" / "article.md" / "attempt-resume-001" / "article.md"
            artifact.parent.mkdir(parents=True)
            record = {
                "job_id": job_id,
                "role": "writer",
                "worker_slot": "writer_slot_1_scope",
                "model_id": "opencode-go/model-a",
                "input_signature": "input-signature",
                "attempt_id": "attempt-resume-001",
                "artifact_path": str(artifact.resolve()),
                "task_sha256": "a" * 64,
                "agent_policy_sha256": "b" * 64,
                "catalog_snapshot_sha256": "c" * 64,
                "catalog_fetched_at": "2026-12-02T10:00:00+08:00",
                "policy_fingerprint": "d" * 64,
            }
            paths["record"].write_text(json.dumps(record), encoding="utf-8")

            with patch.object(orchestrator.core, "CLIENT", client):
                identity = orchestrator._load_existing_cli_worker_identity(
                    str(root),
                    job_id,
                    role="writer",
                    worker_slot="writer_slot_1_scope",
                    model_id="opencode-go/model-a",
                    input_signature="input-signature",
                    artifact_path=artifact,
                )
            self.assertEqual(identity["task_sha256"], "a" * 64)
            self.assertEqual(identity["agent_policy_sha256"], "b" * 64)
            self.assertEqual(identity["attempt_id"], "attempt-resume-001")
            self.assertEqual(identity["catalog_snapshot_sha256"], "c" * 64)

    def test_resume_refuses_cli_job_identity_or_artifact_path_mismatch(self):
        from scripts.opencode_cli_runner import OpenCodeCLIClient

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = OpenCodeCLIClient()
            job_id = "cli-00000000000000000000000000000052"
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            artifact = root / ".worker_attempts" / "slot.md" / "attempt-002" / "slot.md"
            other_artifact = root / ".worker_attempts" / "slot.md" / "attempt-other" / "slot.md"
            record = {
                "job_id": job_id, "role": "translator",
                "worker_slot": "translator_chunk_1",
                "model_id": "opencode-go/model-a",
                "input_signature": "input-signature",
                "artifact_path": str(other_artifact.resolve()),
                "task_sha256": "a" * 64,
                "agent_policy_sha256": "b" * 64,
            }
            paths["record"].write_text(json.dumps(record), encoding="utf-8")
            with patch.object(orchestrator.core, "CLIENT", client):
                with self.assertRaisesRegex(RuntimeError, "artifact target differs"):
                    orchestrator._load_existing_cli_worker_identity(
                        str(root), job_id, role="translator",
                        worker_slot="translator_chunk_1",
                        model_id="opencode-go/model-a",
                        input_signature="input-signature",
                        artifact_path=artifact,
                    )

    def test_removed_model_job_can_resume_even_when_live_route_is_empty(self):
        job = {
            "job_id": "already-submitted",
            "model_id": "opencode-go/removed-model",
            "authorization_context": {"catalog_snapshot_sha256": "previous"},
        }
        ordered = orchestrator._prioritize_existing_job_for_resume([], job)
        self.assertEqual(len(ordered), 1)
        self.assertEqual(ordered[0]["model_id"], "opencode-go/removed-model")
        self.assertTrue(ordered[0]["resume_existing_job_only"])
        self.assertEqual(
            orchestrator._prioritize_existing_job_for_resume([], None),
            [],
        )



if __name__ == "__main__":
    unittest.main()
