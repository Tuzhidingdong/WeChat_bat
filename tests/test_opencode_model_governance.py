from __future__ import annotations

import subprocess
import json
import tempfile
import unittest
from pathlib import Path

from scripts.opencode_model_catalog import ModelCatalogError, load_model_catalog
from scripts.opencode_model_router import rank_models


def make_model(model_id, input_rate, output_rate, cache_read=0, cache_write=0):
    return {
        "id": model_id,
        "name": model_id,
        "context_length": 128000,
        "top_provider": {"max_completion_tokens": 16000},
        "cost": {
            "text": {
                "input": {
                    "price": input_rate,
                    "cache": {"read": cache_read, "write": cache_write},
                },
                "output": {"price": output_rate},
            }
        },
    }


def make_opencode_model(provider, model_id, input_rate=0, output_rate=0, cache_read=0, cache_write=0):
    return {
        "id": model_id,
        "providerID": provider,
        "name": f"{provider} {model_id}",
        "type": "chat",
        "status": "active",
        "enabled": True,
        "limit": {"context": 128000, "output": 16000},
        "capabilities": {"tools": True, "input": ["text", "image"], "output": ["text"]},
        "variants": [],
        "cost": [{"input": input_rate, "output": output_rate,
                  "cache": {"read": cache_read, "write": cache_write}}],
    }


