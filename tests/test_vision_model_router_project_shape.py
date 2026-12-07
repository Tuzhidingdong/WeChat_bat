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

    def test_example_policy_prioritizes_nvidia_free_models_first(self):
        import json
        from pathlib import Path

        policy_path = Path(__file__).resolve().parents[1] / "config" / "opencode_models_policy.example.json"
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        ranked = rank_models(
            [
                _project_model("opencode-go", "beam-contributor"),
                _project_model("nvidia", "mistralai/mistral-large-4-1t-a52b"),
                _project_model("nvidia", "stepfun-ai/step-5-preview"),
            ],
            role="translator",
            policy=policy,
        )
        self.assertEqual(
            [item["model_id"] for item in ranked],
            [
                "nvidia/stepfun-ai/step-5-preview",
                "nvidia/mistralai/mistral-large-4-1t-a52b",
                "opencode-go/beam-contributor",
            ],
        )
        for role_cfg in (policy.get("roles") or {}).values():
            preferred = role_cfg.get("preferred_model_ids") or []
            self.assertNotIn("nvidia/moonshotai/kimi-k3.1-pro", preferred)
            self.assertNotIn("nvidia/z-ai/glm-5.3-flash", preferred)
            self.assertNotIn("nvidia/nvidia/nemotron-3-ultra-550b-a55b", preferred)

    def test_nvidia_provider_bypasses_global_rpm_throttle(self):
        from unittest.mock import patch
        from scripts import worker_orchestrator

        with patch.object(worker_orchestrator, "_DISPATCH_HISTORY", worker_orchestrator.deque()), \
             patch.object(worker_orchestrator, "_LAST_WORKER_DISPATCH_MONO", 0.0), \
             patch.object(worker_orchestrator, "_COOLDOWN_UNTIL_MONO", 0.0), \
             patch.object(worker_orchestrator, "_MODEL_UNAVAILABLE_UNTIL", {}), \
             patch.object(worker_orchestrator.time, "sleep", side_effect=AssertionError("should not sleep")) as _sleep:
            # Force 4 consecutive dispatches to nvidia/ with min_interval=0; must not trigger global 3-RPM sleep.
            with patch.dict("os.environ", {"WECHAT_WORKER_DISPATCH_INTERVAL": "0", "WECHAT_WORKER_MAX_RPM": "3"}):
                for _ in range(4):
                    slept = worker_orchestrator._throttle_worker_dispatch(
                        payload_chars=3000,
                        force=True,
                        cross_process=False,
                        model_id="nvidia/stepfun-ai/step-5-preview",
                        role="translator",
                    )
                    self.assertEqual(slept, 0.0)

    def test_terminal_event_error_detects_region_403_hang(self):
        from scripts.opencode_cli_runner import _terminal_event_error

        err = _terminal_event_error([
            {"type": "step_start"},
            {
                "type": "error",
                "error": {
                    "type": "provider.auth",
                    "status": 403,
                    "data": {"message": 'RegionError: "This model is not available in your country"'},
                },
            },
        ])
        self.assertIsNotNone(err)
        self.assertIn("RegionError", err)

    def test_worker_activity_tracker_respects_progress_and_detects_idle_stall(self):
        import tempfile
        from pathlib import Path
        from scripts.worker_orchestrator import _WorkerActivityTracker

        with tempfile.TemporaryDirectory() as tmp:
            job_id = "cli-test-stall-1"
            events_path = Path(tmp) / "data" / "runtime" / "opencode" / "cli_jobs" / job_id / "events.jsonl"
            events_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path = Path(tmp) / "out.md"

            tracker = _WorkerActivityTracker(
                project_root=tmp,
                job_id=job_id,
                artifact_path=artifact_path,
                first_event_stall_seconds=180.0,
                idle_stall_seconds=240.0,
                max_wall_seconds=900.0,
            )
            t0 = tracker.started_mono
            self.assertIsNone(tracker.check_stall(now=t0 + 100.0))

            # Writing an event resets inactivity even past 180s first-event window.
            events_path.write_text('{"type":"step_start"}\n', encoding="utf-8")
            self.assertIsNone(tracker.check_stall(now=t0 + 170.0))

            # Another event 200s later keeps it alive (healthy slow worker).
            events_path.write_text('{"type":"step_start"}\n{"type":"text","text":"ok"}\n', encoding="utf-8")
            self.assertIsNone(tracker.check_stall(now=t0 + 370.0))

            # Complete silence for 250s after last activity triggers idle stall.
            stalled = tracker.check_stall(now=t0 + 620.0)
            self.assertIsNotNone(stalled)
            self.assertIn("WORKER_STALLED_IDLE", stalled)

    def test_v244_empty_standalone_catalog_falls_back_to_non_standalone(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from scripts.opencode_model_catalog import load_model_catalog

        calls = []

        def runner(executable, arguments, timeout, cwd):
            calls.append(list(arguments))
            if "--standalone" in arguments:
                return subprocess.CompletedProcess(
                    args=[executable, *arguments],
                    returncode=0,
                    stdout=json.dumps({"location": {"directory": str(cwd)}, "data": []}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                args=[executable, *arguments],
                returncode=0,
                stdout=json.dumps({
                    "location": {"directory": str(cwd)},
                    "data": [{
                        "id": "stepfun-ai/step-5-preview",
                        "providerID": "nvidia",
                        "type": "chat",
                        "status": "active",
                        "enabled": True,
                        "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
                        "limit": {"context": 128000, "output": 8192},
                    }],
                }),
                stderr="",
            )

        with tempfile.TemporaryDirectory() as tmp:
            snap = load_model_catalog(
                Path(tmp) / "models.json",
                project_root=Path(tmp),
                cli_executable="opencode-cli.exe",
                cli_runner=runner,
            )
            self.assertEqual(snap.source, "live")
            self.assertEqual(len(snap.models), 1)
            self.assertEqual(len(calls), 2)
            self.assertIn("--standalone", calls[0])
            self.assertNotIn("--standalone", calls[1])

    def test_custom_caller_attempt_id_does_not_trigger_supervisor_mismatch(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts import opencode_cli_runner as cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_id = "cli-" + "a" * 32
            job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
            job_dir.mkdir(parents=True)
            events_path = job_dir / "events.jsonl"
            events_path.write_text("", encoding="utf-8")
            (job_dir / "job.json").write_text(json.dumps({
                "job_id": job_id,
                "role": "translator",
                "worker_slot": "translator_body_1_test",
                "model_id": "nvidia/stepfun-ai/step-5-preview",
                "attempt_id": "translator_logical_attempt_1",
                "input_signature": "sig-1",
                "task_sha256": "task-1",
                "agent_policy_sha256": "agent-1",
                "artifact_path": None,
                "result_path": None,
                "created_at": "2026-12-04T12:00:00+00:00",
                "events_path": str(events_path.resolve()),
                "state": "running",
                "pid": None,
                "supervisor_pid": None,
                "process_start_token": None,
                "exit_code": None,
                "requested_session_id": None,
            }), encoding="utf-8")
            (job_dir / f"{job_id}.supervisor.json").write_text(json.dumps({
                "schema_version": 3,
                "job_id": job_id,
                "attempt_id": job_id,
                "chunk_id": job_id,
                "supervisor_pid": 0,
                "child_pid": 0,
                "supervisor_start_token": None,
                "child_start_token": None,
                "remote_state": "failed",
                "local_state": "terminal_failure",
                "child_exit_code": 1,
                "output_path": str(events_path.resolve()),
                "updated_at": "2026-12-04T12:00:00+00:00",
            }), encoding="utf-8")
            with patch.object(cli, "_list_job_processes", return_value={}):
                obs = cli.inspect_cli_job_lifecycle(root, job_id)
            self.assertNotEqual(obs.get("state"), "PROCESS_IDENTITY_UNKNOWN", f"obs={obs}")
            self.assertNotEqual(obs.get("reason"), "supervisor_attempt_id_mismatch")

    def test_spawn_detached_supervisor_passes_safe_path_and_env(self):
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts.local_worker_supervisor import spawn_detached_supervisor

        captured = {}

        class _DummyProc:
            pid = 12345

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            return _DummyProc()

        with tempfile.TemporaryDirectory() as tmp:
            with patch("scripts.local_worker_supervisor.subprocess.Popen", side_effect=fake_popen):
                pid = spawn_detached_supervisor(
                    state_dir=Path(tmp),
                    chunk_id="cli-1",
                    attempt_id="cli-1",
                    job_id="cli-1",
                    output_path=Path(tmp) / "events.jsonl",
                    child_cmd=["opencode-cli.exe", "run"],
                    env={"PWD": tmp, "NO_COLOR": "1"},
                )
        self.assertEqual(pid, 12345)
        if sys.version_info >= (3, 11):
            self.assertIn("-P", captured["cmd"][:3])
        self.assertEqual(captured["kwargs"].get("env"), {"PWD": tmp, "NO_COLOR": "1"})
        import os
        import subprocess as _sp
        if os.name == "nt":
            flags = captured["kwargs"].get("creationflags", 0)
            self.assertTrue(flags & getattr(_sp, "CREATE_NO_WINDOW", 0x08000000))
            self.assertFalse(flags & getattr(_sp, "DETACHED_PROCESS", 0x00000008))

    def test_supervisor_cli_main_spawns_child_with_create_no_window_on_windows(self):
        import os
        import subprocess as _sp
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts import local_worker_supervisor as lws

        captured = {}

        class _DummyChild:
            pid = 54321

            def wait(self):
                return 0

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            return _DummyChild()

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "events.jsonl"
            out_path.write_text("ok\n", encoding="utf-8")
            argv = [
                "local_worker_supervisor.py",
                "--state-dir", tmp,
                "--chunk-id", "cli-1",
                "--attempt-id", "cli-1",
                "--job-id", "cli-1",
                "--output-path", str(out_path),
                "--", "opencode-cli.exe", "run",
            ]
            with patch.object(sys, "argv", argv), \
                 patch("scripts.local_worker_supervisor.subprocess.Popen", side_effect=fake_popen), \
                 patch("scripts.local_worker_supervisor._process_start_token", return_value="windows:1"):
                lws._cli_main()
        if os.name == "nt":
            flags = captured["kwargs"].get("creationflags", 0)
            self.assertTrue(flags & getattr(_sp, "CREATE_NO_WINDOW", 0x08000000))

    def test_completed_refresh_with_artifact_path_persists_staging_without_name_error(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts import opencode_cli_runner as cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_id = "cli-" + "b" * 32
            job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
            job_dir.mkdir(parents=True)
            events_path = job_dir / "events.jsonl"
            events_path.write_text(
                json.dumps({
                    "type": "text",
                    "sessionID": "ses_test_artifact",
                    "part": {"id": "prt_1", "messageID": "msg_1", "type": "text", "text": "OK"},
                }) + "\n"
                + json.dumps({
                    "type": "step_finish",
                    "sessionID": "ses_test_artifact",
                    "part": {"id": "prt_2", "messageID": "msg_1", "type": "step-finish", "reason": "stop", "tokens": {"input": 10, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}},
                }) + "\n",
                encoding="utf-8",
            )
            artifact_path = root / "outputs" / "writer_attempt.md"
            (job_dir / "job.json").write_text(json.dumps({
                "job_id": job_id,
                "role": "writer",
                "worker_slot": "writer_slot_2",
                "model_id": "nvidia/stepfun-ai/step-5-preview",
                "attempt_id": "attempt_2",
                "input_signature": "sig-2",
                "task_sha256": "task-2",
                "agent_policy_sha256": "agent-2",
                "artifact_path": str(artifact_path.resolve()),
                "result_path": None,
                "created_at": "2026-12-04T12:00:00+00:00",
                "events_path": str(events_path.resolve()),
                "state": "running",
                "pid": None,
                "supervisor_pid": None,
                "process_start_token": None,
                "exit_code": None,
                "requested_session_id": None,
            }), encoding="utf-8")
            (job_dir / f"{job_id}.supervisor.json").write_text(json.dumps({
                "schema_version": 3,
                "job_id": job_id,
                "attempt_id": job_id,
                "chunk_id": job_id,
                "supervisor_pid": 0,
                "child_pid": 0,
                "supervisor_start_token": None,
                "child_start_token": None,
                "remote_state": "completed",
                "local_state": "result_collected",
                "child_exit_code": 0,
                "output_path": str(events_path.resolve()),
                "updated_at": "2026-12-04T12:00:05+00:00",
            }), encoding="utf-8")

            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "_pid_running", return_value=False):
                _paths, record = client._refresh(root, job_id)
            from scripts.worker_artifacts import worker_artifact_paths
            self.assertEqual(record.get("state"), "completed")
            self.assertTrue(worker_artifact_paths(artifact_path)["staging"].is_file())

    def test_multi_slash_nvidia_models_pass_authorization_context_and_cli_validation(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts.opencode_model_catalog import ModelCatalogSnapshot, is_valid_qualified_model_id
        from scripts.opencode_model_router import build_model_authorization_context
        from scripts import opencode_cli_runner as cli

        for valid_id in (
            "opencode-go/iceman-contributor-free",
            "nvidia/stepfun-ai/step-5-preview",
            "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
        ):
            self.assertTrue(is_valid_qualified_model_id(valid_id), valid_id)

        for invalid_id in ("", "no-slash", "/leading", "trailing/", "a//b", "a b", "a/../b"):
            self.assertFalse(is_valid_qualified_model_id(invalid_id), invalid_id)

        snapshot = ModelCatalogSnapshot(
            models=[],
            source="live",
            fetched_at="2026-12-05T00:00:00+00:00",
            attempted_at="2026-12-05T00:00:00+00:00",
            snapshot_sha256="snap-sha",
        )
        candidates = [
            {
                "model_id": "nvidia/stepfun-ai/step-5-preview",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
                "prices_per_million_tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
            },
            {
                "model_id": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
                "prices_per_million_tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
            },
            {
                "model_id": "opencode-go/iceman-contributor-free",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
                "prices_per_million_tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
            },
        ]
        auth_ctx = build_model_authorization_context(
            snapshot=snapshot,
            policy={"paid_fallback_enabled": False, "unknown_price_policy": "exclude", "roles": {"writer": {}}},
            role="writer",
            candidates=candidates,
            policy_fingerprint="policy-fp",
        )
        self.assertIn("nvidia/stepfun-ai/step-5-preview", auth_ctx.allowed_model_ids)
        self.assertIn("nvidia/nvidia/nemotron-3.5-lightning-30b-a3b", auth_ctx.allowed_model_ids)
        self.assertEqual(len(auth_ctx.allowed_model_ids), 3)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent_dir = root / ".opencode" / "agents"
            agent_dir.mkdir(parents=True)
            (agent_dir / f"{cli.AGENT_ID}.md").write_text("agent", encoding="utf-8")

            client = cli.OpenCodeCLIClient()
            with (
                patch.object(cli, "resolve_cli", return_value="opencode-cli.exe"),
                patch.object(cli, "_validate_worker_agent", return_value="agent-sha"),
                patch.object(client, "_find_active_worker", side_effect=RuntimeError("reached_past_auth")),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    client.start_worker(
                        raw_root=str(root),
                        role="writer",
                        worker_slot="writer_slot_1",
                        model_id="nvidia/stepfun-ai/step-5-preview",
                        task="Write article",
                        attempt_id="attempt_1",
                        input_signature="sig_1",
                        authorization_context=auth_ctx.to_dict(),
                    )
                self.assertEqual(str(ctx.exception), "reached_past_auth")


if __name__ == "__main__":
    unittest.main()