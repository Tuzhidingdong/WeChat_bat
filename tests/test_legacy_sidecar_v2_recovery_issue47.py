from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner as cli
from scripts.worker_lifecycle import ACTION_BLOCK_UNKNOWN, reconcile_chunk_intent


class LegacySidecarV2RecoveryIssue47Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "data" / "runtime" / "opencode" / "cli_jobs"
        self.jobs.mkdir(parents=True)

    def _events(self, text="A recovered translation.", *, message_id="msg-final", reason="stop"):
        items = [
            {
                "type": "text",
                "part": {"type": "text", "messageID": message_id, "text": text},
            },
            {
                "type": "step_finish",
                "part": {"type": "step-finish", "messageID": message_id, "reason": reason},
            },
        ]
        return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items).encode("utf-8")

    def _job(
        self,
        suffix="a",
        *,
        role="translator",
        text="A recovered translation.",
        event_bytes=None,
        schema_version=2,
        supervisor_pid=2244,
        child_pid=17540,
        include_tokens=False,
        artifact_path=None,
        result_path=None,
        record_hash=True,
        sidecar_overrides=None,
        record_overrides=None,
    ):
        job_id = "cli-" + suffix * 32
        directory = self.jobs / job_id
        directory.mkdir()
        events_path = directory / "events.jsonl"
        raw_events = self._events(text) if event_bytes is None else event_bytes
        events_path.write_bytes(raw_events)
        record = {
            "schema_version": 1,
            "job_id": job_id,
            "attempt_id": job_id,
            "chunk_id": job_id,
            "role": role,
            "worker_slot": f"{role}_slot_1",
            "model_id": "iceman-contributor-free",
            "input_signature": "input-old",
            "task_sha256": "task-old",
            "agent_policy_sha256": "agent-old",
            "artifact_path": str(artifact_path.resolve()) if artifact_path else None,
            "result_path": str(result_path.resolve()) if result_path else None,
            "events_path": str(events_path.resolve()),
            "pid": supervisor_pid or None,
            "supervisor_pid": supervisor_pid or None,
            "process_start_token": "windows:134405640616060419" if supervisor_pid else None,
            "state": "completed",
            "created_at": "2026-12-01T02:01:01+00:00",
            "finished_at": "2026-12-01T02:01:57+00:00",
            "exit_code": 0,
            "terminal_reason": "stop",
            "requested_session_id": None,
        }
        if record_hash:
            record["final_text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if record_overrides:
            record.update(record_overrides)
        record_path = directory / "job.json"
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

        sidecar = {
            "schema_version": schema_version,
            "job_id": job_id,
            "attempt_id": job_id,
            "chunk_id": job_id,
            "supervisor_pid": supervisor_pid or 0,
            "child_pid": child_pid or 0,
            "child_exit_code": 0,
            "remote_state": "completed",
            "local_state": "result_collected",
            "output_path": str(events_path.resolve()),
            "updated_at": "2026-12-01T02:01:57.290661+00:00",
        }
        if include_tokens:
            sidecar["supervisor_start_token"] = "windows:134405640616060419" if supervisor_pid else None
            sidecar["child_start_token"] = "windows:child-token" if child_pid else None
        if sidecar_overrides:
            sidecar.update(sidecar_overrides)
        sidecar_path = directory / f"{job_id}.supervisor.json"
        sidecar_path.write_text(json.dumps(sidecar, ensure_ascii=False, indent=2), encoding="utf-8")
        return job_id, directory, record_path, sidecar_path, events_path, record, sidecar

    def _inspect(self, job_id, *, alive=None, tokens=None, listed=None, commands=None):
        alive = alive or {}
        tokens = tokens or {}
        listed = {} if listed is None else listed
        commands = commands or {}
        with patch.object(cli, "_pid_running", side_effect=lambda pid: alive.get(pid, False)), \
             patch.object(cli, "_process_start_token", side_effect=lambda pid: tokens.get(pid)), \
             patch.object(cli, "_process_command_line", side_effect=lambda pid: commands.get(pid)), \
             patch.object(cli, "_list_job_processes", return_value=listed):
            return cli.inspect_cli_job_lifecycle(self.root, job_id)

    def test_v2_missing_both_tokens_uses_recorded_supervisor_token_and_recovers_job_result(self):
        job_id, directory, record_path, sidecar_path, events_path, _, _ = self._job(
            "a", artifact_path=self.root / "formal-output.md"
        )
        before_record = record_path.read_bytes()
        before_sidecar = sidecar_path.read_bytes()
        observation = self._inspect(job_id, alive={2244: False, 17540: False})
        self.assertEqual(observation["state"], "COMPLETED_RESULT_RECOVERED")
        expected_sha = hashlib.sha256(b"A recovered translation.").hexdigest()
        self.assertEqual(observation["result_sha256"], expected_sha)
        self.assertEqual(observation["events_sha256"], hashlib.sha256(events_path.read_bytes()).hexdigest())
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        recovered = directory / "recovered_result.md"
        receipt_path = directory / "recovery_receipt.json"
        self.assertEqual(recovered.read_text(encoding="utf-8"), "A recovered translation.")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["job_id"], job_id)
        self.assertEqual(receipt["attempt_id"], job_id)
        self.assertEqual(receipt["role"], "translator")
        self.assertEqual(receipt["worker_slot"], "translator_slot_1")
        self.assertEqual(receipt["model_id"], "iceman-contributor-free")
        self.assertEqual(receipt["input_signature"], "input-old")
        self.assertEqual(receipt["task_sha256"], "task-old")
        self.assertEqual(receipt["agent_policy_sha256"], "agent-old")
        self.assertEqual(receipt["source_events_path"], str(events_path.resolve()))
        self.assertEqual(receipt["source_events_sha256"], observation["events_sha256"])
        self.assertEqual(receipt["output_size_bytes"], len("A recovered translation.".encode("utf-8")))
        self.assertEqual(receipt["output_sha256"], expected_sha)
        self.assertEqual(record_path.read_bytes(), before_record)
        self.assertEqual(sidecar_path.read_bytes(), before_sidecar)
        self.assertFalse((self.root / "formal-output.md").exists())

    def test_v2_missing_child_token_but_owned_live_child_keeps_slot_active(self):
        job_id, *_ = self._job("b", text="not consumed")
        child_cmd = f"opencode run --file /tmp/cli_jobs/{job_id}/task.md"
        observation = self._inspect(
            job_id,
            alive={2244: False, 17540: True},
            tokens={17540: "windows:child-current"},
            listed={17540: child_cmd},
        )
        self.assertEqual(observation["state"], "ACTIVE_VERIFIED")
        self.assertEqual(observation["active_pids"], [17540])

    def test_live_child_without_job_specific_ownership_is_unknown(self):
        job_id, *_ = self._job("c", text="not consumed")
        observation = self._inspect(
            job_id,
            alive={2244: False, 17540: True},
            tokens={17540: "windows:child-current"},
            listed={},
            commands={17540: "opencode run --file C:/unrelated/task.md"},
        )
        self.assertEqual(observation["state"], "PROCESS_IDENTITY_UNKNOWN")
        self.assertIn("process_ownership_unverified", observation["reason"])

    def test_process_enumeration_failure_is_unknown_even_if_recorded_pids_look_dead(self):
        job_id, *_ = self._job("d")
        observation = self._inspect(job_id, listed=None)
        # _inspect defaults to a successful empty mapping; force an unavailable scan.
        with patch.object(cli, "_pid_running", return_value=False), patch.object(cli, "_list_job_processes", return_value=None):
            observation = cli.inspect_cli_job_lifecycle(self.root, job_id)
        self.assertEqual(observation["state"], "PROCESS_IDENTITY_UNKNOWN")
        self.assertEqual(observation["reason"], "job_process_scan_unavailable")

    def test_supervisor_dead_but_child_live_blocks_recovery(self):
        job_id, *_ = self._job("e", text="not consumed")
        observation = self._inspect(
            job_id,
            alive={2244: False, 17540: True},
            tokens={17540: "child-current"},
            listed={17540: f"opencode run --file /tmp/cli_jobs/{job_id}/task.md"},
        )
        self.assertEqual(observation["state"], "ACTIVE_VERIFIED")

    def test_supervisor_live_but_child_dead_blocks_recovery(self):
        job_id, *_ = self._job("f", text="not consumed")
        observation = self._inspect(
            job_id,
            alive={2244: True, 17540: False},
            tokens={2244: "windows:134405640616060419"},
            listed={2244: f"python --state-dir /tmp/cli_jobs/{job_id}"},
        )
        self.assertEqual(observation["state"], "ACTIVE_VERIFIED")
        self.assertEqual(observation["active_pids"], [2244])

    def test_reused_supervisor_pid_unrelated_process_is_treated_as_exited(self):
        job_id, directory, record_path, *_ = self._job("1", text="A recovered translation.")
        observation = self._inspect(
            job_id,
            alive={2244: True, 17540: False},
            tokens={2244: "windows:reused-pid"},
            listed={},
        )
        self.assertEqual(observation["state"], "COMPLETED_RESULT_RECOVERED")
        self.assertEqual(
            observation["result_sha256"],
            hashlib.sha256(b"A recovered translation.").hexdigest(),
        )

    def test_mismatched_token_on_listed_job_process_stays_unknown(self):
        job_id, directory, record_path, *_ = self._job("1", text="not consumed")
        before = record_path.read_bytes()
        observation = self._inspect(
            job_id,
            alive={2244: True, 17540: False},
            tokens={2244: "windows:reused-pid"},
            listed={2244: f"python --state-dir /tmp/cli_jobs/{job_id}"},
        )
        self.assertEqual(observation["state"], "PROCESS_IDENTITY_UNKNOWN")
        self.assertIn("process_creation_token_mismatch", observation["reason"])
        self.assertEqual(record_path.read_bytes(), before)
        self.assertFalse((directory / "recovered_result.md").exists())

    def test_non_v2_sidecar_missing_token_fields_stays_fail_closed(self):
        job_id, *_ = self._job("2", schema_version=3, text="not consumed")
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "PROCESS_IDENTITY_UNKNOWN")
        self.assertEqual(observation["reason"], "supervisor_sidecar_fields_missing")

    def test_missing_required_job_text_hash_is_ambiguous(self):
        job_id, *_ = self._job("3", record_hash=False)
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("job_record_final_text_sha256_missing", observation["reason"])
        self.assertFalse(cli.persist_observed_job_result(self.root, observation))

    def test_event_text_hash_mismatch_is_ambiguous(self):
        job_id, directory, *_ = self._job(
            "4",
            text="event text does not match job record hash",
            record_overrides={
                "final_text_sha256": hashlib.sha256(b"recorded different result").hexdigest()
            },
        )
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("terminal_event_text_sha_mismatch", observation["reason"])
        self.assertFalse(cli.persist_observed_job_result(self.root, observation))
        self.assertFalse((directory / "recovery_receipt.json").exists())

    def test_conflicting_final_text_message_ids_are_ambiguous(self):
        raw = b"".join([
            json.dumps({"type": "text", "part": {"messageID": "msg-a", "text": "first"}}).encode() + b"\n",
            json.dumps({"type": "text", "part": {"messageID": "msg-b", "text": "second"}}).encode() + b"\n",
            json.dumps({"type": "step_finish", "part": {"messageID": "msg-b", "reason": "stop"}}).encode() + b"\n",
        ])
        job_id, *_ = self._job(
            "5", text="second", event_bytes=raw,
            record_overrides={"final_text_sha256": hashlib.sha256(b"second").hexdigest()},
        )
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("multiple_final_text_message_ids", observation["reason"])

    def test_truncated_or_damaged_events_are_ambiguous_after_dead_process_proof(self):
        raw = self._events("valid prefix").rstrip(b"\n") + b'{"type":"text"'
        job_id, *_ = self._job("6", event_bytes=raw, record_overrides={
            "final_text_sha256": hashlib.sha256(b"valid prefix").hexdigest()
        })
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("events_missing_or_corrupt", observation["reason"])

    def test_missing_terminal_stop_is_ambiguous(self):
        raw = json.dumps({
            "type": "text",
            "part": {"messageID": "msg-final", "text": "A recovered translation."},
        }).encode("utf-8") + b"\n"
        job_id, *_ = self._job("7", event_bytes=raw)
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("terminal_step_finish_missing", observation["reason"])

    def test_empty_final_text_with_success_terminal_is_not_dead_no_output(self):
        job_id, *_ = self._job("8", text="")
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "DEAD_OUTPUT_AMBIGUOUS")
        self.assertIn("terminal_event_without_final_text", observation["reason"])

    def test_existing_recovered_file_is_idempotent_but_conflicting_bytes_are_never_overwritten(self):
        job_id, directory, *_ = self._job("9")
        observation = self._inspect(job_id)
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        recovered = directory / "recovered_result.md"
        receipt = directory / "recovery_receipt.json"
        original_bytes = recovered.read_bytes()
        original_receipt = receipt.read_bytes()
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        self.assertEqual(recovered.read_bytes(), original_bytes)
        self.assertEqual(receipt.read_bytes(), original_receipt)

        recovered.write_text("manually changed", encoding="utf-8")
        self.assertFalse(cli.persist_observed_job_result(self.root, observation))
        self.assertEqual(recovered.read_text(encoding="utf-8"), "manually changed")

    def test_conflicting_recovery_receipt_is_never_overwritten(self):
        job_id, directory, *_ = self._job("b")
        observation = self._inspect(job_id)
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        receipt_path = directory / "recovery_receipt.json"
        original = json.loads(receipt_path.read_text(encoding="utf-8"))
        changed = dict(original)
        changed["model_id"] = "another-model"
        receipt_path.write_text(json.dumps(changed), encoding="utf-8")
        before = receipt_path.read_bytes()
        self.assertFalse(cli.persist_observed_job_result(self.root, observation))
        self.assertEqual(receipt_path.read_bytes(), before)

    def test_same_identity_recovered_copy_is_not_falsely_reported_as_consumable(self):
        job_id, *_ = self._job("c")
        with patch.object(cli, "_pid_running", return_value=False), patch.object(cli, "_list_job_processes", return_value={}):
            decision = reconcile_chunk_intent(
                record={
                    "role": "translator",
                    "model_id": "iceman-contributor-free",
                    "attempt_input_sha": "input-old",
                    "task_sha256": "task-old",
                    "agent_policy_sha256": "agent-old",
                    "state": "completed",
                },
                project_root=self.root,
                worker_slot="translator_slot_1",
            )
        self.assertEqual(decision.action, ACTION_BLOCK_UNKNOWN)
        self.assertEqual(decision.reason, "COMPLETED_RECOVERED_RESULT_NOT_CONSUMABLE")
        self.assertEqual(decision.job_id, job_id)
        self.assertTrue((self.jobs / job_id / "recovered_result.md").is_file())
        self.assertTrue((self.jobs / job_id / "recovery_receipt.json").is_file())

    def test_writer_role_uses_the_same_generic_legacy_recovery(self):
        job_id, directory, *_ = self._job("d", role="writer")
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "COMPLETED_RESULT_RECOVERED")
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        receipt = json.loads((directory / "recovery_receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["role"], "writer")
        self.assertEqual(receipt["worker_slot"], "writer_slot_1")

    def test_result_artifact_targets_are_never_written_during_legacy_recovery(self):
        formal_artifact = self.root / "formal" / "body_0006.zh.md"
        formal_result = self.root / "formal" / "result.md"
        job_id, directory, *_ = self._job(
            "e", artifact_path=formal_artifact, result_path=formal_result
        )
        observation = self._inspect(job_id)
        self.assertEqual(observation["state"], "COMPLETED_RESULT_RECOVERED")
        self.assertTrue(cli.persist_observed_job_result(self.root, observation))
        self.assertFalse(formal_artifact.exists())
        self.assertFalse(formal_result.exists())
        self.assertTrue((directory / "recovered_result.md").is_file())

    def test_different_identity_legacy_completed_job_is_preserved_and_dispatches_exactly_once(self):
        old_formal_artifact = self.root / "formal" / "old-model-output.md"
        new_formal_artifact = self.root / "formal" / "new-model-output.md"
        job_id, directory, *_ = self._job(
            "f",
            role="writer",
            artifact_path=old_formal_artifact,
            text="old model result must remain isolated",
        )
        agent = self.root / ".opencode" / "agents" / "wechat-worker.md"
        agent.parent.mkdir(parents=True)
        agent.write_text(
            "---\ndescription: test fixture\nmode: primary\npermissions:\n"
            + "".join(
                f'  - action: "{action}"\n    resource: "{resource}"\n    effect: {effect}\n'
                for action, resource, effect in cli._EXPECTED_AGENT_RULES
            )
            + "---\nRead-only fixture.\n",
            encoding="utf-8",
        )
        client = cli.OpenCodeCLIClient()

        def fake_supervisor(**kwargs):
            new_id = kwargs["job_id"]
            state_dir = Path(kwargs["state_dir"])
            event_path = Path(kwargs["stdout_path"])
            sidecar = {
                "schema_version": 3,
                "job_id": new_id,
                "attempt_id": new_id,
                "chunk_id": new_id,
                "supervisor_pid": 70001,
                "child_pid": 70002,
                "supervisor_start_token": "new-supervisor-token",
                "child_start_token": "new-child-token",
                "child_exit_code": None,
                "remote_state": "running",
                "local_state": "waiting",
                "output_path": str(event_path.resolve()),
                "updated_at": "2026-12-01T08:00:00+00:00",
            }
            (state_dir / f"{new_id}.supervisor.json").write_text(
                json.dumps(sidecar), encoding="utf-8"
            )
            return {"dispatched": True, "supervisor_pid": 70001}

        with patch.object(cli, "resolve_cli", return_value="opencode"), \
             patch.object(cli, "load_runtime_model_routes", return_value=(None, {}, {
                 "writer": [{"model_id": "provider/new-model"}]
             })), \
             patch.object(cli, "_command", side_effect=lambda exe, args: [exe, *args]), \
             patch.object(cli, "_process_start_token", return_value="new-supervisor-token"), \
             patch.object(cli, "run_supervised_cli_job", side_effect=fake_supervisor) as dispatch, \
             patch.object(cli, "_pid_running", return_value=False), \
             patch.object(cli, "_list_job_processes", return_value={}):
            started = client.start_worker(
                raw_root=str(self.root),
                role="writer",
                task="Write a new, distinct article output.",
                model_id="provider/new-model",
                worker_slot="writer_slot_1",
                input_signature="new-input",
                artifact_path=str(new_formal_artifact),
            )

        old_receipt = json.loads((directory / "recovery_receipt.json").read_text(encoding="utf-8"))
        old_record = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(started["state"], "running")
        self.assertNotEqual(started["job_id"], job_id)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(old_receipt["job_id"], job_id)
        self.assertEqual(old_receipt["model_id"], "iceman-contributor-free")
        self.assertEqual(old_record["artifact_path"], str(old_formal_artifact.resolve()))
        self.assertTrue((directory / "recovered_result.md").is_file())
        self.assertFalse(old_formal_artifact.exists())
        self.assertFalse(new_formal_artifact.exists())
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 2)

    def test_different_identity_with_shared_output_target_is_blocked_before_dispatch(self):
        shared_target = self.root / "formal" / "shared-output.md"
        job_id, directory, *_ = self._job(
            "1",
            artifact_path=shared_target,
            text="old model result remains in its own Job directory",
        )
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), \
             patch.object(cli, "_list_job_processes", return_value={}):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "output path overlaps this request"):
                client._find_active_worker(
                    self.root,
                    role="translator",
                    worker_slot="translator_slot_1",
                    model_id="provider/new-model",
                    input_signature="new-input",
                    task_sha256="task-new",
                    agent_policy_sha256="agent-new",
                    artifact_path=str(shared_target.resolve()),
                    result_path=None,
                )
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 1)
        self.assertTrue((directory / "recovered_result.md").is_file())
        self.assertFalse(shared_target.exists())


if __name__ == "__main__":
    unittest.main()
