from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner as cli


def _write_worker_agent(root: Path, rules=None) -> Path:
    selected = cli._EXPECTED_AGENT_RULES if rules is None else tuple(rules)
    agent = root / ".opencode" / "agents" / "wechat-worker.md"
    agent.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = [
        "---",
        "description: test fixture",
        "mode: primary",
        "permissions:",
    ]
    for action, resource, effect in selected:
        frontmatter.extend([
            f'  - action: "{action}"',
            f'    resource: "{resource}"',
            f"    effect: {effect}",
        ])
    frontmatter.extend(["---", "Read-only test worker."])
    agent.write_text("\n".join(frontmatter) + "\n", encoding="utf-8")
    return agent


def _debug_config_entries(info):
    """Mirror OpenCode debug config output: ordered Config.Entry documents."""
    return [{"type": "document", "path": "<test-config>", "info": info}]


def _write_cli_job_record(
    root: Path,
    *,
    job_id: str,
    role: str = "writer",
    worker_slot: str = "writer_slot_1",
    model_id: str = "opencode-go/kimi-k3",
    task: str = "Write one complete article.",
    input_signature: str = "input-sha",
    state: str = "running",
    artifact_path: str | None = None,
    result_path: str | None = None,
) -> Path:
    client = cli.OpenCodeCLIClient()
    paths = client._job_paths(root, job_id)
    paths["directory"].mkdir(parents=True, exist_ok=True)
    paths["record"].write_text(json.dumps({
        "job_id": job_id,
        "role": role,
        "worker_slot": worker_slot,
        "model_id": model_id,
        "input_signature": input_signature,
        "task_sha256": cli._sha256(task.encode("utf-8")),
        "artifact_path": str(Path(artifact_path).resolve()) if artifact_path else None,
        "result_path": str(Path(result_path).resolve()) if result_path else None,
        "state": state,
        "agent_policy_sha256": cli._validate_worker_agent(
            root / ".opencode" / "agents" / "wechat-worker.md"
        ),
        "pid": 45123,
        "process_start_token": "test:123",
        "exit_code": None,
        "session_id": None,
        "usage": {},
    }), encoding="utf-8")
    return paths["record"]


