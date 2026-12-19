import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import opencode_cli_runner as cli
from scripts import worker_orchestrator as wo


class TestReviewerAttemptResultPath20261219(unittest.TestCase):
    def test_pre_dispatch_blocked_record_recognizes_20261219_overlap_error(self):
        rec = {
            "state": "outcome_unknown",
            "input_signature": "sig-abc",
            "model_id": "opencode-go/iceman-contributor-free",
            "job_created": None,
            "error": (
                "Completed CLI Job cli-31a28c7896be4f8fa01e6ad5dcd6957c has a verified result "
                "for a different identity, but its output path overlaps this request. "
                "The Job-local evidence was preserved; no output was overwritten."
            ),
        }
        self.assertTrue(wo._is_pre_dispatch_blocked_record(rec))

        # A real in-flight record with a job_id must NEVER be treated as pre-dispatch blocked.
        rec_with_job = dict(rec, job_id="cli-1234567890abcdef")
        self.assertFalse(wo._is_pre_dispatch_blocked_record(rec_with_job))

        # A genuine unknown-outcome record with no pre-dispatch message must remain active.
        rec_real_unknown = {
            "state": "outcome_unknown",
            "input_signature": "sig-abc",
            "model_id": "opencode-go/iceman-contributor-free",
            "error": "socket hang up while awaiting job start response",
        }
        self.assertFalse(wo._is_pre_dispatch_blocked_record(rec_real_unknown))

    def test_per_attempt_result_path_is_distinct_per_model_and_attempt(self):
        base = Path("/tmp/translation_review.md")
        p1 = wo._make_reviewer_attempt_result_path(base, "r1_a4_nvidia/nemotron-3-nano")
        p2 = wo._make_reviewer_attempt_result_path(base, "r1_a5_opencode-go/iceman-contributor-free")
        self.assertNotEqual(p1, base)
        self.assertNotEqual(p2, base)
        self.assertNotEqual(p1, p2)
        self.assertEqual(p1.parent, base.parent)
        self.assertEqual(p1.suffix, ".md")
        self.assertEqual(p2.suffix, ".md")

    def test_non_overlapping_attempt_result_path_unblocks_next_reviewer_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / "data" / "runtime" / "opencode" / "cli_jobs"
            job_id = "cli-" + "a" * 32
            job_dir = jobs_dir / job_id
            job_dir.mkdir(parents=True, exist_ok=True)

            old_result = root / "translation" / "translation_review.md"
            old_result.parent.mkdir(parents=True, exist_ok=True)
            invalid_text = "Malformed reviewer output without TRANSLATION_STATUS header."
            text_sha = hashlib.sha256(invalid_text.encode("utf-8")).hexdigest()

            events_path = job_dir / "events.jsonl"
            events_path.write_text(
                json.dumps({
                    "type": "text",
                    "part": {"type": "text", "messageID": "msg-1", "text": invalid_text},
                }) + "\n"
                + json.dumps({
                    "type": "step_finish",
                    "part": {"type": "step-finish", "messageID": "msg-1", "reason": "stop"},
                }) + "\n",
                encoding="utf-8",
            )
            record = {
                "schema_version": 1,
                "job_id": job_id,
                "attempt_id": job_id,
                "chunk_id": job_id,
                "role": "reviewer",
                "worker_slot": "paper_translation_review_scope_r0_sig12345",
                "model_id": "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
                "input_signature": "sig1234567890",
                "task_sha256": "task-old",
                "agent_policy_sha256": "agent-old",
                "result_path": str(old_result.resolve()),
                "artifact_path": None,
                "events_path": str(events_path.resolve()),
                "pid": 2244,
                "supervisor_pid": 2244,
                "process_start_token": "windows:134405640616060419",
                "state": "completed",
                "created_at": "2026-12-19T01:00:01+00:00",
                "finished_at": "2026-12-19T01:05:00+00:00",
                "exit_code": 0,
                "terminal_reason": "stop",
                "requested_session_id": None,
                "final_text_sha256": text_sha,
            }
            (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
            (job_dir / f"{job_id}.supervisor.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "job_id": job_id,
                    "attempt_id": job_id,
                    "chunk_id": job_id,
                    "supervisor_pid": 2244,
                    "child_pid": 17540,
                    "child_exit_code": 0,
                    "remote_state": "completed",
                    "local_state": "result_collected",
                    "output_path": str(events_path.resolve()),
                    "updated_at": "2026-12-19T01:05:00+00:00",
                }),
                encoding="utf-8",
            )

            client = cli.OpenCodeCLIClient()
            new_attempt_result = wo._make_reviewer_attempt_result_path(
                old_result, "r1_a5_opencode-go/iceman-contributor-free"
            )

            with patch.object(cli, "_pid_running", return_value=False), \
                 patch.object(cli, "_list_job_processes", return_value={}):
                # With a per-attempt result_path, the next model is NOT blocked by the old job.
                active = client._find_active_worker(
                    root,
                    role="reviewer",
                    worker_slot="paper_translation_review_scope_r0_sig12345",
                    model_id="opencode-go/iceman-contributor-free",
                    input_signature="sig1234567890",
                    task_sha256="task-old",
                    agent_policy_sha256="agent-old",
                    artifact_path=None,
                    result_path=str(new_attempt_result.resolve()),
                )
                self.assertIsNone(active)
                # Old job's evidence was preserved in its own job directory.
                self.assertTrue((job_dir / "recovered_result.md").is_file())

                # Reusing the exact same canonical result_path still raises a clear pre-dispatch block.
                with self.assertRaises(cli.OpenCodeCLIError) as ctx:
                    client._find_active_worker(
                        root,
                        role="reviewer",
                        worker_slot="paper_translation_review_scope_r0_sig12345",
                        model_id="opencode-go/iceman-contributor-free",
                        input_signature="sig1234567890",
                        task_sha256="task-old",
                        agent_policy_sha256="agent-old",
                        artifact_path=None,
                        result_path=str(old_result.resolve()),
                    )
                self.assertIn("output path overlaps this request", str(ctx.exception))
                self.assertIn("No Worker was dispatched", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