class ModelCatalogTests(unittest.TestCase):
    def test_live_project_catalog_is_lossless_and_uses_provider_qualified_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache, meta = root / "models.json", root / "models.meta.json"
            payload = {"data": [
                make_opencode_model("openai", "shared-model"),
                make_opencode_model("anthropic", "shared-model"),
            ]}
            calls = []

            def cli_runner(executable, arguments, timeout, cwd):
                calls.append((executable, arguments, timeout, cwd))
                return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

            snapshot = load_model_catalog(
                cache, meta, project_root=root, timeout_seconds=30,
                cli_executable="opencode", cli_runner=cli_runner,
            )
            self.assertEqual(snapshot.source, "live")
            self.assertEqual(snapshot.models, payload["data"])
            self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), payload["data"])
            metadata = json.loads(meta.read_text(encoding="utf-8"))
            self.assertEqual(metadata["model_count"], 2)
            self.assertEqual(metadata["scope"], "project_enabled_chat_models")
            self.assertEqual(metadata["snapshot_sha256"], snapshot.snapshot_sha256)
            self.assertEqual(calls[0][0], "opencode")
            self.assertEqual(calls[0][1][:3], ["api", "--standalone", "GET"])
            self.assertIn("/api/model?", calls[0][1][3])
            self.assertIn("location%5Bdirectory%5D=", calls[0][1][3])
            self.assertEqual(calls[0][3], root.resolve())

    def test_model_cache_strips_raw_credential_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache_path = root / "models.json"
            metadata_path = root / "models.meta.json"
            payload = {
                "data": [{
                    "providerID": "dynamic-provider",
                    "id": "free-model",
                    "name": "Free model",
                    "type": "chat",
                    "cost": [{
                        "input": 0,
                        "output": 0,
                        "cache": {"read": 0, "write": 0},
                    }],
                    "capabilities": {"input": ["text", "image"], "output": ["text"]},
                    "options": {
                        "apiKey": "raw-api-key-value",
                        "access_token": "raw-access-token-value",
                        "headers": {"Authorization": "Bearer raw-header-token"},
                        "temperature": 0.2,
                    },
                }]
            }

            def fake_runner(_executable, _arguments, **_kwargs):
                return subprocess.CompletedProcess(
                    args=["opencode", "api"], returncode=0,
                    stdout=json.dumps(payload), stderr="",
                )

            snapshot = load_model_catalog(
                cache_path=cache_path,
                metadata_path=metadata_path,
                project_root=root,
                cli_executable="opencode",
                cli_runner=fake_runner,
            )

            self.assertEqual(snapshot.source, "live")
            cached_text = cache_path.read_text(encoding="utf-8")
            for secret in ("raw-api-key-value", "raw-access-token-value", "raw-header-token", "Authorization"):
                self.assertNotIn(secret, cached_text)
            self.assertIn('"temperature": 0.2', cached_text)
            self.assertEqual(snapshot.models[0]["options"], {"temperature": 0.2})
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["redacted_fields_count"], 3)

    def test_legacy_cache_credentials_are_removed_from_disk_on_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache_path = root / "models.json"
            metadata_path = root / "models.meta.json"
            cache_path.write_text(json.dumps([{
                "providerID": "provider-a",
                "id": "cached-model",
                "cost": [{
                    "input": 0,
                    "output": 0,
                    "cache": {"read": 0, "write": 0},
                }],
                "options": {
                    "apiKey": "legacy-secret",
                    "temperature": 0.3,
                },
            }]), encoding="utf-8")
            metadata_path.write_text(json.dumps({"fetched_at": "2026-12-01T00:00:00Z"}), encoding="utf-8")

            snapshot = load_model_catalog(
                cache_path=cache_path,
                metadata_path=metadata_path,
                project_root=root,
                cli_executable="missing-opencode",
                cli_runner=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("offline")),
            )

            self.assertEqual(snapshot.source, "stale_cache")
            cached_text = cache_path.read_text(encoding="utf-8")
            self.assertNotIn("legacy-secret", cached_text)
            self.assertNotIn("apiKey", cached_text)
            self.assertEqual(snapshot.models[0]["options"], {"temperature": 0.3})

    def test_failed_query_uses_last_valid_project_cache_for_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache, meta = root / "models.json", root / "models.meta.json"
            original = [make_opencode_model("openai", "cached-model")]
            cache.write_text(json.dumps(original), encoding="utf-8")
            meta.write_text(json.dumps({"fetched_at": "2026-11-01T00:00:00+00:00"}), encoding="utf-8")

            def cli_runner(executable, arguments, timeout, cwd):
                raise TimeoutError("test timeout")

            snapshot = load_model_catalog(
                cache, meta, project_root=root, cli_executable="opencode", cli_runner=cli_runner
            )
            self.assertEqual(snapshot.source, "stale_cache")
            self.assertEqual(snapshot.models, original)
            self.assertIn("last valid cache", snapshot.warning)

    def test_invalid_live_response_does_not_replace_valid_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache, meta = root / "models.json", root / "models.meta.json"
            original = [make_opencode_model("openai", "cached-model")]
            cache.write_text(json.dumps(original), encoding="utf-8")

            def cli_runner(executable, arguments, timeout, cwd):
                return subprocess.CompletedProcess(arguments, 0, json.dumps({"data": [{"id": "missing-provider"}]}), "")

            snapshot = load_model_catalog(
                cache, meta, project_root=root, cli_executable="opencode", cli_runner=cli_runner
            )
            self.assertEqual(snapshot.source, "stale_cache")
            self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), original)

    def test_no_cache_and_failed_project_query_is_fatal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def cli_runner(executable, arguments, timeout, cwd):
                raise OSError("offline")

            with self.assertRaises(ModelCatalogError):
                load_model_catalog(
                    root / "missing.json", project_root=root,
                    cli_executable="opencode", cli_runner=cli_runner,
                )

