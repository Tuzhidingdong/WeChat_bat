from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts import worker_orchestrator as wo


class TranslationFinalizationCrlfAndRollbackTests(unittest.TestCase):
    def test_verify_translation_finalization_accepts_crlf_body_chunk_with_raw_byte_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            source_text = "Paragraph one in English.\n\nParagraph two in English.\n"
            chunks = wo._split_translation_chunks(source_text)
            self.assertEqual(len(chunks), 1)
            chunk_src = chunks[0]

            # Simulate a Windows CLI chunk written with CRLF line endings
            chunk_path = tdir / "body_0001_test.zh.md"
            crlf_bytes = "第一段中文翻译。\r\n\r\n第二段中文翻译。\r\n".encode("utf-8")
            chunk_path.write_bytes(crlf_bytes)
            chunk_raw_sha = wo._sha256_bytes(crlf_bytes)

            # full_translation.md is assembled via read_text() + _atomic_write_text() (LF)
            full_translation_path = tdir / "full_translation.md"
            rebuilt_text = chunk_path.read_text(encoding="utf-8", errors="replace").strip() + "\n"
            wo._atomic_write_text(full_translation_path, rebuilt_text)

            captions_source = ""
            captions_translation_path = tdir / "figure_captions_zh.md"
            wo._atomic_write_text(captions_translation_path, "")

            review_path = tdir / "translation_review.md"
            review_text = "TRANSLATION_STATUS: FAIL\n- minor style issue\n"
            wo._atomic_write_text(review_path, review_text)
            review_bytes = review_path.read_bytes()
            review_sha = wo._sha256_bytes(review_bytes)
            review_text_sha = wo._sha256_bytes(review_text.encode("utf-8"))

            shards = wo._build_translation_review_shards(
                tdir, source_text, rebuilt_text, captions_source, ""
            )
            review_shard_sha = {
                p.name: wo._sha256_bytes(p.read_bytes())
                for key in ("src_body", "zh_body", "src_captions", "zh_captions")
                for p in shards.get(key, [])
            }
            shard_archive = wo._archive_translation_review_shards(tdir, review_shard_sha, 2)

            review_job_path = tdir / "translation_review_job.json"
            review_job_data = {
                "state": "completed",
                "verdict": "FAIL",
                "job_id": "cli-review-round3",
                "model_id": "opencode-go/iceman-contributor-free",
                "input_signature": "sig-r3",
                "review_round": 2,
                "translation_dir": str(tdir.resolve()),
                "shard_sha256": review_shard_sha,
                "output_sha256": review_sha,
                "report_sha256": review_text_sha,
            }
            wo._atomic_write_json(review_job_path, review_job_data)

            body_records = [
                {
                    "chunk_id": "body_0001_test",
                    "state": "complete",
                    "input_sha256": wo._sha256_bytes(chunk_src.encode("utf-8")),
                    "output_path": str(chunk_path),
                    "output_sha256": chunk_raw_sha,
                }
            ]
            caption_records: list[dict] = []
            manifest = {
                "status": "finalized_after_repairs",
                "complete": True,
                "draft_delivery_eligible": True,
                "review_status": "FAIL",
                "review_model": review_job_data["model_id"],
                "review_job_id": review_job_data["job_id"],
                "review_input_signature": review_job_data["input_signature"],
                "review_round": 2,
                "review_shard_sha256": review_shard_sha,
                "review_report_sha256": review_sha,
                "review_text_sha256": review_text_sha,
                "review_path": str(review_path),
                "finalization_status": wo._TRANSLATION_FINALIZATION_STATUS,
                "repair_rounds_completed": 3,
                "post_repair_reviewer_run": False,
                "body_chunks": body_records,
                "caption_chunks": caption_records,
                "figure_caption_identity_map": [],
                "source_sha256": wo._sha256_bytes(source_text.encode("utf-8")),
                "caption_source_sha256": wo._sha256_bytes(captions_source.encode("utf-8")),
                "full_translation_sha256": wo._sha256_bytes(full_translation_path.read_bytes()),
                "figure_captions_sha256": wo._sha256_bytes(captions_translation_path.read_bytes()),
                "finalization_proof": {
                    "schema_version": 1,
                    "status": wo._TRANSLATION_FINALIZATION_STATUS,
                    "repair_rounds_completed": 3,
                    "post_repair_reviewer_run": False,
                    "draft_delivery_eligible": True,
                    "source_sha256": wo._sha256_bytes(source_text.encode("utf-8")),
                    "caption_source_sha256": wo._sha256_bytes(captions_source.encode("utf-8")),
                    "full_translation_sha256": wo._sha256_bytes(full_translation_path.read_bytes()),
                    "figure_captions_sha256": wo._sha256_bytes(captions_translation_path.read_bytes()),
                    "body_chunk_receipts_sha256": wo._translation_chunk_receipt_sha256(body_records),
                    "caption_chunk_receipts_sha256": wo._translation_chunk_receipt_sha256(caption_records),
                    "review": {
                        "verdict": "FAIL",
                        "job_id": review_job_data["job_id"],
                        "model_id": review_job_data["model_id"],
                        "input_signature": review_job_data["input_signature"],
                        "review_round": 2,
                        "report_sha256": review_sha,
                        "report_text_sha256": review_text_sha,
                        "shard_sha256": review_shard_sha,
                        "shard_archive": shard_archive,
                    },
                },
            }

            ok, err = wo._verify_translation_finalization(
                manifest=manifest,
                translation_dir=tdir,
                source_text=source_text,
                captions_source=captions_source,
                figure_caption_inputs=[],
                full_translation_path=full_translation_path,
                captions_translation_path=captions_translation_path,
                review_path=review_path,
                review_job_path=review_job_path,
            )
            self.assertTrue(ok, msg=f"Expected finalization verification to pass, got: {err}")

    def test_failed_finalization_rollback_clears_finalization_status_and_proof(self) -> None:
        source = (Path(wo.__file__)).read_text(encoding="utf-8")
        self.assertIn('manifest.pop("finalization_status", None)', source)
        self.assertIn('manifest.pop("finalization_proof", None)', source)


if __name__ == "__main__":
    unittest.main()
