from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import opencode_cli_runner as runner


class DispatchModelWhitelistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        agent_dir = self.root / ".opencode" / "agents"
        agent_dir.mkdir(parents=True, exist_ok=True)
        for agent_id in {runner.AGENT_ID, runner.TRANSLATOR_AGENT_ID}:
            agent_file = agent_dir / f"{agent_id}.md"
            agent_file.write_text(
                "---\nname: test\n---\nRestricted worker.\n",
                encoding="utf-8",
            )
        self.cli_runner = runner.OpenCodeCLIClient()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_dispatch_rejects_ids_outside_central_role_route_before_cli(self):
        blocked_models = (
            "gpt-4o",
            "openai/not-in-route",
            "anthropic/not-in-route",
            "opencode-go/beam-free",
            "unknown-provider/model-x",
            "",
        )
        authorized = ("openai/gpt-vision", "anthropic/claude-haiku")
        routes = {"translator": [{"model_id": item} for item in authorized]}
        for model_id in blocked_models:
            with self.subTest(model_id=model_id):
                with (
                    patch.object(runner, "load_runtime_model_routes", return_value=(None, {}, routes)),
                    patch.object(runner, "resolve_cli", return_value="opencode"),
                    patch.object(runner, "_validate_worker_agent", return_value="sha256"),
                    patch.object(self.cli_runner, "_find_active_worker", return_value={"job_id": "existing"}) as mock_find,
                    patch.object(runner.subprocess, "Popen") as mock_popen,
                ):
                    with self.assertRaises(ValueError):
                        self.cli_runner.start_worker(
                            raw_root=str(self.root),
                            role="translator",
                            task="translate chunk",
                            model_id=model_id,
                            worker_slot="chunk_1",
                        )
                    mock_popen.assert_not_called()
                    mock_find.assert_not_called()

    def test_dispatch_passes_exact_authorized_provider_qualified_id_to_cli(self):
        allowed_models = (
            "openai/gpt-vision",
            "anthropic/claude-haiku",
            "opencode-go/beam-free",
        )
        for model_id in allowed_models:
            with self.subTest(model_id=model_id):
                mock_proc = MagicMock()
                mock_proc.pid = 12345
                mock_proc.poll.return_value = None
                routes = {"translator": [{"model_id": model_id}]}
                with (
                    patch.object(runner, "load_runtime_model_routes", return_value=(None, {}, routes)),
                    patch.object(runner, "resolve_cli", return_value="opencode"),
                    patch.object(runner, "_validate_worker_agent", return_value="sha256"),
                    patch.object(self.cli_runner, "_find_active_worker", return_value=None),
                    patch.object(runner.subprocess, "Popen", return_value=mock_proc) as mock_popen,
                ):
                    result = self.cli_runner.start_worker(
                        raw_root=str(self.root),
                        role="translator",
                        task="translate chunk",
                        model_id=model_id,
                        worker_slot="chunk_1",
                    )
                self.assertEqual(mock_popen.call_count, 1)
                self.assertIn(model_id, mock_popen.call_args[0][0])
                self.assertTrue(result["job_id"].startswith("cli-"))


    def test_explicit_authorization_context_is_shared_without_a_second_route_load(self):
        model_id = "opencode-go/test-free"
        context = {
            "role": "translator",
            "allowed_model_ids": [model_id],
            "allowed_paid_model_ids": [],
            "allowed_model_pricing": [{
                "model_id": model_id, "pricing_class": "free", "estimated_cost_usd": 0.0,
                "input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0,
            }],
            "catalog_snapshot_sha256": "a" * 64,
            "catalog_fetched_at": "2026-12-02T10:00:00+08:00",
            "policy_fingerprint": "b" * 64,
            "paid_fallback_enabled": False,
            "role_paid_fallback_enabled": False,
            "unknown_price_policy": "exclude",
            "allow_over_limit": False,
        }
        with (
            patch.object(runner, "load_runtime_model_routes", side_effect=AssertionError("route must not be reloaded")),
            patch.object(runner, "resolve_cli", return_value="opencode"),
            patch.object(runner, "_validate_worker_agent", return_value="agent-policy-sha"),
            patch.object(self.cli_runner, "_find_active_worker", return_value=None),
            patch.object(runner, "run_supervised_cli_job", return_value={"supervisor_pid": 12345}),
            patch.object(runner, "_process_start_token", return_value="supervisor:12345"),
        ):
            result = self.cli_runner.start_worker(
                raw_root=str(self.root),
                role="translator",
                task="translate chunk",
                model_id=model_id,
                worker_slot="chunk_1",
                attempt_id="attempt-unique-001",
                authorization_context=context,
            )
        self.assertEqual(result["state"], "running")
        job_paths = self.cli_runner._job_paths(self.root, result["job_id"])
        record = json.loads(job_paths["record"].read_text(encoding="utf-8"))
        self.assertEqual(record["attempt_id"], "attempt-unique-001")
        self.assertEqual(record["catalog_snapshot_sha256"], context["catalog_snapshot_sha256"])
        self.assertEqual(record["policy_fingerprint"], context["policy_fingerprint"])
        self.assertEqual(record["task_sha256"], hashlib.sha256(b"translate chunk").hexdigest())
        self.assertEqual(record["agent_policy_sha256"], "agent-policy-sha")
        self.assertEqual(result["task_sha256"], record["task_sha256"])
        self.assertEqual(result["agent_policy_sha256"], record["agent_policy_sha256"])

    def test_explicit_stale_authorization_rejects_before_job_or_process_creation(self):
        context = {
            "role": "translator",
            "allowed_model_ids": ["openai/authorized-model"],
            "allowed_paid_model_ids": [],
            "allowed_model_pricing": [{
                "model_id": "openai/authorized-model", "pricing_class": "free", "estimated_cost_usd": 0.0,
                "input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0,
            }],
            "catalog_snapshot_sha256": "a" * 64,
            "catalog_fetched_at": "2026-12-02T10:00:00+08:00",
            "policy_fingerprint": "b" * 64,
            "paid_fallback_enabled": False,
            "role_paid_fallback_enabled": False,
            "unknown_price_policy": "exclude",
            "allow_over_limit": False,
        }
        with (
            patch.object(runner, "load_runtime_model_routes", side_effect=AssertionError("route must not be reloaded")),
            patch.object(runner, "resolve_cli", return_value="opencode"),
            patch.object(runner, "_validate_worker_agent", return_value="agent-policy-sha"),
            patch.object(self.cli_runner, "_find_active_worker") as mock_find,
            patch.object(runner, "run_supervised_cli_job") as mock_supervisor,
        ):
            with self.assertRaises(runner.ModelNotAuthorizedError) as raised:
                self.cli_runner.start_worker(
                    raw_root=str(self.root),
                    role="translator",
                    task="translate chunk",
                    model_id="opencode-go/not-authorized",
                    worker_slot="chunk_1",
                    authorization_context=context,
                )
        self.assertEqual(raised.exception.code, "MODEL_NOT_AUTHORIZED_PRE_SUBMISSION")
        self.assertFalse(raised.exception.job_created)
        self.assertFalse(raised.exception.subprocess_started)
        mock_find.assert_not_called()
        mock_supervisor.assert_not_called()
        self.assertFalse((self.root / "data" / "runtime" / "opencode" / "cli_jobs").exists())



    def test_allow_over_limit_requires_the_same_explicit_policy_snapshot(self):
        model_id = "opencode-go/test-free"
        context = {
            "role": "translator",
            "allowed_model_ids": [model_id],
            "allowed_paid_model_ids": [],
            "allowed_model_pricing": [{
                "model_id": model_id, "pricing_class": "free", "estimated_cost_usd": 0.0,
                "input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0,
            }],
            "catalog_snapshot_sha256": "a" * 64,
            "catalog_fetched_at": "2026-12-02T10:00:00+08:00",
            "policy_fingerprint": "b" * 64,
            "paid_fallback_enabled": False,
            "role_paid_fallback_enabled": False,
            "unknown_price_policy": "exclude",
            "allow_over_limit": False,
        }
        with (
            patch.object(runner, "load_runtime_model_routes", side_effect=AssertionError("route must not be reloaded")),
            patch.object(runner, "resolve_cli", return_value="opencode"),
            patch.object(runner, "_validate_worker_agent", return_value="agent-policy-sha"),
            patch.object(self.cli_runner, "_find_active_worker") as mock_find,
            patch.object(runner, "run_supervised_cli_job") as mock_supervisor,
        ):
            with self.assertRaisesRegex(
                runner.ModelNotAuthorizedError,
                "allow_over_limit_not_authorized_by_pinned_policy_snapshot",
            ):
                self.cli_runner.start_worker(
                    raw_root=str(self.root), role="translator", task="translate",
                    model_id=model_id, worker_slot="chunk_1", allow_over_limit=True,
                    authorization_context=context,
                )
        mock_find.assert_not_called()
        mock_supervisor.assert_not_called()
        self.assertFalse((self.root / "data" / "runtime" / "opencode" / "cli_jobs").exists())



if __name__ == "__main__":
    unittest.main()
