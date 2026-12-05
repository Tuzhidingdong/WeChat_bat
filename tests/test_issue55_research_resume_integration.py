from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import opencode_cli_runner
from scripts.opencode_cli_runner import OpenCodeCLIClient
from scripts.opencode_model_router import build_model_authorization_context
from scripts.run_autonomous import _resolve_resume_run_arg
from scripts.worker_artifacts import (
    consume_worker_artifact,
    prepare_worker_artifact,
    promote_worker_artifact,
    worker_artifact_is_usable,
    worker_attempt_output_path,
    worker_artifact_identity_from_job,
)
from scripts.worker_lifecycle import ACTION_RETRY_NEW_ATTEMPT, reconcile_chunk_intent


class Issue55ResearchResumeIntegrationTests(unittest.TestCase):
    def test_existing_pipeline_manifest_reconciles_dead_job_then_promotes_new_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pipeline_run_id = "20261201T093908-523ab243"
            controller_run_id = "20261201T093910-controller"
            run_dir = root / "2026-12-01" / controller_run_id
            run_dir.mkdir(parents=True)
            (run_dir / "controller_manifest.json").write_text(json.dumps({
                "controller_run_id": controller_run_id,
                "accounts": {
                    "research_subscription": {"pipeline_run_id": pipeline_run_id}
                },
            }), encoding="utf-8")
            self.assertEqual(_resolve_resume_run_arg(pipeline_run_id, root), run_dir.resolve())

            old_job_id = "cli-" + "b" * 32
            old_job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / old_job_id
            old_job_dir.mkdir(parents=True)
            old_events = old_job_dir / "events.jsonl"
            old_events_raw = (
                json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}}) + "\n"
                + json.dumps({"type": "step_finish", "part": {"reason": "tool-calls"}}) + "\n"
            ).encode("utf-8")
            old_events.write_bytes(old_events_raw)
            formal_output = run_dir / "body_0006.zh.md"
            old_record = {
                "schema_version": 1,
                "job_id": old_job_id,
                "role": "translator",
                "worker_slot": "translator_body_6",
                "model_id": "opencode/seaglass-alpha-free",
                "input_signature": "body-0006-input-sha",
                "task_sha256": "1" * 64,
                "agent_policy_sha256": "2" * 64,
                "artifact_path": str(formal_output),
                "result_path": None,
                "events_path": str(old_events.resolve()),
                "state": "outcome_unknown",
                "created_at": "2026-12-01T05:49:36+00:00",
                "pid": None,
                "supervisor_pid": None,
                "process_start_token": None,
                "exit_code": None,
                "session_id": None,
                "requested_session_id": None,
                "last_message_id": None,
                "attempt_id": old_job_id,
            }
            old_sidecar = {
                "schema_version": 2,
                "job_id": old_job_id,
                "chunk_id": old_job_id,
                "attempt_id": old_job_id,
                "supervisor_pid": None,
                "child_pid": None,
                "child_exit_code": None,
                "remote_state": "unknown",
                "local_state": "outcome_unknown",
                "output_path": str(old_events.resolve()),
                "updated_at": "2026-12-01T05:50:00+00:00",
            }
            (old_job_dir / "job.json").write_text(json.dumps(old_record), encoding="utf-8")
            (old_job_dir / f"{old_job_id}.supervisor.json").write_text(json.dumps(old_sidecar), encoding="utf-8")

            with (
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                decision = reconcile_chunk_intent(
                    record=old_record,
                    project_root=root,
                    worker_slot="translator_body_6",
                    client=None,
                )
            self.assertEqual(decision.action, ACTION_RETRY_NEW_ATTEMPT)
            retired = json.loads((old_job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(retired["state"], "interrupted")
            self.assertTrue((old_job_dir / "reconciliation.json").is_file())

            model_id = "opencode/seaglass-alpha-free"
            snapshot = SimpleNamespace(
                snapshot_sha256="catalog-sha",
                fetched_at="2026-12-02T09:00:00+08:00",
            )
            candidates = [{
                "model_id": model_id,
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
                "prices_per_million_tokens": {
                    "input": 0.0,
                    "output": 0.0,
                    "cache_read": 0.0,
                    "cache_write": 0.0,
                },
            }]
            policy = {
                "paid_fallback_enabled": False,
                "unknown_price_policy": "exclude",
                "allow_over_limit": False,
                "roles": {"translator": {"allowed_model_ids": [model_id]}},
            }
            auth = build_model_authorization_context(
                snapshot, policy, "translator", candidates, "policy-fingerprint"
            ).to_dict()

            agent_dir = root / ".opencode" / "agents"
            agent_dir.mkdir(parents=True)
            (agent_dir / "wechat-translator.md").write_text("fixture", encoding="utf-8")
            client = OpenCodeCLIClient()
            attempt_id = "att-issue55-integration-001"
            attempt_output = worker_attempt_output_path(formal_output, attempt_id)

            with (
                patch("scripts.opencode_cli_runner.resolve_cli", return_value="opencode"),
                patch("scripts.opencode_cli_runner._validate_worker_agent", return_value="agent-policy-sha"),
                patch("scripts.opencode_cli_runner.run_supervised_cli_job", return_value={"supervisor_pid": 12345}),
                patch("scripts.opencode_cli_runner._process_start_token", return_value="windows:fixture-process"),
                patch("scripts.opencode_cli_runner._list_job_processes", return_value={}),
                patch("scripts.opencode_cli_runner._pid_running", return_value=False),
            ):
                started = client.start_worker(
                    raw_root=str(root),
                    role="translator",
                    task="Translate the same existing body_0006 input.",
                    model_id=model_id,
                    worker_slot="translator_body_6",
                    artifact_path=str(attempt_output),
                    input_signature="body-0006-input-sha",
                    attempt_id=attempt_id,
                    authorization_context=auth,
                    allow_over_limit=False,
                )

            self.assertEqual(started["state"], "running")
            self.assertNotEqual(started["job_id"], old_job_id)
            new_job_path = client._job_paths(root, started["job_id"])["record"]
            new_job = json.loads(new_job_path.read_text(encoding="utf-8"))
            self.assertEqual(new_job["attempt_id"], attempt_id)
            self.assertEqual(new_job["authorization_context"], auth)
            self.assertEqual(new_job["model_id"], model_id)

            identity = worker_artifact_identity_from_job(new_job)
            translated = "# Simulated translation\nThe result belongs to one isolated attempt.\n"
            prepare_worker_artifact(
                attempt_output,
                content=translated,
                role="translator",
                model_id=model_id,
                input_signature="body-0006-input-sha",
                identity=identity,
            )
            receipt = consume_worker_artifact(
                attempt_output,
                role="translator",
                model_id=model_id,
                input_signature="body-0006-input-sha",
                job_id=started["job_id"],
                remote_job_state="completed",
                expected_identity=identity,
            )
            self.assertTrue(worker_artifact_is_usable(
                receipt,
                content_valid=True,
                output_sha256=receipt["output_sha256"],
                remote_job_state="completed",
            ))
            promoted = promote_worker_artifact(
                attempt_output,
                formal_output,
                receipt=receipt,
                expected_identity=identity,
            )
            self.assertTrue(promoted["promoted"])
            self.assertEqual(formal_output.read_text(encoding="utf-8"), translated)
            self.assertEqual(promoted["job_id"], started["job_id"])
            self.assertEqual(promoted["attempt_id"], attempt_id)


if __name__ == "__main__":
    unittest.main()
