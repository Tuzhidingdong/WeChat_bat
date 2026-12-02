from __future__ import annotations

import json
import multiprocessing
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.model_selection_state import (
    apply_success_preference,
    load_success_preference,
    record_model_success,
)


def _candidate(model_id: str, tier: str = "free", reason: str = "catalog_order") -> dict:
    return {
        "model_id": model_id,
        "availability": "available",
        "pricing_class": tier,
        "selection_reason": reason,
        "dynamic_preference_enabled": True,
    }


def _record(
    root: str | Path,
    *,
    role: str = "translator",
    task_scope: str = "pdf_text_translation",
    model_id: str = "provider/model-b",
    profile_scope: str = "default",
    verified: bool = True,
    enabled: bool = True,
    timestamp: str | None = None,
) -> bool:
    category = {
        "translator": "translator_pdf_text_validation_artifact_provenance",
        "writer": "writer_artifact_receipt_content_structure",
        "reviewer": "reviewer_structured_report_hash_validation",
    }[role]
    return record_model_success(
        root,
        role=role,
        task_scope=task_scope,
        profile_scope=profile_scope,
        model_id=model_id,
        verification_category=category,
        verified=verified,
        enabled=enabled,
        catalog_snapshot_sha256="a" * 64,
        policy_fingerprint="b" * 64,
        timestamp=timestamp,
    )


def _concurrent_state_writer(root: str, index: int) -> None:
    ok = _record(
        root,
        task_scope=f"parallel_scope_{index}",
        model_id=f"provider/model-{index}",
    )
    if not ok:
        raise RuntimeError(f"state write failed for worker {index}")


