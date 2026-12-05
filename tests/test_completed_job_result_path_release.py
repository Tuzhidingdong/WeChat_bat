import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts.opencode_cli_runner import release_completed_job_result_claims


class CompletedJobResultPathReleaseTests(unittest.TestCase):
    def _make_job(self, root: Path, claimed: Path, content: str, *, state="completed", hash_override=None):
        claimed.parent.mkdir(parents=True, exist_ok=True)
        job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / ("cli-" + "a" * 32)
        job_dir.mkdir(parents=True)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        (job_dir / "job.json").write_text(json.dumps({
            "job_id": job_dir.name,
            "role": "reviewer",
            "state": state,
            "result_path": str(claimed),
            "input_signature": "sig-old",
        }, ensure_ascii=False), encoding="utf-8")
        (job_dir / "recovery_receipt.json").write_text(json.dumps({
            "output_sha256": hash_override or digest,
        }, ensure_ascii=False), encoding="utf-8")
        (job_dir / "recovered_result.md").write_text(content, encoding="utf-8")
        return job_dir, digest

    def test_releases_completed_job_and_preserves_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = '{"overall_verdict": "FAIL"}'
            job_dir, digest = self._make_job(root, claimed, content)
            archived.write_text(content, encoding="utf-8")

            released = release_completed_job_result_claims(
                root, claimed, archived_result_path=archived, expected_sha256=digest
            )

            self.assertEqual(released, [job_dir.name])
            record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(os.path.normcase(Path(record["result_path"]).resolve()), os.path.normcase(archived.resolve()))
            self.assertEqual(os.path.normcase(Path(record["original_result_path"]).resolve()), os.path.normcase(claimed.resolve()))
            self.assertEqual(record["state"], "completed")
            self.assertTrue((job_dir / "result_path_release.json").is_file())
            self.assertEqual((job_dir / "recovered_result.md").read_text(encoding="utf-8"), content)

    def test_trailing_newline_difference_is_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = '{"overall_verdict": "FAIL"}'
            job_dir, digest = self._make_job(root, claimed, content)
            archived.write_text(content + "\n", encoding="utf-8")
            archived_digest = hashlib.sha256(archived.read_bytes()).hexdigest()

            released = release_completed_job_result_claims(
                root, claimed, archived_result_path=archived,
                expected_sha256=archived_digest,
            )

            self.assertEqual(released, [job_dir.name])
            record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(os.path.normcase(Path(record["result_path"]).resolve()), os.path.normcase(archived.resolve()))

    def test_receipt_hash_mismatch_does_not_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = "report"
            job_dir, digest = self._make_job(root, claimed, content, hash_override="0" * 64)
            archived.write_text(content, encoding="utf-8")

            released = release_completed_job_result_claims(root, claimed, archived_result_path=archived)

            self.assertEqual(released, [])
            record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(record["result_path"], str(claimed))

    def test_running_job_is_not_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = "report"
            job_dir, _ = self._make_job(root, claimed, content, state="running")
            archived.write_text(content, encoding="utf-8")

            released = release_completed_job_result_claims(root, claimed, archived_result_path=archived)

            self.assertEqual(released, [])

    def test_expected_hash_mismatch_does_not_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = "report"
            job_dir, _ = self._make_job(root, claimed, content)
            archived.write_text(content, encoding="utf-8")

            released = release_completed_job_result_claims(
                root, claimed, archived_result_path=archived, expected_sha256="f" * 64
            )

            self.assertEqual(released, [])

    def test_release_before_job_local_recovery_uses_recorded_final_text_hash(self):
        """Quality-fail archiving can precede the supervisor's recovery copy.

        The completed job record already stores the verified final-text hash;
        that is sufficient evidence to release the reused output path.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            content = '{"overall_verdict": "FAIL"}'
            job_dir, digest = self._make_job(root, claimed, content)
            (job_dir / "recovery_receipt.json").unlink()
            (job_dir / "recovered_result.md").unlink()
            record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            record["final_text_sha256"] = digest
            (job_dir / "job.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            archived.write_text(content + "\n", encoding="utf-8")

            released = release_completed_job_result_claims(
                root, claimed, archived_result_path=archived,
                expected_sha256=hashlib.sha256(archived.read_bytes()).hexdigest(),
            )

            self.assertEqual(released, [job_dir.name])
            updated = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(os.path.normcase(Path(updated["result_path"]).resolve()), os.path.normcase(archived.resolve()))
            audit = json.loads((job_dir / "result_path_release.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["evidence_source"], "job_final_text_sha256")
            self.assertIsNone(audit["receipt_path"])

    def test_missing_evidence_without_recorded_hash_does_not_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claimed = root / "run" / "review_report.md"
            archived = root / "run" / "review_report.round1.fail.md"
            job_dir, _ = self._make_job(root, claimed, "report")
            (job_dir / "recovery_receipt.json").unlink()
            (job_dir / "recovered_result.md").unlink()
            archived.write_text("report", encoding="utf-8")

            released = release_completed_job_result_claims(root, claimed, archived_result_path=archived)

            self.assertEqual(released, [])
            record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(record["result_path"], str(claimed))


if __name__ == "__main__":
    unittest.main()
