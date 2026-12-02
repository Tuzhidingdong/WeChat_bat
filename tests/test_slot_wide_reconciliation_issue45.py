from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner as cli
from scripts.worker_artifacts import consume_worker_artifact, prepare_worker_artifact
from scripts.worker_lifecycle import (
    ACTION_BLOCK_UNKNOWN,
    reconcile_chunk_intent,
)


class SlotWideReconciliationIssue45Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.jobs = self.root / "data" / "runtime" / "opencode" / "cli_jobs"
        self.jobs.mkdir(parents=True)

    def _job(
        self,
        suffix: str,
        *,
        role: str = "translator",
        slot: str = "translator:slot-1",
        model: str = "provider/old-model",
        signature: str = "old-input",
        state: str = "running",
        supervisor_pid: int = 41001,
        child_pid: int = 41002,
        supervisor_token: str = "sup-token",
        child_token: str = "child-token",
        artifact_path: Path | None = None,
        result_path: Path | None = None,
        events: list[dict] | None = None,
    ):
        job_id = "cli-" + suffix * 32
        directory = self.jobs / job_id
        directory.mkdir()
        event_path = directory / "events.jsonl"
        event_path.write_text(
            "".join(json.dumps(item) + "\n" for item in (events or [])),
            encoding="utf-8",
        )
        record = {
            "job_id": job_id,
            "role": role,
            "worker_slot": slot,
            "model_id": model,
            "input_signature": signature,
            "task_sha256": "task-old",
            "agent_policy_sha256": "agent-old",
            "artifact_path": str(artifact_path.resolve()) if artifact_path else None,
            "result_path": str(result_path.resolve()) if result_path else None,
            "events_path": str(event_path.resolve()),
            "pid": supervisor_pid or None,
            "supervisor_pid": supervisor_pid or None,
            "process_start_token": supervisor_token if supervisor_pid else None,
            "state": state,
            "created_at": "2026-12-01T08:00:00+00:00",
            "exit_code": None,
            "requested_session_id": None,
        }
        (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
        sidecar = {
            "job_id": job_id,
            "attempt_id": job_id,
            "chunk_id": job_id,
            "supervisor_pid": supervisor_pid,
            "child_pid": child_pid,
            "supervisor_start_token": supervisor_token if supervisor_pid else None,
            "child_start_token": child_token if child_pid else None,
            "child_exit_code": None,
            "remote_state": "running",
            "local_state": "waiting",
            "output_path": str(event_path.resolve()),
            "updated_at": "2026-12-01T08:00:00+00:00",
        }
        (directory / f"{job_id}.supervisor.json").write_text(json.dumps(sidecar), encoding="utf-8")
        return job_id, directory, record

    def _probe(self, alive=None, tokens=None, listed=None):
        alive = alive or {}
        tokens = tokens or {}
        listed = listed or {}
        return (
            patch.object(cli, "_pid_running", side_effect=lambda pid: alive.get(pid, False)),
            patch.object(cli, "_process_start_token", side_effect=lambda pid: tokens.get(pid)),
            patch.object(cli, "_list_job_processes", return_value=listed),
        )

    def _find(self, client, *, model="provider/new-model", signature="new-input",
              artifact=None, result=None):
        return client._find_active_worker(
            self.root,
            role="translator",
            worker_slot="translator:slot-1",
            model_id=model,
            input_signature=signature,
            task_sha256="task-new",
            agent_policy_sha256="agent-new",
            artifact_path=str(artifact.resolve()) if artifact else None,
            result_path=str(result.resolve()) if result else None,
        )

    def test_different_identity_dead_no_output_is_retired_and_slot_can_retry(self):
        job_id, directory, _ = self._job("1")
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), \
             patch.object(cli, "_list_job_processes", return_value={}):
            found = self._find(client)
        saved = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        self.assertIsNone(found)
        self.assertEqual(saved["state"], "interrupted")
        self.assertEqual(saved["recovery_status"], "INTERRUPTED_CONFIRMED")
        self.assertTrue((directory / f"{job_id}.supervisor.json").is_file())

    def test_different_identity_verified_live_job_blocks_without_refresh(self):
        job_id, _, _ = self._job("2")
        client = cli.OpenCodeCLIClient()
        alive = {41001: True, 41002: True}
        tokens = {41001: "sup-token", 41002: "child-token"}
        listed = {
            41001: f"python --state-dir /data/runtime/opencode/cli_jobs/{job_id}",
            41002: f"opencode run --file /data/runtime/opencode/cli_jobs/{job_id}/task.md",
        }
        p1, p2, p3 = self._probe(alive, tokens, listed)
        with p1, p2, p3, patch.object(client, "_refresh", side_effect=AssertionError("different identity must not refresh")):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "Verified active CLI Job"):
                self._find(client)
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 1)

    def test_same_identity_verified_live_job_is_reused(self):
        job_id, directory, record = self._job(
            "3", model="provider/new-model", signature="new-input"
        )
        # Match the full request identity expected by _find.
        record.update({
            "task_sha256": "task-new",
            "agent_policy_sha256": "agent-new",
            "artifact_path": None,
            "result_path": None,
        })
        (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        alive = {41001: True, 41002: True}
        tokens = {41001: "sup-token", 41002: "child-token"}
        listed = {41001: "supervisor process", 41002: "cli child process"}
        p1, p2, p3 = self._probe(alive, tokens, listed)
        with p1, p2, p3, patch.object(client, "_refresh", return_value=(client._job_paths(self.root, job_id), record)) as refresh:
            result = self._find(client, model="provider/new-model", signature="new-input")
        self.assertEqual(result["job_id"], job_id)
        self.assertTrue(result["recovered_existing"])
        refresh.assert_called_once()

    def test_completed_ready_artifact_is_bound_to_original_job_and_reused_only_for_same_identity(self):
        final = self.root / "old-result.md"
        job_id, directory, record = self._job(
            "4",
            model="provider/new-model",
            signature="new-input",
            state="completed",
            supervisor_pid=0,
            child_pid=0,
            artifact_path=final,
        )
        text = "verified original result"
        marker = prepare_worker_artifact(
            final,
            content=text,
            role="translator",
            model_id="provider/new-model",
            input_signature="new-input",
        )
        record.update({
            "pid": None,
            "supervisor_pid": None,
            "process_start_token": None,
            "final_text_sha256": marker["content_sha256"],
            "task_sha256": "task-new",
            "agent_policy_sha256": "agent-new",
        })
        (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
        sidecar_path = directory / f"{job_id}.supervisor.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["supervisor_pid"] = 0
        sidecar["child_pid"] = 0
        sidecar["child_exit_code"] = 0
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), patch.object(cli, "_list_job_processes", return_value={}):
            same = self._find(client, model="provider/new-model", signature="new-input", artifact=final)
            other = self._find(client, model="provider/different", signature="other-input", artifact=self.root / "new.md")
        self.assertEqual(same["job_id"], job_id)
        self.assertEqual(same["state"], "completed")
        self.assertIsNone(other)
        self.assertTrue((self.root / "old-result.md.worker.ready.json").is_file())

    def test_pid_reuse_is_unknown_and_never_retired(self):
        _, directory, _ = self._job("5")
        client = cli.OpenCodeCLIClient()
        alive = {41001: True, 41002: False}
        tokens = {41001: "reused-pid-token"}
        p1, p2, p3 = self._probe(alive, tokens, {})
        with p1, p2, p3:
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "creation_token_mismatch"):
                self._find(client)
        saved = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "running")
        self.assertNotIn("recovery_status", saved)

    def test_supervisor_dead_but_child_live_still_occupies_slot(self):
        job_id, _, _ = self._job("6")
        client = cli.OpenCodeCLIClient()
        alive = {41001: False, 41002: True}
        tokens = {41002: "child-token"}
        listed = {41002: f"opencode run --file /data/runtime/opencode/cli_jobs/{job_id}/task.md"}
        p1, p2, p3 = self._probe(alive, tokens, listed)
        with p1, p2, p3:
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "Verified active CLI Job"):
                self._find(client)

    def test_supervisor_live_but_child_dead_still_occupies_slot(self):
        job_id, _, _ = self._job("d")
        client = cli.OpenCodeCLIClient()
        alive = {41001: True, 41002: False}
        tokens = {41001: "sup-token"}
        listed = {41001: f"python --state-dir /data/runtime/opencode/cli_jobs/{job_id}"}
        p1, p2, p3 = self._probe(alive, tokens, listed)
        with p1, p2, p3:
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "Verified active CLI Job"):
                self._find(client)

    def test_session_export_without_matching_event_text_and_record_hash_is_not_promoted(self):
        result_path = self.root / "old-result.md"
        job_id, directory, record = self._job("e", result_path=result_path)
        record["session_id"] = "ses-old"
        (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
        before_record = (directory / "job.json").read_bytes()
        before_sidecar = (directory / f"{job_id}.supervisor.json").read_bytes()
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), \
             patch.object(cli, "_list_job_processes", return_value={}), \
             patch.object(cli, "resolve_cli", return_value="opencode"), \
             patch.object(cli, "_session_id", return_value="ses-old"), \
             patch.object(cli, "_last_message_id", return_value="msg-final"), \
             patch.object(cli, "_session_export_summary", return_value={
                 "final_text": "old verified session answer",
                 "finish": "stop",
             }):
            found = self._find(
                client,
                model="provider/new-model",
                signature="new-input",
                result=self.root / "new-result.md",
            )
        saved = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        self.assertIsNone(found)
        self.assertEqual(saved["state"], record["state"])
        self.assertEqual((directory / "job.json").read_bytes(), before_record)
        self.assertEqual((directory / f"{job_id}.supervisor.json").read_bytes(), before_sidecar)
        self.assertFalse(result_path.exists())
        self.assertFalse((directory / "recovered_result.md").exists())
        self.assertFalse((directory / "recovery_receipt.json").exists())
    def test_start_worker_dispatches_exactly_one_new_job_after_dead_old_identity(self):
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
        old_id, old_dir, _ = self._job(
            "f",
            role="writer",
            slot="writer_slot_1",
        )
        new_output = self.root / "new-result.md"
        client = cli.OpenCodeCLIClient()

        def fake_supervisor(**kwargs):
            new_id = kwargs["job_id"]
            directory = Path(kwargs["state_dir"])
            event_path = Path(kwargs["stdout_path"])
            sidecar = {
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
            (directory / f"{new_id}.supervisor.json").write_text(json.dumps(sidecar), encoding="utf-8")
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
                task="Write changed article once.",
                model_id="provider/new-model",
                worker_slot="writer_slot_1",
                input_signature="new-input",
                artifact_path=str(new_output),
            )
        # Simulate the new Worker returning a final answer. No CLI/model process
        # is launched; we only exercise the existing file-drop protocol.
        simulated_text = "simulated slot-wide recovery output"
        marker = prepare_worker_artifact(
            new_output,
            content=simulated_text,
            role="writer",
            model_id="provider/new-model",
            input_signature="new-input",
        )
        receipt = consume_worker_artifact(
            new_output,
            role="writer",
            model_id="provider/new-model",
            input_signature="new-input",
            job_id=started["job_id"],
            remote_job_state="completed",
        )
        self.assertIsNotNone(receipt)
        new_record_path = self.jobs / started["job_id"] / "job.json"
        new_record = json.loads(new_record_path.read_text(encoding="utf-8"))
        new_record.update({
            "state": "completed",
            "exit_code": 0,
            "final_text_sha256": receipt["output_sha256"],
        })
        new_record_path.write_text(json.dumps(new_record), encoding="utf-8")
        new_sidecar_path = self.jobs / started["job_id"] / f"{started['job_id']}.supervisor.json"
        new_sidecar = json.loads(new_sidecar_path.read_text(encoding="utf-8"))
        new_sidecar.update({
            "child_exit_code": 0,
            "remote_state": "completed",
            "local_state": "result_collected",
            "updated_at": "2026-12-01T08:01:00+00:00",
        })
        new_sidecar_path.write_text(json.dumps(new_sidecar), encoding="utf-8")
        records = list(self.jobs.glob("*/job.json"))
        old_record = json.loads((old_dir / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(started["state"], "running")
        self.assertNotEqual(started["job_id"], old_id)
        self.assertEqual(len(records), 2)
        self.assertEqual(old_record["state"], "interrupted")
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(new_output.read_text(encoding="utf-8"), simulated_text)
        self.assertEqual(
            receipt["output_sha256"],
            hashlib.sha256(simulated_text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(marker["content_sha256"], receipt["output_sha256"])
        self.assertEqual(len(list(self.root.glob("*.worker_result.json"))), 1)
        self.assertEqual(len(list(self.root.glob("*.worker.ready.json"))), 1)
        self.assertEqual(new_record["artifact_path"], str(new_output.resolve()))
        # The old Job had no output path and was interrupted before this single
        # new Job wrote its own isolated result.
        self.assertIsNone(old_record.get("artifact_path"))
        self.assertFalse((old_dir / "result.md").exists())

    def test_process_enumeration_failure_keeps_slot_blocked(self):
        self._job("e")
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_list_job_processes", return_value=None):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "job_process_scan_unavailable"):
                self._find(client)

    def test_sidecar_attempt_chunk_mismatch_fails_closed(self):
        _, directory, _ = self._job("c")
        sidecar_path = next(directory.glob("*.supervisor.json"))
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["attempt_id"] = "cli-" + "d" * 32
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_list_job_processes", return_value={}):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "supervisor_attempt_chunk_job_id_mismatch"):
                self._find(client)

    def test_missing_sidecar_fails_closed(self):
        job_id, directory, _ = self._job("7")
        (directory / f"{job_id}.supervisor.json").unlink(missing_ok=True)
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_list_job_processes", return_value={}):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "sidecar_missing_or_unreadable"):
                self._find(client)

    def test_multiple_dead_no_output_jobs_are_each_retired(self):
        first_id, first_dir, _ = self._job(
            "3", supervisor_pid=0, child_pid=0,
            supervisor_token=None, child_token=None,
        )
        second_id, second_dir, _ = self._job(
            "4", supervisor_pid=0, child_pid=0,
            supervisor_token=None, child_token=None,
        )
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), \
             patch.object(cli, "_list_job_processes", return_value={}):
            found = self._find(client)
        self.assertIsNone(found)
        self.assertEqual(json.loads((first_dir / "job.json").read_text())["state"], "interrupted")
        self.assertEqual(json.loads((second_dir / "job.json").read_text())["state"], "interrupted")
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 2)

    def test_two_distinct_active_process_trees_are_reported_as_multiple_active(self):
        first_id, _, _ = self._job(
            "1", supervisor_pid=42001, child_pid=42002,
            supervisor_token="sup-1", child_token="child-1",
        )
        second_id, _, _ = self._job(
            "2", supervisor_pid=43001, child_pid=43002,
            supervisor_token="sup-2", child_token="child-2",
        )
        client = cli.OpenCodeCLIClient()
        alive = {42001: True, 42002: True, 43001: True, 43002: True}
        tokens = {
            42001: "sup-1", 42002: "child-1",
            43001: "sup-2", 43002: "child-2",
        }

        def list_for_job(_root, candidate_id):
            if candidate_id == first_id:
                return {
                    42001: f"python --state-dir /data/runtime/opencode/cli_jobs/{first_id}",
                    42002: f"opencode run --file /data/runtime/opencode/cli_jobs/{first_id}/task.md",
                }
            return {
                43001: f"python --state-dir /data/runtime/opencode/cli_jobs/{second_id}",
                43002: f"opencode run --file /data/runtime/opencode/cli_jobs/{second_id}/task.md",
            }

        with patch.object(cli, "_pid_running", side_effect=lambda pid: alive.get(pid, False)), \
             patch.object(cli, "_process_start_token", side_effect=lambda pid: tokens.get(pid)), \
             patch.object(cli, "_list_job_processes", side_effect=list_for_job):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "Multiple verified active Jobs"):
                self._find(client)
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 2)

    def test_all_same_slot_jobs_are_checked_not_just_the_latest(self):
        dead_id, dead_dir, _ = self._job(
            "8", supervisor_pid=0, child_pid=0,
            supervisor_token=None, child_token=None,
        )
        active_id, _, _ = self._job("9", supervisor_pid=42001, child_pid=42002)
        client = cli.OpenCodeCLIClient()
        alive = {41001: False, 41002: False, 42001: True, 42002: True}
        tokens = {42001: "sup-token", 42002: "child-token"}

        def list_for_job(_root, candidate_id):
            if candidate_id == active_id:
                return {
                    42001: f"python --state-dir /data/runtime/opencode/cli_jobs/{active_id}",
                    42002: f"opencode run --file /data/runtime/opencode/cli_jobs/{active_id}/task.md",
                }
            return {}

        with patch.object(cli, "_pid_running", side_effect=lambda pid: alive.get(pid, False)), \
             patch.object(cli, "_process_start_token", side_effect=lambda pid: tokens.get(pid)), \
             patch.object(cli, "_list_job_processes", side_effect=list_for_job):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "Verified active CLI Job"):
                self._find(client)
        # The first dead Job was safely retired; the second active Job still blocks
        # dispatch. Candidate order cannot hide the active process tree.
        self.assertEqual(json.loads((dead_dir / "job.json").read_text())["state"], "interrupted")
        self.assertEqual(len(list(self.jobs.glob("*/job.json"))), 2)

    def test_lifecycle_intent_without_job_id_sees_different_identity_in_same_slot(self):
        job_id, _, _ = self._job("a")
        alive = {41001: True, 41002: True}
        tokens = {41001: "sup-token", 41002: "child-token"}
        listed = {
            41001: f"python --state-dir /data/runtime/opencode/cli_jobs/{job_id}",
            41002: f"opencode run --file /data/runtime/opencode/cli_jobs/{job_id}/task.md",
        }
        p1, p2, p3 = self._probe(alive, tokens, listed)
        with p1, p2, p3:
            decision = reconcile_chunk_intent(
                record={
                    "role": "translator",
                    "model_id": "provider/new-model",
                    "attempt_input_sha": "new-input",
                    "state": "outcome_unknown",
                },
                project_root=self.root,
                worker_slot="translator:slot-1",
            )
        self.assertEqual(decision.action, ACTION_BLOCK_UNKNOWN)
        self.assertEqual(decision.reason, "SLOT_OCCUPIED_BY_DIFFERENT_ACTIVE_IDENTITY")
        self.assertEqual(decision.job_id, job_id)

    def test_dead_job_with_unverified_result_is_only_isolated_for_different_identity(self):
        result = self.root / "ambiguous.md"
        result.write_text("unbound old result", encoding="utf-8")
        _, _, _ = self._job("b", result_path=result)
        client = cli.OpenCodeCLIClient()
        with patch.object(cli, "_pid_running", return_value=False), patch.object(cli, "_list_job_processes", return_value={}):
            with self.assertRaisesRegex(cli.OpenCodeCLIError, "unverified output evidence"):
                self._find(client, model="provider/new-model", signature="new-input", result=result)
            # An isolated different request can proceed without touching the old result.
            found = self._find(client, model="provider/other-model", signature="other-input", result=self.root / "other.md")
        self.assertIsNone(found)
        self.assertEqual(result.read_text(encoding="utf-8"), "unbound old result")


if __name__ == "__main__":
    unittest.main()
