from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.worker_artifacts import (
    PROTOCOL,
    consume_worker_artifact,
    prepare_worker_artifact,
    worker_artifact_paths,
    worker_artifact_is_usable,
    worker_attempt_output_path,
    promote_worker_artifact,
    consume_legacy_worker_artifact,
)


class WorkerArtifactProtocolTests(unittest.TestCase):
    def test_controller_prepares_worker_final_response_for_existing_protocol(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "slot1.md"
            content = "# 标题\n" + "正文" * 800
            marker = prepare_worker_artifact(
                target, content=content, role="writer",
                model_id="opencode-go/test-free", input_signature="input-sha",
            )
            self.assertTrue(marker["ready"])
            self.assertEqual(marker["content_sha256"], hashlib.sha256(content.encode("utf-8")).hexdigest())
            self.assertEqual(marker["size_bytes"], len(content.encode("utf-8")))
            receipt = consume_worker_artifact(
                target, role="writer", model_id="opencode-go/test-free",
                input_signature="input-sha", job_id="cli-123",
                remote_job_state="completed",
            )
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["artifact_state"], "ARTIFACT_READY_CONFIRMED")
            self.assertEqual(target.read_text(encoding="utf-8"), content)

    def test_empty_worker_final_response_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "empty"):
                prepare_worker_artifact(
                    Path(temp) / "result.md", content=" ",
                    role="writer", model_id="opencode-go/test", input_signature="sig",
                )

    def test_ready_artifact_snapshot_keeps_remote_state_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "slot1.md"
            paths = worker_artifact_paths(target)
            content = "# 标题\n" + "正文" * 800
            data = content.encode("utf-8")
            paths["staging"].write_bytes(data)
            paths["ready"].write_text(json.dumps({
                "protocol": PROTOCOL, "schema_version": 1, "ready": True,
                "role": "writer", "model_id": "opencode-go/test-free",
                "input_signature": "input-sha",
                "content_sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }), encoding="utf-8")
            receipt = consume_worker_artifact(
                target, role="writer", model_id="opencode-go/test-free",
                input_signature="input-sha", job_id="job-123",
                remote_job_state="running",
            )
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["artifact_state"], "ARTIFACT_READY_UNCONFIRMED")
            self.assertEqual(receipt["remote_job_state"], "running")
            self.assertEqual(receipt["job_id"], "job-123")
            self.assertEqual(target.read_text(encoding="utf-8"), content)
            stored = json.loads(paths["receipt"].read_text(encoding="utf-8"))
            self.assertEqual(stored["output_sha256"], receipt["output_sha256"])

    def test_remote_completed_without_verified_receipt_is_not_usable(self):
        self.assertFalse(worker_artifact_is_usable(
            None, content_valid=True, output_sha256="a" * 64, remote_job_state="completed"
        ))
        self.assertFalse(worker_artifact_is_usable(
            {"protocol": PROTOCOL, "artifact_state": "ARTIFACT_READY_UNCONFIRMED"},
            content_valid=True, output_sha256="a" * 64, remote_job_state="completed"
        ))

    def test_verified_artifact_can_be_used_before_remote_job_completes(self):
        receipt = {
            "protocol": PROTOCOL,
            "artifact_state": "ARTIFACT_READY_UNCONFIRMED",
            "output_sha256": "a" * 64,
        }
        self.assertTrue(worker_artifact_is_usable(
            receipt, content_valid=True, output_sha256="a" * 64, remote_job_state="running"
        ))
        self.assertFalse(worker_artifact_is_usable(
            receipt, content_valid=False, output_sha256="a" * 64, remote_job_state="running"
        ))
        self.assertFalse(worker_artifact_is_usable(
            receipt, content_valid=True, output_sha256="a" * 64, remote_job_state="failed"
        ))

    def test_modified_snapshot_is_rejected_even_when_content_shape_is_valid(self):
        receipt = {
            "protocol": PROTOCOL,
            "artifact_state": "ARTIFACT_READY_UNCONFIRMED",
            "output_sha256": "a" * 64,
        }
        self.assertFalse(worker_artifact_is_usable(
            receipt, content_valid=True, output_sha256="b" * 64,
            remote_job_state="running",
        ))

    def test_wrong_input_or_role_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "translation.md"
            paths = worker_artifact_paths(target)
            paths["staging"].write_text("翻译结果 42", encoding="utf-8")
            paths["ready"].write_text(json.dumps({
                "protocol": PROTOCOL, "schema_version": 1, "ready": True,
                "role": "translator", "model_id": "model-a",
                "input_signature": "wrong-input",
            }), encoding="utf-8")
            self.assertIsNone(consume_worker_artifact(
                target, role="translator", model_id="model-a",
                input_signature="expected-input", job_id="job-2",
                remote_job_state="running",
            ))
            self.assertFalse(target.exists())

    def test_ready_marker_hash_or_size_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "artifact.md"
            prepared = prepare_worker_artifact(
                target, content="verified source content",
                role="writer", model_id="opencode-go/test-free",
                input_signature="input-sha",
            )
            paths = worker_artifact_paths(target)
            paths["staging"].write_text("tampered but valid UTF-8", encoding="utf-8")
            self.assertIsNone(consume_worker_artifact(
                target, role="writer", model_id="opencode-go/test-free",
                input_signature="input-sha", job_id="job-123",
                remote_job_state="running",
            ))
            self.assertFalse(target.exists())
            self.assertEqual(prepared["content_sha256"], hashlib.sha256(
                b"verified source content"
            ).hexdigest())

    def test_ready_marker_without_staging_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "artifact.md"
            worker_artifact_paths(target)["ready"].write_text("{}", encoding="utf-8")
            self.assertIsNone(consume_worker_artifact(
                target, role="writer", model_id="m", input_signature="s",
                job_id="job", remote_job_state="running",
            ))


    def test_attempt_paths_are_isolated_from_formal_output_and_each_other(self):
        with tempfile.TemporaryDirectory() as temp:
            formal = Path(temp) / "slot1.md"
            first = worker_attempt_output_path(formal, "attempt-001")
            second = worker_attempt_output_path(formal, "attempt-002")
            self.assertNotEqual(first, second)
            self.assertNotEqual(worker_artifact_paths(first), worker_artifact_paths(second))
            self.assertNotEqual(worker_artifact_paths(first), worker_artifact_paths(formal))
            self.assertEqual(first, Path(temp) / ".worker_attempts" / "slot1.md" / "attempt-001" / "slot1.md")

    def test_validated_attempt_promotes_and_archives_previous_formal_files(self):
        with tempfile.TemporaryDirectory() as temp:
            formal = Path(temp) / "slot1.md"
            old_bytes = b"# Previously verified article\nprevious body\n"
            formal.write_bytes(old_bytes)
            formal_paths = worker_artifact_paths(formal)
            previous = {
                "staging": b"previous staging",
                "ready": b'{"previous": true}\n',
                "receipt": b'{"previous_receipt": true}\n',
            }
            for key, data in previous.items():
                formal_paths[key].write_bytes(data)

            attempt_id = "attempt-validated-01"
            attempt = worker_attempt_output_path(formal, attempt_id)
            identity = {
                "attempt_id": attempt_id,
                "job_id": "cli-attempt-01",
                "role": "writer",
                "worker_slot": "writer_slot_1",
                "model_id": "opencode-go/free-model",
                "input_signature": "input-sha",
                "task_sha256": "a" * 64,
                "agent_policy_sha256": "b" * 64,
                "catalog_snapshot_sha256": "c" * 64,
                "catalog_fetched_at": "2026-12-02T10:00:00+08:00",
                "policy_fingerprint": "d" * 64,
            }
            content = "# 新文章\n" + "这是经过验收的正文。" * 100
            marker = prepare_worker_artifact(
                attempt, content=content, role="writer",
                model_id="opencode-go/free-model", input_signature="input-sha",
                identity=identity,
            )
            self.assertEqual(marker["attempt_id"], attempt_id)
            self.assertEqual(marker["task_sha256"], "a" * 64)
            self.assertEqual(marker["agent_policy_sha256"], "b" * 64)
            receipt = consume_worker_artifact(
                attempt, role="writer", model_id="opencode-go/free-model",
                input_signature="input-sha", job_id="cli-attempt-01",
                remote_job_state="completed", expected_identity=identity,
            )
            self.assertIsNotNone(receipt)
            promoted = promote_worker_artifact(
                attempt, formal, receipt=receipt, expected_identity=identity,
            )

            self.assertTrue(promoted["promoted"])
            self.assertEqual(formal.read_text(encoding="utf-8"), content)
            for key, old_data in previous.items():
                archive = promoted["archive_manifest"][key]
                archived_path = Path(archive["path"])
                self.assertEqual(archived_path.read_bytes(), old_data)
                self.assertEqual(
                    archive["sha256"], hashlib.sha256(old_data).hexdigest()
                )
            self.assertEqual(
                promoted["archive_manifest"]["final"]["sha256"],
                hashlib.sha256(old_bytes).hexdigest(),
            )
            final_receipt = json.loads(formal_paths["receipt"].read_text(encoding="utf-8"))
            self.assertTrue(final_receipt["promoted"])
            self.assertEqual(final_receipt["attempt_id"], attempt_id)

            # Simulate a controller crash after replacing the formal document
            # but before publishing all formal sidecars / committing the journal.
            journal_path = attempt.parent / "promotion.json"
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            journal["state"] = "prepared"
            journal_path.write_text(json.dumps(journal), encoding="utf-8")
            formal_paths["staging"].unlink()
            formal_paths["ready"].unlink()
            formal_paths["receipt"].unlink()

            # Re-entry restores the missing sidecars, commits the same promotion,
            # and does not archive the newly promoted formal output as old content.
            again = promote_worker_artifact(
                attempt, formal, receipt=receipt, expected_identity=identity,
            )
            self.assertTrue(again["promoted"])
            self.assertEqual(formal.read_text(encoding="utf-8"), content)
            self.assertTrue(formal_paths["staging"].is_file())
            self.assertTrue(formal_paths["ready"].is_file())
            self.assertTrue(formal_paths["receipt"].is_file())
            self.assertEqual(
                json.loads(journal_path.read_text(encoding="utf-8"))["state"],
                "committed",
            )

    def test_promotion_identity_mismatch_never_changes_formal_output(self):
        with tempfile.TemporaryDirectory() as temp:
            formal = Path(temp) / "translation.md"
            old = "原来已经验证通过的正式译文。"
            formal.write_text(old, encoding="utf-8")
            attempt_id = "attempt-mismatch"
            attempt = worker_attempt_output_path(formal, attempt_id)
            identity = {
                "attempt_id": attempt_id, "job_id": "cli-22",
                "role": "translator", "worker_slot": "chunk_1",
                "model_id": "opencode-go/model-a", "input_signature": "sig-1",
            }
            prepare_worker_artifact(
                attempt, content="新候选译文", role="translator",
                model_id="opencode-go/model-a", input_signature="sig-1",
                identity=identity,
            )
            receipt = consume_worker_artifact(
                attempt, role="translator", model_id="opencode-go/model-a",
                input_signature="sig-1", job_id="cli-22",
                remote_job_state="completed", expected_identity=identity,
            )
            self.assertIsNotNone(receipt)
            wrong_identity = dict(identity, model_id="opencode-go/model-b")
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                promote_worker_artifact(
                    attempt, formal, receipt=receipt,
                    expected_identity=wrong_identity,
                )
            self.assertEqual(formal.read_text(encoding="utf-8"), old)



    def test_legacy_inflight_job_isolated_without_changing_formal_document_or_sidecars(self):
        with tempfile.TemporaryDirectory() as temp:
            formal = Path(temp) / "body_0006.zh.md"
            previous_document = b"# Previously verified translation\nverified body\n"
            formal.write_bytes(previous_document)

            legacy_content = "恢复中的旧 Job 候选译文。" * 40 + "\n"
            prepare_worker_artifact(
                formal,
                content=legacy_content,
                role="translator",
                model_id="opencode-go/legacy-model",
                input_signature="same-input-signature",
            )
            formal_paths = worker_artifact_paths(formal)
            previous_sidecars = {
                "staging": formal_paths["staging"].read_bytes(),
                "ready": formal_paths["ready"].read_bytes(),
                "receipt": b'{"older_receipt":"keep-me"}\n',
            }
            formal_paths["receipt"].write_bytes(previous_sidecars["receipt"])

            attempt = worker_attempt_output_path(formal, "legacy-resume-001")
            receipt = consume_legacy_worker_artifact(
                formal,
                attempt,
                role="translator",
                model_id="opencode-go/legacy-model",
                input_signature="same-input-signature",
                job_id="legacy-job-006",
                remote_job_state="completed",
                session_id="legacy-session",
            )

            self.assertIsNotNone(receipt)
            self.assertTrue(receipt["legacy_resume_isolated"])
            self.assertEqual(receipt["job_id"], "legacy-job-006")
            self.assertEqual(attempt.read_text(encoding="utf-8"), legacy_content)
            attempt_paths = worker_artifact_paths(attempt)
            self.assertEqual(attempt_paths["staging"].read_bytes(), previous_sidecars["staging"])
            self.assertEqual(attempt_paths["ready"].read_bytes(), previous_sidecars["ready"])
            isolated_receipt = json.loads(attempt_paths["receipt"].read_text(encoding="utf-8"))
            self.assertEqual(isolated_receipt["output_sha256"], receipt["output_sha256"])

            # The old CLI's formal-folder staging/ready files may be consumed,
            # but the previously validated formal bytes must be restored exactly.
            self.assertEqual(formal.read_bytes(), previous_document)
            for key, old_bytes in previous_sidecars.items():
                self.assertEqual(formal_paths[key].read_bytes(), old_bytes)

            promoted = promote_worker_artifact(attempt, formal, receipt=receipt)
            self.assertTrue(promoted["promoted"])
            self.assertEqual(formal.read_text(encoding="utf-8"), legacy_content)
            self.assertEqual(
                Path(promoted["archive_manifest"]["final"]["path"]).read_bytes(),
                previous_document,
            )
            for key, old_bytes in previous_sidecars.items():
                archive = promoted["archive_manifest"][key]
                self.assertEqual(Path(archive["path"]).read_bytes(), old_bytes)



if __name__ == "__main__":
    unittest.main()