class DynamicModelSuccessPreferenceTests(unittest.TestCase):
    def test_missing_state_preserves_the_existing_order(self):
        with tempfile.TemporaryDirectory() as temp:
            candidates = [
                _candidate("provider/static-first", reason="static_preferred"),
                _candidate("provider/catalog-second"),
                _candidate("provider/catalog-third"),
                _candidate("paid/premium", tier="paid", reason="cost_order"),
            ]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
            )
            self.assertEqual(
                [item["model_id"] for item in ordered],
                [item["model_id"] for item in candidates],
            )
            self.assertEqual(ordered[0]["selection_reason"], "static_preferred")

    def test_last_success_is_first_within_free_tier_and_keeps_fallback_order(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/model-b"))
            candidates = [
                _candidate("provider/model-a", reason="static_preferred"),
                _candidate("provider/model-c", reason="static_preferred"),
                _candidate("provider/model-b"),
                _candidate("provider/model-d"),
                _candidate("paid/model-e", tier="paid", reason="cost_order"),
            ]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
            )
            self.assertEqual(
                [item["model_id"] for item in ordered],
                [
                    "provider/model-b",
                    "provider/model-a",
                    "provider/model-c",
                    "provider/model-d",
                    "paid/model-e",
                ],
            )
            self.assertEqual(ordered[0]["selection_reason"], "last_success")
            self.assertEqual(ordered[1]["selection_reason"], "static_preferred")

    def test_paid_success_never_moves_a_paid_model_ahead_of_free_models(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="paid/model-c"))
            candidates = [
                _candidate("provider/free-a"),
                _candidate("provider/free-b"),
                _candidate("paid/model-c", tier="paid", reason="cost_order"),
                _candidate("paid/model-d", tier="paid", reason="cost_order"),
            ]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
            )
            self.assertEqual(
                [item["model_id"] for item in ordered],
                [
                    "provider/free-a",
                    "provider/free-b",
                    "paid/model-c",
                    "paid/model-d",
                ],
            )
            self.assertEqual(ordered[2]["selection_reason"], "last_success")

    def test_role_and_task_scopes_are_isolated(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, role="translator", task_scope="pdf_text_translation", model_id="provider/translator"))
            self.assertTrue(_record(temp, role="writer", task_scope="general_article_authoring", model_id="provider/writer"))
            self.assertTrue(_record(temp, role="reviewer", task_scope="wechat_article_editorial_review", model_id="provider/reviewer"))

            base = [_candidate("provider/a"), _candidate("provider/b")]
            for role, scope in (
                ("translator", "pdf_image_translation"),
                ("writer", "paper_article_authoring"),
                ("reviewer", "pdf_translation_review"),
            ):
                ordered = apply_success_preference(
                    temp, base, role=role, task_scope=scope
                )
                self.assertEqual(
                    [item["model_id"] for item in ordered],
                    ["provider/a", "provider/b"],
                )

            self.assertEqual(
                load_success_preference(
                    temp, role="translator", task_scope="pdf_text_translation"
                )["model_id"],
                "provider/translator",
            )

    def test_profile_scope_isolated(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(
                temp,
                model_id="provider/account-a",
                profile_scope="research_subscription",
            ))
            self.assertTrue(_record(
                temp,
                model_id="provider/account-b",
                profile_scope="guoke_lowcarbon",
            ))
            self.assertEqual(
                load_success_preference(
                    temp,
                    role="translator",
                    task_scope="pdf_text_translation",
                    profile_scope="research_subscription",
                )["model_id"],
                "provider/account-a",
            )
            self.assertEqual(
                load_success_preference(
                    temp,
                    role="translator",
                    task_scope="pdf_text_translation",
                    profile_scope="guoke_lowcarbon",
                )["model_id"],
                "provider/account-b",
            )

    def test_unknown_fields_in_existing_state_are_not_carried_forward(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "data/runtime/opencode/model_selection_state.json"
            state_path.parent.mkdir(parents=True)
            payload = {
                "schema_version": 1,
                "records": {
                    "translator|pdf_text_translation|default": {
                        "schema_version": 1,
                        "role": "translator",
                        "task_scope": "pdf_text_translation",
                        "profile_scope": "default",
                        "model_id": "provider/model-b",
                        "last_success_at": datetime.now(timezone.utc).isoformat(),
                        "success_count": 1,
                        "verification_category": "translator_pdf_text_validation_artifact_provenance",
                        "prompt": "private prompt that must not be retained",
                    }
                },
            }
            state_path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertTrue(_record(
                temp,
                task_scope="another_scope",
                model_id="provider/model-c",
            ))
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(
                "prompt",
                persisted["records"]["translator|pdf_text_translation|default"],
            )
            self.assertNotIn("private prompt", state_path.read_text(encoding="utf-8"))

    def test_expired_records_are_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            old_time = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
            self.assertTrue(_record(temp, timestamp=old_time))
            ordered = apply_success_preference(
                temp,
                [_candidate("provider/model-a"), _candidate("provider/model-b")],
                role="translator",
                task_scope="pdf_text_translation",
            )
            self.assertEqual(
                [item["model_id"] for item in ordered],
                ["provider/model-a", "provider/model-b"],
            )

    def test_corrupt_and_unknown_schema_files_fall_back_to_static_order(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "data/runtime/opencode/model_selection_state.json"
            state_path.parent.mkdir(parents=True)
            candidates = [_candidate("provider/model-a"), _candidate("provider/model-b")]

            state_path.write_text("{not-json", encoding="utf-8")
            ordered = apply_success_preference(
                temp, candidates, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])

            state_path.write_text(
                json.dumps({"schema_version": 999, "records": {}}),
                encoding="utf-8",
            )
            ordered = apply_success_preference(
                temp, candidates, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])

    def test_model_removed_from_current_route_is_never_reintroduced(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/removed-model"))
            candidates = [_candidate("provider/current-a"), _candidate("provider/current-b")]
            ordered = apply_success_preference(
                temp, candidates, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual(
                [x["model_id"] for x in ordered],
                ["provider/current-a", "provider/current-b"],
            )
            self.assertNotIn("provider/removed-model", [x["model_id"] for x in ordered])

    def test_unavailable_or_unpriced_candidate_is_not_promoted(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/model-b"))
            candidates = [
                _candidate("provider/model-a"),
                _candidate("provider/model-b"),
            ]
            candidates[1]["availability"] = "unavailable"
            ordered = apply_success_preference(
                temp, candidates, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])
            self.assertEqual(ordered[1]["selection_reason"], "catalog_order")

            candidates[1]["availability"] = "available"
            candidates[1]["pricing_class"] = "unknown"
            ordered = apply_success_preference(
                temp, candidates, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])

    def test_cooldown_blocks_dynamic_promotion(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/model-b"))
            candidates = [_candidate("provider/model-a"), _candidate("provider/model-b")]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
                is_model_available=lambda model_id: model_id != "provider/model-b",
            )
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])
            self.assertEqual(ordered[1]["selection_reason"], "cooldown_skip")

    def test_active_job_bypasses_dynamic_preference_and_keeps_original_candidate_list(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/model-b"))
            candidates = [_candidate("provider/model-a"), _candidate("provider/model-b")]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
                active_job={"job_id": "existing-job", "model_id": "provider/model-a"},
            )
            self.assertIs(ordered, candidates)
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])

    def test_disabled_feature_toggle_keeps_static_order(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(_record(temp, model_id="provider/model-b"))
            candidates = [_candidate("provider/model-a"), _candidate("provider/model-b")]
            ordered = apply_success_preference(
                temp,
                candidates,
                role="translator",
                task_scope="pdf_text_translation",
                enabled=False,
            )
            self.assertIs(ordered, candidates)
            self.assertEqual([x["model_id"] for x in ordered], ["provider/model-a", "provider/model-b"])

    def test_unverified_or_unsupported_success_cannot_be_written(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(_record(temp, verified=False))
            self.assertFalse(record_model_success(
                temp,
                role="translator",
                task_scope="pdf_text_translation",
                model_id="provider/model-b",
                verification_category="worker_completed_only",
                verified=True,
            ))
            self.assertIsNone(
                load_success_preference(
                    temp, role="translator", task_scope="pdf_text_translation"
                )
            )

    def test_success_count_and_audit_fingerprints_are_persisted(self):
        with tempfile.TemporaryDirectory() as temp:
            now = datetime.now(timezone.utc)
            self.assertTrue(_record(temp, timestamp=now.isoformat()))
            self.assertTrue(_record(temp, timestamp=(now + timedelta(seconds=1)).isoformat()))
            record = load_success_preference(
                temp, role="translator", task_scope="pdf_text_translation"
            )
            self.assertEqual(record["success_count"], 2)
            self.assertEqual(record["catalog_snapshot_sha256"], "a" * 64)
            self.assertEqual(record["policy_fingerprint"], "b" * 64)
            state_text = (
                Path(temp) / "data/runtime/opencode/model_selection_state.json"
            ).read_text(encoding="utf-8")
            self.assertNotIn("prompt", state_text.lower())
            self.assertNotIn("cookie", state_text.lower())
            self.assertNotIn("token", state_text.lower())

    def test_cross_process_writes_do_not_lose_independent_scopes(self):
        with tempfile.TemporaryDirectory() as temp:
            context = multiprocessing.get_context("spawn")
            processes = [
                context.Process(target=_concurrent_state_writer, args=(temp, index))
                for index in range(4)
            ]
            for process in processes:
                process.start()
            for process in processes:
                process.join(30)
            for process in processes:
                self.assertFalse(process.is_alive(), "state writer process did not finish")
                self.assertEqual(process.exitcode, 0)
            for index in range(4):
                record = load_success_preference(
                    temp,
                    role="translator",
                    task_scope=f"parallel_scope_{index}",
                )
                self.assertEqual(record["model_id"], f"provider/model-{index}")


if __name__ == "__main__":
    unittest.main()