class OpenCodeCliAdapterTests(unittest.TestCase):
    def setUp(self):
        role_routes = {
            role: [{"model_id": "opencode-go/kimi-k3"}, {"model_id": "openai/gpt-test"}]
            for role in ("translator", "writer", "reviewer", "recovery", "classification")
        }
        self._route_patch = patch.object(
            cli, "load_runtime_model_routes", return_value=(None, {}, role_routes)
        )
        self._route_patch.start()
        self.addCleanup(self._route_patch.stop)

    def test_capture_pins_pwd_to_requested_working_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.dict(cli.os.environ, {"PWD": "Z:\\\\stale\\\\workspace"}), \
                 patch.object(
                     cli.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess([], 0, "{}", ""),
                 ) as run:
                cli._run_capture("/fake/opencode.exe", ["session", "export", "ses_test"], cwd=root)
            self.assertEqual(run.call_args.kwargs["cwd"], str(root))
            self.assertEqual(run.call_args.kwargs["env"]["PWD"], str(root.resolve()))

    def test_policy_preflight_ignores_inherited_permission_override(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.dict(cli.os.environ, {
                "OPENCODE_PERMISSION": '{"shell":"allow"}',
                "PWD": "Z:\\\\stale\\\\workspace",
            }), patch.object(
                cli.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "{}", ""),
            ) as run:
                cli._run_capture(
                    "/fake/opencode.exe",
                    ["debug", "--standalone", "config"],
                    cwd=root,
                    extra_env={"OPENCODE_CONFIG_CONTENT": json.dumps(cli._worker_permission_config())},
                )
            environment = run.call_args.kwargs["env"]
            self.assertNotIn("OPENCODE_PERMISSION", environment)
            self.assertEqual(environment["PWD"], str(root.resolve()))

    def test_model_ids_require_exact_provider_qualified_role_authorization(self):
        self.assertEqual(
            cli.cli_model_id("openai/gpt-test", ("openai/gpt-test",)),
            "openai/gpt-test",
        )
        with self.assertRaisesRegex(ValueError, "not authorized"):
            cli.cli_model_id("openai/not-listed", ("openai/gpt-test",))
        with self.assertRaisesRegex(ValueError, "provider-qualified"):
            cli.cli_model_id("kimi-k3", ("opencode-go/kimi-k3",))
        with self.assertRaisesRegex(ValueError, "empty"):
            cli.cli_model_id("", ("openai/gpt-test",))

    def test_preflight_uses_existing_cli_without_provider_specific_auth_probe(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            calls = []

            def capture(_exe, args, timeout=30, cwd=None, extra_env=None):
                calls.append((args, cwd, extra_env))
                if args == ["--version"]:
                    return subprocess.CompletedProcess(args, 0, "2.2.5\n", "")
                if args == ["run", "--help"]:
                    help_text = "--format --model --agent --file --standalone"
                    return subprocess.CompletedProcess(args, 0, help_text, "")
                if args == ["session", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "session commands: list export import --standalone", "")
                if args == ["debug", "--standalone", "config"]:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps(_debug_config_entries(cli._worker_permission_config())), ""
                    )
                raise AssertionError(f"Unexpected CLI call: {args}")

            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=capture):
                report = cli.preflight(root)

            self.assertEqual(report["version"], "2.2.5")
            self.assertEqual(report["model_catalog"], "project_effective_provider_registry")
            self.assertTrue(report["standalone"])
            self.assertEqual([item[0] for item in calls], [
                ["--version"], ["run", "--help"], ["session", "--help"],
                ["debug", "--standalone", "config"]
            ])
            self.assertEqual(Path(calls[-1][1]).resolve(), root.resolve())

    def test_preflight_verifies_resolved_read_only_permissions_without_logging_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            calls = []

            def capture(_exe, args, timeout=30, cwd=None, extra_env=None):
                calls.append((args, cwd, extra_env))
                if args == ["--version"]:
                    return subprocess.CompletedProcess(args, 0, "2.2.5", "")
                if args == ["run", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "--format --model --agent --file --standalone", "")
                if args == ["session", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "session commands: list export", "")
                if args == ["debug", "--standalone", "config"]:
                    self.assertEqual(Path(cwd).resolve(), root.resolve())
                    supplied = json.loads(extra_env["OPENCODE_CONFIG_CONTENT"])
                    self.assertEqual(supplied, cli._worker_permission_config())
                    return subprocess.CompletedProcess(args, 0, json.dumps(_debug_config_entries(supplied)), "")
                raise AssertionError(f"Unexpected CLI call: {args}")

            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=capture):
                report = cli.preflight(root)
            self.assertEqual(report["model_catalog"], "project_effective_provider_registry")
            self.assertEqual([item[0] for item in calls][-1:], [
                ["debug", "--standalone", "config"]
            ])

    def test_preflight_fails_closed_when_resolved_permissions_are_modified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)

            def capture(_exe, args, timeout=30, cwd=None, extra_env=None):
                if args == ["--version"]:
                    return subprocess.CompletedProcess(args, 0, "2.2.5", "")
                if args == ["run", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "--format --model --agent --file --standalone", "")
                if args == ["session", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "session commands: list export", "")
                if args == ["debug", "--standalone", "config"]:
                    changed = cli._worker_permission_config()
                    changed["permissions"].append({"action": "shell", "resource": "*", "effect": "allow"})
                    return subprocess.CompletedProcess(args, 0, json.dumps(_debug_config_entries(changed)), "")
                raise AssertionError(f"Unexpected CLI call: {args}")

            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=capture):
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "resolved permissions"):
                    cli.preflight(root)

    def test_preflight_requires_session_export_for_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            calls = []

            def capture(_exe, args, timeout=30, cwd=None):
                calls.append(args)
                if args == ["--version"]:
                    return subprocess.CompletedProcess(args, 0, "2.2.5", "")
                if args == ["run", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "--format --model --agent --file --standalone", "")
                if args == ["session", "--help"]:
                    return subprocess.CompletedProcess(args, 0, "session commands: list", "")
                raise AssertionError(f"Unexpected CLI call: {args}")

            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=capture):
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "does not advertise session export"):
                    cli.preflight(root)
            self.assertEqual(calls, [["--version"], ["run", "--help"], ["session", "--help"]])

    def test_preflight_rejects_unapproved_agent_frontmatter_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            agent = _write_worker_agent(root)
            content = agent.read_text(encoding="utf-8")
            content = content.replace(
                "mode: primary\n",
                "mode: primary\ntools:\n  grep: true\n",
                1,
            )
            agent.write_text(content, encoding="utf-8")
            outputs = [
                subprocess.CompletedProcess([], 0, "2.2.5", ""),
                subprocess.CompletedProcess([], 0, "--format --model --agent --file --standalone", ""),
                subprocess.CompletedProcess([], 0, "session commands: list export import", ""),
                subprocess.CompletedProcess([], 0, json.dumps(_debug_config_entries(cli._worker_permission_config())), ""),
            ]
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=outputs):
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "unapproved frontmatter field"):
                    cli.preflight(root)

    def test_preflight_rejects_unbounded_grep_permission(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root, cli._EXPECTED_AGENT_RULES + (("grep", "*", "allow"),))
            outputs = [
                subprocess.CompletedProcess([], 0, "2.2.5", ""),
                subprocess.CompletedProcess([], 0, "--format --model --agent --file --standalone", ""),
                subprocess.CompletedProcess([], 0, "session commands: list export import", ""),
                subprocess.CompletedProcess([], 0, json.dumps(_debug_config_entries(cli._worker_permission_config())), ""),
            ]
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_run_capture", side_effect=outputs):
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "approved read/glob-only policy"):
                    cli.preflight(root)


    def test_start_worker_launches_standalone_cli_and_persists_job_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            captured = {}

            class FakeProcess:
                pid = 45123
                def poll(self):
                    return None

            def fake_popen(command, **kwargs):
                captured["command"] = command
                captured["kwargs"] = kwargs
                return FakeProcess()

            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_process_start_token", return_value="test:123"), \
                 patch.object(cli, "_command", side_effect=lambda exe, args: [exe, *args]), \
                 patch.object(cli.subprocess, "Popen", side_effect=fake_popen):
                started = client.start_worker(
                    raw_root=str(root),
                    role="writer",
                    task="Write one complete article.",
                    model_id="opencode-go/kimi-k3",
                    worker_slot="writer_slot_1",
                    artifact_path=str(root / "slot1.md"),
                    input_signature="input-sha",
                )

            self.assertEqual(started["state"], "running")
            self.assertTrue(started["job_id"].startswith("cli-"))
            self.assertEqual(captured["kwargs"]["cwd"], str(root.resolve()))
            environment = captured["kwargs"]["env"]
            self.assertEqual(Path(environment["PWD"]).resolve(), root.resolve())
            enforced_config = json.loads(environment["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(
                enforced_config["permissions"],
                [
                    {"action": action, "resource": resource, "effect": effect}
                    for action, resource, effect in cli._EXPECTED_AGENT_RULES
                ],
            )
            command = captured["command"]
            self.assertIn("--standalone", command)
            self.assertIn("--format", command)
            self.assertIn("json", command)
            self.assertIn("--agent", command)
            self.assertIn("wechat-worker", command)
            self.assertIn("--model", command)
            self.assertIn("opencode-go/kimi-k3", command)
            self.assertNotIn("--archived", command)
            self.assertNotIn("shell", command)
            record = json.loads(
                (root / "data/runtime/opencode/cli_jobs" / started["job_id"] / "job.json")
                .read_text(encoding="utf-8")
            )
            self.assertEqual(record["pid"], 45123)
            self.assertEqual(record["process_start_token"], "test:123")
            self.assertEqual(record["input_signature"], "input-sha")
            self.assertEqual(record["state"], "running")

    def test_start_worker_recovers_exact_orphan_job_instead_of_dispatching_duplicate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            job_id = "cli-" + "1" * 32
            record_path = _write_cli_job_record(root, job_id=job_id)
            client = cli.OpenCodeCLIClient()
            record = json.loads(record_path.read_text(encoding="utf-8"))
            paths = client._job_paths(root, job_id)
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(client, "_refresh", return_value=(paths, record)), \
                 patch.object(cli.subprocess, "Popen") as popen:
                result = client.start_worker(
                    raw_root=str(root), role="writer",
                    task="Write one complete article.",
                    model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                    input_signature="input-sha",
                )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertEqual(result["job_id"], job_id)
            self.assertTrue(result["recovered_existing"])
            self.assertEqual(result["state"], "running")
            self.assertEqual(len(list((root / "data/runtime/opencode/cli_jobs").glob("*/job.json"))), 1)

    def test_start_worker_recovers_completed_orphan_job_before_dispatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            job_id = "cli-" + "5" * 32
            final_path = root / "slot1.md"
            from scripts.worker_artifacts import worker_artifact_paths
            staging = worker_artifact_paths(final_path)["staging"]
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_text("previously completed full article", encoding="utf-8")
            record_path = _write_cli_job_record(root, job_id=job_id, state="completed", artifact_path=str(final_path))
            record = json.loads(record_path.read_text(encoding="utf-8"))
            record["artifact_path"] = str(final_path.resolve())
            record_path.write_text(json.dumps(record), encoding="utf-8")
            client = cli.OpenCodeCLIClient()

            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                result = client.start_worker(
                    raw_root=str(root), role="writer",
                    task="Write one complete article.",
                    model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                    input_signature="input-sha", artifact_path=str(final_path),
                )

            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertEqual(result["job_id"], job_id)
            self.assertTrue(result["recovered_existing"])
            self.assertEqual(result["state"], "completed")
            self.assertEqual(len(list((root / "data/runtime/opencode/cli_jobs").glob("*/job.json"))), 1)

    def test_start_worker_blocks_changed_input_when_slot_has_unresolved_job(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            job_id = "cli-" + "2" * 32
            _write_cli_job_record(root, job_id=job_id)
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "different model/input/task/Agent-policy/output identity"):
                    client.start_worker(
                        raw_root=str(root), role="writer",
                        task="Changed article instructions.",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                        input_signature="input-sha",
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertEqual(len(list((root / "data/runtime/opencode/cli_jobs").glob("*/job.json"))), 1)

    def test_start_worker_blocks_recovery_when_agent_instructions_changed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            agent = _write_worker_agent(root)
            job_id = "cli-" + "6" * 32
            _write_cli_job_record(root, job_id=job_id)
            agent.write_text(
                agent.read_text(encoding="utf-8") + "\nAdditional instructions changed after dispatch.\n",
                encoding="utf-8",
            )
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "different model/input/task/Agent-policy/output identity"):
                    client.start_worker(
                        raw_root=str(root), role="writer",
                        task="Write one complete article.",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                        input_signature="input-sha",
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertEqual(len(list((root / "data/runtime/opencode/cli_jobs").glob("*/job.json"))), 1)

    def test_start_worker_blocks_multiple_unresolved_jobs_in_same_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            _write_cli_job_record(root, job_id="cli-" + "3" * 32)
            _write_cli_job_record(root, job_id="cli-" + "4" * 32)
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "Multiple unresolved CLI Jobs"):
                    client.start_worker(
                        raw_root=str(root), role="writer",
                        task="Write one complete article.",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                        input_signature="input-sha",
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertEqual(len(list((root / "data/runtime/opencode/cli_jobs").glob("*/job.json"))), 2)

    def test_process_creation_failure_returns_a_durable_terminal_job(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli, "_command", side_effect=lambda exe, args: [exe, *args]), \
                 patch.object(cli.subprocess, "Popen", side_effect=OSError("executable cannot start")):
                started = client.start_worker(
                    raw_root=str(root), role="writer", task="Do not execute",
                    model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                )

            self.assertTrue(started["job_id"].startswith("cli-"))
            self.assertEqual(started["state"], "failed")
            self.assertTrue(started["start_failed"])
            paths = client._job_paths(root, started["job_id"])
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "failed")
            self.assertTrue(record["start_failed"])
            self.assertEqual(record["pid"], None)
            self.assertFalse(client._processes)

    def test_start_worker_rejects_unimplemented_session_reuse_instead_of_ignoring_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            with patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "session_strategy='new' only"):
                    client.start_worker(
                        raw_root=str(root), role="writer", task="Do not run",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                        session_strategy="reuse",
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertFalse((root / "data/runtime/opencode/cli_jobs").exists())

    def test_start_worker_rejects_output_paths_outside_project_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root)
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "must remain inside the project root"):
                    client.start_worker(
                        raw_root=str(root), role="writer",
                        task="Do not write outside the project.",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                        artifact_path=str(root.parent / "outside.md"),
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertFalse((root / "data/runtime/opencode/cli_jobs").exists())

    def test_start_worker_refuses_agent_policy_drift_before_process_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_worker_agent(root, cli._EXPECTED_AGENT_RULES + (("shell", "*", "allow"),))
            client = cli.OpenCodeCLIClient()
            with patch.object(cli, "resolve_cli", return_value="/fake/opencode.exe"), \
                 patch.object(cli.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(cli.OpenCodeCLIError, "approved read/glob-only policy"):
                    client.start_worker(
                        raw_root=str(root), role="writer", task="Do not run",
                        model_id="opencode-go/kimi-k3", worker_slot="writer_slot_1",
                    )
            self.assertEqual(popen.call_count, 0, "Unexpected Worker process dispatch; inspect the sanitized test context.")
            self.assertFalse((root / "data/runtime/opencode/cli_jobs").exists())

    def test_session_export_extracts_final_response_and_session_usage(self):
        payload = {
            "info": {
                "tokens": {
                    "input": 120, "output": 45, "reasoning": 9,
                    "cache": {"read": 1000, "write": 30},
                },
                "cost": 0.0012,
            },
            "messages": [
                {"type": "user", "text": "private prompt"},
                {
                    "type": "assistant", "finish": "stop",
                    "content": [{"type": "text", "text": "COMPLETE OUTPUT"}],
                },
            ],
        }
        with patch.object(
            cli, "_run_capture",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ) as capture:
            result = cli._session_export_summary(
                "/fake/opencode.exe", "ses_example", project_root=Path("/project")
            )
        self.assertEqual(result["final_text"], "COMPLETE OUTPUT")
        self.assertEqual(result["finish"], "stop")
        self.assertEqual(result["usage"]["input_tokens"], 120)
        self.assertEqual(result["usage"]["cache_read_tokens"], 1000)
        self.assertEqual(result["usage"]["cost_usd"], 0.0012)
        self.assertEqual(capture.call_args.args[1], ["session", "export", "ses_example"])
        self.assertEqual(capture.call_args.kwargs["cwd"], Path("/project"))

    def test_clean_exit_without_recoverable_final_text_is_outcome_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            job_id = "cli-" + "d" * 32
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            paths["events"].write_text("", encoding="utf-8")
            paths["record"].write_text(json.dumps({
                "job_id": job_id, "pid": 45123, "state": "running",
                "exit_code": None, "session_id": None,
            }), encoding="utf-8")

            class FinishedProcess:
                def poll(self):
                    return 0

            client._processes[job_id] = FinishedProcess()
            with patch.object(cli, "_session_export_summary", return_value={}):
                result = client.wait_result(job_id=job_id, raw_root=str(root))
            self.assertEqual(result["state"], "outcome_unknown")
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "outcome_unknown")
            self.assertEqual(record["exit_code"], 0)

    def test_unverified_live_pid_with_error_event_stays_outcome_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            job_id = "cli-" + "e" * 32
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            paths["events"].write_text(
                json.dumps({"type": "error", "error": {"message": "provider timeout"}}) + "\n",
                encoding="utf-8",
            )
            paths["record"].write_text(json.dumps({
                "job_id": job_id, "pid": 45123, "process_start_token": "test:old",
                "state": "running", "exit_code": None,
            }), encoding="utf-8")
            with patch.object(cli, "resolve_cli", return_value=None), \
                 patch.object(cli, "_pid_running", return_value=True), \
                 patch.object(cli, "_process_start_token", return_value="test:new"), \
                 patch.object(cli, "_session_export_summary") as export_summary:
                result = client.wait_result(job_id=job_id, raw_root=str(root))
            export_summary.assert_not_called()
            self.assertEqual(result["state"], "outcome_unknown")
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "outcome_unknown")

    def test_final_text_joins_all_parts_of_the_last_assistant_message(self):
        events = [
            {"type": "text", "part": {"messageID": "assistant-old", "text": "older turn"}},
            {"type": "text", "part": {"messageID": "assistant-final", "text": "first paragraph"}},
            {"type": "text", "part": {"messageID": "assistant-final", "text": "second paragraph"}},
        ]
        self.assertEqual(cli._final_text(events), "first paragraph\nsecond paragraph")

    def test_final_text_uses_legacy_last_part_when_message_id_is_absent(self):
        events = [
            {"type": "text", "part": {"text": "first"}},
            {"type": "text", "part": {"text": "last"}},
        ]
        self.assertEqual(cli._final_text(events), "last")

    def test_usage_prefers_step_finish_to_aggregate_result(self):
        events = [
            {"type": "step_finish", "part": {
                "tokens": {"input": 100, "output": 20, "reasoning": 5,
                           "cache": {"read": 50, "write": 0}},
                "cost": 0.01,
            }},
            {"type": "result", "tokens": {
                "input": 100, "output": 20, "reasoning": 5,
                "cache": {"read": 50, "write": 0},
            }, "cost": 0.01},
        ]
        usage = cli._usage(events)
        self.assertEqual(usage["input_tokens"], 100)
        self.assertEqual(usage["output_tokens"], 20)
        self.assertEqual(usage["cache_read_tokens"], 50)
        self.assertEqual(usage["cost_usd"], 0.01)

    def test_cancel_after_restart_requires_matching_process_creation_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            job_id = "cli-" + "a" * 32
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            paths["record"].write_text(json.dumps({
                "job_id": job_id, "pid": 45123, "process_start_token": "test:old",
                "state": "running",
            }), encoding="utf-8")
            with patch.object(cli, "resolve_cli", return_value=None), \
                 patch.object(cli, "_pid_running", return_value=True), \
                 patch.object(cli, "_process_start_token", return_value="test:old"), \
                 patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as taskkill:
                result = client.cancel_worker(job_id=job_id, raw_root=str(root))
            taskkill.assert_called_once()
            self.assertIn("taskkill", taskkill.call_args.args[0][0].casefold())
            self.assertEqual(result["state"], "interrupted")
            self.assertTrue(result["terminated"])
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "interrupted")

    def test_cancel_never_kills_a_reused_pid_without_matching_creation_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            job_id = "cli-" + "b" * 32
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            paths["record"].write_text(json.dumps({
                "job_id": job_id, "pid": 45123, "process_start_token": "test:old",
                "state": "running",
            }), encoding="utf-8")
            with patch.object(cli, "resolve_cli", return_value=None), \
                 patch.object(cli, "_pid_running", return_value=True), \
                 patch.object(cli, "_process_start_token", return_value="test:new"), \
                 patch.object(cli.os, "kill") as kill:
                result = client.cancel_worker(job_id=job_id, raw_root=str(root))
            kill.assert_not_called()
            self.assertEqual(result["state"], "outcome_unknown")
            self.assertFalse(result["terminated"])
            record = json.loads(paths["record"].read_text(encoding="utf-8"))
            self.assertEqual(record["state"], "outcome_unknown")

    def test_job_result_falls_back_to_python_persisted_artifact(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = cli.OpenCodeCLIClient()
            job_id = "cli-" + "c" * 32
            final_path = root / "translator.md"
            from scripts.worker_artifacts import worker_artifact_paths
            staging = worker_artifact_paths(final_path)["staging"]
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_text("recovered complete final response", encoding="utf-8")
            paths = client._job_paths(root, job_id)
            paths["directory"].mkdir(parents=True)
            paths["events"].write_text(
                json.dumps({"type": "text", "part": {"text": "partial JSONL fragment"}}) + "\n",
                encoding="utf-8",
            )
            paths["record"].write_text(json.dumps({
                "job_id": job_id, "state": "completed",
                "artifact_path": str(final_path), "usage": {"output_tokens": 17},
            }), encoding="utf-8")
            result = client.job_result(job_id=job_id, raw_root=str(root))
            self.assertEqual(result["result"], "recovered complete final response")
            self.assertEqual(result["output"], "recovered complete final response")
            self.assertEqual(result["usage"]["output_tokens"], 17)

    def test_session_export_preserves_latest_assistant_error_after_earlier_text(self):
        payload = {
            "info": {"tokens": {}},
            "messages": [
                {
                    "type": "assistant", "finish": "stop",
                    "content": [{"type": "text", "text": "stale earlier response"}],
                },
                {
                    "type": "assistant", "finish": "error", "error": {"message": "provider failure"},
                    "content": [],
                },
            ],
        }
        with patch.object(
            cli, "_run_capture",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ):
            result = cli._session_export_summary("/fake/opencode.exe", "ses_example")
        self.assertEqual(result["final_text"], "")
        self.assertEqual(result["finish"], "error")
        self.assertEqual(result["error"], {"message": "provider failure"})

    def test_session_export_uses_assistant_message_usage_when_session_totals_are_empty(self):
        payload = {
            "info": {"tokens": {}, "cost": 0.006},
            "messages": [
                {
                    "type": "assistant",
                    "finish": "stop",
                    "tokens": {
                        "input": 11,
                        "output": 7,
                        "reasoning": 3,
                        "cache": {"read": 5, "write": 2},
                    },
                    "cost": 0.004,
                    "content": [{"type": "text", "text": "final response"}],
                },
            ],
        }
        with patch.object(
            cli, "_run_capture",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ):
            result = cli._session_export_summary("/fake/opencode.exe", "ses_example")
        self.assertEqual(result["final_text"], "final response")
        self.assertEqual(result["finish"], "stop")
        self.assertEqual(result["usage"]["input_tokens"], 11)
        self.assertEqual(result["usage"]["output_tokens"], 7)
        self.assertEqual(result["usage"]["reasoning_tokens"], 3)
        self.assertEqual(result["usage"]["cache_read_tokens"], 5)
        self.assertEqual(result["usage"]["cache_write_tokens"], 2)
        self.assertEqual(result["usage"]["cost_usd"], 0.006)
        self.assertEqual(result["usage"]["cost_source"], "session_export")
        self.assertEqual(result["usage"]["usage_source"], "assistant_message_export")

    def test_session_export_does_not_store_user_prompt_in_result(self):
        payload = {
            "info": {"tokens": {}},
            "messages": [
                {"type": "user", "text": "secret user material"},
                {"type": "assistant", "finish": "stop", "content": [{"type": "text", "text": "safe output"}]},
            ],
        }
        with patch.object(
            cli, "_run_capture",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ) as capture:
            result = cli._session_export_summary("/fake/opencode.exe", "ses_example")
        self.assertEqual(
            capture.call_args.args[1],
            ["session", "export", "ses_example"],
        )
        self.assertEqual(result["final_text"], "safe output")
        self.assertNotIn("secret user material", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