class ModelRouterTests(unittest.TestCase):
    def test_provider_qualified_ids_and_vision_capabilities_are_preserved(self):
        models = [
            make_opencode_model("openai", "same-model"),
            make_opencode_model("anthropic", "same-model"),
        ]
        candidates = rank_models(models, "classification", {"roles": {}})
        self.assertEqual(
            [item["model_id"] for item in candidates],
            ["openai/same-model", "anthropic/same-model"],
        )
        self.assertEqual(candidates[0]["provider_id"], "openai")
        self.assertEqual(candidates[0]["input_modalities"], ["text", "image"])
        self.assertTrue(candidates[0]["capabilities"]["tools"])

    def test_tiered_price_requires_explicit_zero_for_all_components_and_tiers(self):
        explicit_zero = make_opencode_model("openai", "zero-model")
        explicit_zero["cost"].append({
            "tier": {"type": "context", "size": 32000},
            "input": 0, "output": 0, "cache": {"read": 0, "write": 0},
        })
        unknown_cache = make_opencode_model("anthropic", "unknown-cache")
        unknown_cache["cost"][0]["cache"].pop("write")
        paid_tier = make_opencode_model("openrouter", "paid-tier")
        paid_tier["cost"].append({
            "tier": {"type": "context", "size": 32000},
            "input": 0.1, "output": 0, "cache": {"read": 0, "write": 0},
        })
        candidates = rank_models(
            [explicit_zero, unknown_cache, paid_tier],
            "classification", {"roles": {}},
        )
        self.assertEqual([item["model_id"] for item in candidates], ["openai/zero-model"])
        self.assertEqual(candidates[0]["pricing_class"], "free")


    def test_free_models_first_then_paid_models_by_estimated_cost(self):
        models = [
            make_model("paid-expensive", 2.0, 4.0),
            make_model("free-z", 0, 0),
            make_model("paid-cheap", 0.1, 0.2),
            make_model("free-a", 0, 0),
        ]
        policy = {
            "paid_fallback_enabled": True,
            "roles": {
                "writer": {
                    "allow_paid_fallback": True,
                    "allowed_paid_model_ids": ["paid-expensive", "paid-cheap"],
                    "max_estimated_cost_usd": 1.0,
                    "estimated_tokens": {
                        "input": 100000,
                        "output": 10000,
                        "cache_read": 0,
                        "cache_write": 0,
                    },
                }
            },
        }
        ordered = rank_models(models, "writer", policy)
        self.assertEqual(
            [item["model_id"] for item in ordered],
            ["free-z", "free-a", "paid-cheap", "paid-expensive"],
        )

    def test_paid_models_are_not_used_without_explicit_policy(self):
        models = [make_model("free", 0, 0), make_model("paid", 0.1, 0.2)]
        ordered = rank_models(models, "writer", {"roles": {}})
        self.assertEqual([item["model_id"] for item in ordered], ["free"])

    def test_paid_model_requires_allowlist_and_cost_cap(self):
        models = [make_model("paid", 0.1, 0.2)]
        policy = {
            "paid_fallback_enabled": True,
            "roles": {
                "writer": {
                    "allow_paid_fallback": True,
                    "allowed_paid_model_ids": ["paid"],
                    "estimated_tokens": {
                        "input": 100000,
                        "output": 10000,
                        "cache_read": 0,
                        "cache_write": 0,
                    },
                }
            },
        }
        self.assertEqual(rank_models(models, "writer", policy), [])
        policy["roles"]["writer"]["max_estimated_cost_usd"] = 1.0
        self.assertEqual(len(rank_models(models, "writer", policy)), 1)

    def test_unknown_cache_price_is_not_mistaken_for_free(self):
        candidate = make_model("unknown-cache", 0, 0, cache_read=None, cache_write=0)
        self.assertEqual(rank_models([candidate], "writer", {"roles": {}}), [])

    def test_dynamic_model_names_and_availability_are_taken_from_live_catalogue(self):
        listed = make_model("model-current-id", 0, 0)
        listed["name"] = "Name supplied by today's catalogue"
        listed["status"] = "active"
        retired = make_model("model-retired", 0, 0)
        retired["name"] = "Old name"
        retired["status"] = "deprecated"
        disabled = make_model("model-disabled", 0, 0)
        disabled["enabled"] = False

        candidates = rank_models(
            [listed, retired, disabled],
            "classification",
            {"roles": {}},
        )

        self.assertEqual([item["model_id"] for item in candidates], ["model-current-id"])
        self.assertEqual(candidates[0]["name"], "Name supplied by today's catalogue")
        self.assertEqual(candidates[0]["model_status"], "active")
        self.assertEqual(candidates[0]["availability"], "available")

    def test_runtime_dispatch_routes_reject_stale_catalogue_fallback(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config_dir = root / "config"
            config_dir.mkdir()
            (config_dir / "opencode_models_policy.example.json").write_text(
                json.dumps({"roles": {}}),
                encoding="utf-8",
            )
            cache_key = str(root.resolve())
            worker_orchestrator._MODEL_ROUTE_CACHE.pop(cache_key, None)
            snapshot = SimpleNamespace(
                source="stale_cache",
                fetched_at="2026-11-01T00:00:00+00:00",
                snapshot_sha256="old-snapshot",
                models=[make_model("old-free-model", 0, 0)],
            )
            try:
                with patch.object(worker_orchestrator, "load_model_catalog", return_value=snapshot):
                    with self.assertRaisesRegex(ModelCatalogError, "stale cached catalogue"):
                        worker_orchestrator._load_runtime_model_routes(str(root))
            finally:
                worker_orchestrator._MODEL_ROUTE_CACHE.pop(cache_key, None)

    def test_model_attempt_ledger_records_name_status_and_catalogue_provenance(self):
        from unittest.mock import patch
        from scripts import worker_orchestrator

        candidate = {
            "model_id": "live-model-id",
            "name": "Current display name",
            "model_status": "active",
            "pricing_class": "free",
            "prices_per_million_tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
            "estimated_cost_usd": 0.0,
            "catalog_source": "live",
            "catalog_fetched_at": "2026-11-13T12:00:00+00:00",
            "catalog_snapshot_sha256": "fresh-snapshot-sha",
        }
        with patch.object(worker_orchestrator, "append_usage_record") as append:
            worker_orchestrator._record_model_attempt(
                project_root="project",
                role="classification",
                model_id="live-model-id",
                job_id="job-1",
                state="completed",
                started_at=0.0,
                catalog_source="live",
                candidate=candidate,
                usage={"input_tokens": 12, "output_tokens": 3},
            )
        payload = append.call_args.args[1]
        self.assertEqual(payload["model_name"], "Current display name")
        self.assertEqual(payload["model_status"], "active")
        self.assertEqual(payload["catalog_source"], "live")
        self.assertEqual(payload["catalog_fetched_at"], "2026-11-13T12:00:00+00:00")
        self.assertEqual(payload["catalog_snapshot_sha256"], "fresh-snapshot-sha")


class FakeTranslationWorkerClient:
    def __init__(self, translation_status="PASS"):
        self.calls = []
        self.translation_status = translation_status

    def start_worker(
        self,
        raw_root,
        role,
        task,
        model_id,
        worker_slot,
        session_strategy,
        allow_over_limit,
        artifact_path=None,
        result_path=None,
        input_signature=None,
    ):
        self.calls.append(
            {"role": role, "model_id": model_id, "worker_slot": worker_slot}
        )
        if role == "translator":
            import re
            from scripts.worker_artifacts import prepare_worker_artifact

            source_match = re.search(
                r"SOURCE CHUNK BEGIN\n(.*?)\nSOURCE CHUNK END",
                task,
                re.DOTALL,
            )
            if not source_match or not artifact_path or not input_signature:
                raise AssertionError(
                    "Translator dispatch is missing its source or Controller artifact identity."
                )
            # The real Worker returns final text only. The Controller-side
            # adapter persists that response using the shared artifact protocol.
            prepare_worker_artifact(
                artifact_path,
                content="中文译文：\n" + source_match.group(1),
                role="translator",
                model_id=model_id,
                input_signature=input_signature,
            )
        elif role == "reviewer":
            import re

            target = Path(result_path) if result_path else None
            if target is None:
                target_match = re.search(
                    r"(?m)^(?:Write the report directly to|The Python Controller will save your final response to):\n(.+)$",
                    task,
                )
                if not target_match:
                    raise AssertionError("Translation Reviewer prompt is missing its report path.")
                target = Path(target_match.group(1))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                f"TRANSLATION_STATUS: {self.translation_status}\n\nMocked translation review.\n",
                encoding="utf-8",
            )
        return {"job_id": f"test-job-{len(self.calls)}"}

    def wait_result(self, job_id, raw_root, timeout_seconds, poll_interval):
        return {"state": "completed"}

    def job_result(self, job_id, raw_root):
        return {
            "state": "completed",
            "usage_so_far": {"input_tokens": 100, "output_tokens": 80},
        }

    def cancel_worker(self, job_id, raw_root):
        return {"success": True}


class TranslationWorkerTests(unittest.TestCase):
    def test_chunk_split_preserves_long_paragraph_characters(self):
        from scripts import worker_orchestrator

        paragraph = "A scientific paragraph with values 1.25 mS cm-1 and 25 degrees. " * 3
        chunks = worker_orchestrator._split_translation_chunks(
            paragraph,
            max_chars=40,
        )
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), paragraph)
        self.assertTrue(all(chunk[-1] in ".?!。？！;； \t" for chunk in chunks[:-1]))

    def test_translation_numeric_guard_detects_missing_values(self):
        from scripts import worker_orchestrator

        source = "Conductivity reached 1.25 mS cm-1 at 25 °C with n=3."
        preserved = "电导率达到 1.25 mS cm-1，温度为 25 °C，n=3。"
        missing = "电导率达到 1.2 mS cm-1，温度为 25 °C，n=3。"
        self.assertTrue(
            worker_orchestrator._translation_chunk_is_valid(source, preserved)
        )
        self.assertFalse(
            worker_orchestrator._translation_chunk_is_valid(source, missing)
        )

    def test_full_translation_is_reviewed_and_reused_by_hash(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from scripts import worker_orchestrator

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paper_dir = root / "run" / "paper"
            paper_dir.mkdir(parents=True)
            source_path = paper_dir / "full_text_extracted.md"
            source_path.write_text(
                "# Results\n\nThe capacity reached 245 mAh g-1 at 25 °C.\n\n"
                "The ionic conductivity was 1.25 mS cm-1.\n",
                encoding="utf-8",
            )
            bundle_path = paper_dir / "full_paper_bundle.json"
            bundle_path.write_text(
                json.dumps(
                    {
                        "meta": {"title": "Test paper"},
                        "figures": [
                            {
                                "fig_id": 1,
                                "subpanels_detected": ["a", "b"],
                                "full_caption": "Figure 1. (a) Capacity 245; (b) conductivity 1.25.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            client = FakeTranslationWorkerClient()
            candidate = {
                "model_id": "test-free-translator",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
            }

            with (
                patch.object(
                    worker_orchestrator,
                    "core",
                    SimpleNamespace(CLIENT=client),
                    create=True,
                ),
                patch.object(worker_orchestrator, "HAS_OPENCODE", True),
                patch.object(worker_orchestrator, "_record_model_attempt"),
            ):
                first = worker_orchestrator.run_full_translation_worker(
                    project_root=str(root),
                    paper_bundle_path=bundle_path,
                    translator_candidates=[candidate],
                    reviewer_candidates=[{**candidate, "model_id": "test-reviewer"}],
                    catalog_source="test",
                )
                self.assertTrue(first["success"], first)
                self.assertEqual(
                    client.calls[-1]["role"],
                    "reviewer",
                )
                self.assertEqual(
                    worker_orchestrator._translation_chunk_is_valid(
                        source_path.read_text(encoding="utf-8"),
                        Path(first["full_translation_path"]).read_text(encoding="utf-8"),
                    ),
                    True,
                )
                call_count = len(client.calls)

                second = worker_orchestrator.run_full_translation_worker(
                    project_root=str(root),
                    paper_bundle_path=bundle_path,
                    translator_candidates=[candidate],
                    reviewer_candidates=[{**candidate, "model_id": "test-reviewer"}],
                    catalog_source="test-cache",
                )
                self.assertTrue(second["success"], second)
                self.assertTrue(second["reused_cache"])
                self.assertEqual(len(client.calls), call_count)

                manifest = json.loads(
                    Path(first["manifest_path"]).read_text(encoding="utf-8")
                )
                self.assertTrue(manifest["complete"])
                self.assertEqual(manifest["review_status"], "PASS")
                self.assertEqual(
                    manifest["source_sha256"],
                    worker_orchestrator._sha256_bytes(
                        source_path.read_bytes()
                    ),
                )


    def test_translation_reviewer_fail_blocks_complete_package(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from scripts import worker_orchestrator

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paper_dir = root / "run" / "paper"
            paper_dir.mkdir(parents=True)
            source_path = paper_dir / "full_text_extracted.md"
            source_path.write_text(
                "The capacity was 245 mAh g-1 at 25 °C.\n",
                encoding="utf-8",
            )
            bundle_path = paper_dir / "full_paper_bundle.json"
            bundle_path.write_text(
                json.dumps({"meta": {}, "figures": []}),
                encoding="utf-8",
            )
            client = FakeTranslationWorkerClient(translation_status="FAIL")
            candidate = {
                "model_id": "test-model",
                "pricing_class": "free",
                "estimated_cost_usd": 0.0,
            }
            with (
                patch.object(
                    worker_orchestrator,
                    "core",
                    SimpleNamespace(CLIENT=client),
                    create=True,
                ),
                patch.object(worker_orchestrator, "HAS_OPENCODE", True),
                patch.object(worker_orchestrator, "_record_model_attempt"),
            ):
                result = worker_orchestrator.run_full_translation_worker(
                    project_root=str(root),
                    paper_bundle_path=bundle_path,
                    translator_candidates=[candidate],
                    reviewer_candidates=[{**candidate, "model_id": "test-reviewer"}],
                    catalog_source="test",
                )
            self.assertFalse(result["success"])
            manifest = json.loads(
                Path(result["manifest_path"]).read_text(encoding="utf-8")
            )
            self.assertFalse(manifest["complete"])
            self.assertEqual(manifest["review_status"], "FAIL")

    def test_translation_reviewer_fail_triggers_targeted_chunk_repair_and_reaudit_pass(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        class ClosedLoopTranslationClient:
            def __init__(self):
                self.calls = []
                self._jobs = {}
                self._seq = 0
                self.review_round = 0

            def start_worker(self, raw_root, role, task, model_id, worker_slot, session_strategy, allow_over_limit, artifact_path=None, result_path=None, input_signature=None):
                self._seq += 1
                job_id = f"job-loop-{self._seq}"
                self.calls.append({"role": role, "worker_slot": worker_slot, "task": task})
                if role == "translator":
                    p = Path(artifact_path)
                    if "245" in task:
                        if "TARGETED TRANSLATION REPAIR" in task:
                            body = "第一块修正版：电池容量为 245 mAh g-1。\n"
                        else:
                            body = "第一块初版：容量为 245 mAh g-1。\n"
                    else:
                        body = "第二块：循环寿命为 500 次。\n"
                    prepare_worker_artifact(
                        p,
                        content=body,
                        role=role,
                        model_id=model_id,
                        input_signature=input_signature or "",
                    )
                elif role == "reviewer":
                    self.review_round += 1
                    rp = Path(result_path)
                    if self.review_round == 1:
                        rp.write_text(
                            "TRANSLATION_STATUS: FAIL\n"
                            "- Page 1 issue: mistranslated term in '245 mAh g-1' passage; please refine to '电池容量'.\n",
                            encoding="utf-8",
                        )
                    else:
                        rp.write_text(
                            "TRANSLATION_STATUS: PASS\nAll shards read completely and verified accurate.\n",
                            encoding="utf-8",
                        )
                self._jobs[job_id] = {"state": "completed"}
                return {"job_id": job_id, "session_id": f"ses_{self._seq}"}

            def wait_result(self, job_id, raw_root, timeout_seconds=45, poll_interval=5.0):
                return self._jobs[job_id]

            def job_result(self, job_id, raw_root):
                return {**self._jobs[job_id], "usage": {"input_tokens": 200, "output_tokens": 100}}

            def cancel_worker(self, job_id, raw_root):
                return True

        client = ClosedLoopTranslationClient()
        candidate = {"model_id": "test-model", "pricing_class": "free", "estimated_cost_usd": 0.0}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paper_dir = root / "run" / "paper"
            paper_dir.mkdir(parents=True)
            source_path = paper_dir / "full_text_extracted.md"
            source_path.write_text("## --- Page 1 ---\nThe capacity was 245 mAh g-1.\n", encoding="utf-8")
            bundle_path = paper_dir / "full_paper_bundle.json"
            bundle_path.write_text(json.dumps({"meta": {}, "figures": []}), encoding="utf-8")

            worker_orchestrator._reset_worker_throttle_state()
            with (
                patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True),
                patch.object(worker_orchestrator, "HAS_OPENCODE", True),
                patch.object(worker_orchestrator, "_record_model_attempt"),
                patch.object(
                    worker_orchestrator,
                    "_split_translation_chunks",
                    return_value=[
                        "## --- Page 1 ---\nThe capacity was 245 mAh g-1.",
                        "## --- Page 2 ---\nCycle life was 500 cycles.",
                    ],
                ),
            ):
                result = worker_orchestrator.run_full_translation_worker(
                    project_root=str(root),
                    paper_bundle_path=bundle_path,
                    translator_candidates=[candidate],
                    reviewer_candidates=[{**candidate, "model_id": "test-reviewer"}],
                    catalog_source="test",
                )
            self.assertTrue(result["success"], result)
            manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
            self.assertTrue(manifest["complete"])
            self.assertEqual(manifest["review_status"], "PASS")
            self.assertIn("第一块修正版", Path(result["full_translation_path"]).read_text(encoding="utf-8"))
            # Initial translation: 2 chunks + round-1 fail + targeted repair of ONLY chunk 1 + round-2 pass = 5 calls
            translator_calls = [c for c in client.calls if c["role"] == "translator"]
            self.assertEqual(len(translator_calls), 3, translator_calls)
            shard_dir = paper_dir.parent / "translation" / "review_shards"
            self.assertTrue((shard_dir / "src_body_01.md").is_file())
            self.assertTrue((shard_dir / "zh_body_01.md").is_file())

    def test_article_reviewer_fail_triggers_targeted_slot_repair_and_reaudit_pass(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts import worker_orchestrator
        from scripts.worker_artifacts import prepare_worker_artifact

        class ClosedLoopArticleClient:
            def __init__(self):
                self.calls = []
                self._jobs = {}
                self._seq = 0
                self.review_round = 0

            def start_worker(self, raw_root, role, task, model_id, worker_slot, session_strategy, allow_over_limit, artifact_path=None, result_path=None, input_signature=None):
                self._seq += 1
                job_id = f"job-art-{self._seq}"
                self.calls.append({"role": role, "worker_slot": worker_slot, "task": task})
                if role == "writer":
                    p = Path(artifact_path)
                    is_slot1 = "writer_slot_1_" in worker_slot
                    min_body = "研究机制与原位表征分析详情如下，数值保持精确无误。" * (80 if is_slot1 else 60)
                    title = "# 学者团队最新Nature：电催化机制解析与定量验证"
                    prepare_worker_artifact(
                        p,
                        content=f"<!-- COLLECTION_PILLAR_ID: scientific_agents -->\n{title}\n\n> 导语摘要\n\n## 1. 主体分析\n\n{min_body}\n",
                        role=role,
                        model_id=model_id,
                        input_signature=input_signature or "",
                    )
                elif role == "reviewer":
                    self.review_round += 1
                    rp = Path(result_path)
                    if self.review_round == 1:
                        rp.write_text(
                            "AUDIT_STATUS: FAIL\n"
                            "[Slot 2] 第 2 篇缺少行业对照数据，请定向补充。\n",
                            encoding="utf-8",
                        )
                    else:
                        rp.write_text(
                            "AUDIT_STATUS: PASS\nAll 4 slots audited and verified.\n",
                            encoding="utf-8",
                        )
                self._jobs[job_id] = {"state": "completed"}
                return {"job_id": job_id, "session_id": f"ses_{self._seq}"}

            def wait_result(self, job_id, raw_root, timeout_seconds=45, poll_interval=5.0):
                return self._jobs[job_id]

            def job_result(self, job_id, raw_root):
                return {**self._jobs[job_id], "usage": {"input_tokens": 300, "output_tokens": 150}}

            def cancel_worker(self, job_id, raw_root):
                return True

        client = ClosedLoopArticleClient()
        bundle_plan = [
            {"slot": 1, "slot_type": "header", "topic_name": "T1", "collection_pillar_id": "scientific_agents"},
            {"slot": 2, "slot_type": "sub", "topic_name": "T2", "collection_pillar_id": "scientific_agents"},
            {"slot": 3, "slot_type": "sub", "topic_name": "T3", "collection_pillar_id": "scientific_agents"},
            {"slot": 4, "slot_type": "sub", "topic_name": "T4", "collection_pillar_id": "scientific_agents"},
        ]
        routes = {
            "translator": [{"model_id": "m-free", "pricing_class": "free", "estimated_cost_usd": 0.0}],
            "writer": [{"model_id": "m-free", "pricing_class": "free", "estimated_cost_usd": 0.0}],
            "reviewer": [{"model_id": "m-free", "pricing_class": "free", "estimated_cost_usd": 0.0}],
            "recovery": [{"model_id": "m-free", "pricing_class": "free", "estimated_cost_usd": 0.0}],
            "classification": [{"model_id": "m-free", "pricing_class": "free", "estimated_cost_usd": 0.0}],
        }
        snapshot = SimpleNamespace(source="test", fetched_at="2026-11-14T00:00:00Z", snapshot_sha256="abc", warning=None)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target_dir = root / "articles"
            worker_orchestrator._reset_worker_throttle_state()
            with (
                patch.object(worker_orchestrator, "core", SimpleNamespace(CLIENT=client), create=True),
                patch.object(worker_orchestrator, "HAS_OPENCODE", True),
                patch.object(worker_orchestrator, "_load_runtime_model_routes", return_value=(snapshot, {"allow_over_limit": False}, routes)),
                patch.object(worker_orchestrator, "_record_model_attempt"),
            ):
                res = worker_orchestrator.orchestrate_daily_bundle(
                    project_root=str(root),
                    bundle_plan=bundle_plan,
                    target_dir=target_dir,
                )
            self.assertTrue(res["reviewer"]["success"])
            self.assertEqual(res["reviewer"]["review_recovery_rounds"], 1)
            self.assertTrue((target_dir / "review_report.round1.fail.md").is_file())
            self.assertIn("AUDIT_STATUS: PASS", (target_dir / "review_report.md").read_text(encoding="utf-8"))
            # 4 initial writers + 1 targeted writer repair for Slot 2 ONLY = 5 writer calls
            writer_calls = [c for c in client.calls if c["role"] == "writer"]
            self.assertEqual(len(writer_calls), 5, [c["worker_slot"] for c in writer_calls])
            self.assertTrue(writer_calls[-1]["worker_slot"].startswith("writer_slot_2_"))


if __name__ == "__main__":
    unittest.main()
