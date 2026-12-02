"""Regression tests for the Project Model API catalogue loader used by vision recovery."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from scripts.opencode_model_catalog import (
    ModelCatalogError,
    load_project_model_catalog,
    query_project_models,
)


def _record(provider_id: str, local_id: str) -> dict:
    return {
        "providerID": provider_id,
        "id": local_id,
        "type": "chat",
        "capabilities": {"input": ["text", "image"], "output": ["text"]},
        "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
    }


class _Runner:
    def __init__(self, payload, returncode=0, stderr=""):
        self.payload = payload
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, executable, arguments, **kwargs):
        self.calls.append((executable, arguments, kwargs))
        return subprocess.CompletedProcess(
            [executable, *arguments],
            self.returncode,
            stdout=json.dumps(self.payload) if isinstance(self.payload, (dict, list)) else self.payload,
            stderr=self.stderr,
        )


class ProjectModelCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_query_project_models_requires_provider_identity(self):
        payload = {"data": [_record("opencode", "hy4-flash-free")]}
        runner = _Runner(payload)

        models = query_project_models(
            self.root,
            timeout_seconds=5,
            cli_executable="opencode",
            cli_runner=runner,
        )
        self.assertEqual(len(models), 1)
        executable, arguments, _kwargs = runner.calls[0]
        self.assertIn("api", arguments)
        self.assertEqual(arguments[2], "GET")
        self.assertTrue(arguments[3].startswith("/api/model?"))
        query = parse_qs(urlsplit(arguments[3]).query)
        self.assertEqual(query["location[directory]"], [str(self.root)])

    def test_query_project_models_rejects_entry_without_provider(self):
        broken = _record("", "orphan")
        with self.assertRaises(ValueError):
            query_project_models(
                self.root,
                cli_executable="opencode",
                cli_runner=_Runner({"data": [broken]}),
            )

    def test_query_project_models_rejects_duplicate_qualified_ids(self):
        payload = {"data": [_record("opencode", "dup"), _record("opencode", "dup")]}
        with self.assertRaises(ValueError):
            query_project_models(
                self.root,
                cli_executable="opencode",
                cli_runner=_Runner(payload),
            )

    def test_load_project_model_catalog_writes_atomic_cache_and_metadata(self):
        snapshot = load_project_model_catalog(
            self.root / "project_models.json",
            project_root=self.root,
            cli_executable="opencode",
            cli_runner=_Runner({"data": [_record("opencode", "hy4-flash-free")]}),
        )
        self.assertEqual(snapshot.source, "live")
        self.assertEqual(len(snapshot.models), 1)
        cache = json.loads((self.root / "project_models.json").read_text(encoding="utf-8"))
        self.assertEqual(cache[0]["id"], "hy4-flash-free")
        metadata = json.loads(
            (self.root / "project_models.meta.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["source"], "live")
        self.assertEqual(metadata["model_count"], 1)

    def test_load_project_model_catalog_redacts_credential_fields(self):
        record = _record("opencode", "with-headers")
        record["headers"] = {"Authorization": "Bearer super-secret-token"}
        record["env"] = {"OPENAI_API_KEY": "sk-xxxx"}

        snapshot = load_project_model_catalog(
            self.root / "project_models.json",
            project_root=self.root,
            cli_executable="opencode",
            cli_runner=_Runner({"data": [record]}),
        )
        self.assertNotIn("headers", snapshot.models[0])
        self.assertNotIn("env", snapshot.models[0])
        raw = (self.root / "project_models.json").read_text(encoding="utf-8")
        self.assertNotIn("super-secret-token", raw)
        self.assertNotIn("sk-xxxx", raw)

    def test_load_project_model_catalog_falls_back_to_valid_cache(self):
        runner = _Runner(None, returncode=1, stderr="opencode: auth expired token=abc123")
        with self.assertRaises(ModelCatalogError):
            load_project_model_catalog(
                self.root / "project_models.json",
                project_root=self.root,
                cli_executable="opencode",
                cli_runner=runner,
            )

        cache = self.root / "project_models.json"
        cache.write_text(json.dumps([_record("opencode", "cached-model")]), encoding="utf-8")
        (self.root / "project_models.meta.json").write_text(
            json.dumps({"fetched_at": "2026-12-02T00:00:00+00:00"}), encoding="utf-8"
        )
        snapshot = load_project_model_catalog(
            cache,
            project_root=self.root,
            cli_executable="opencode",
            cli_runner=runner,
        )
        self.assertEqual(snapshot.source, "stale_cache")
        self.assertEqual(len(snapshot.models), 1)
        self.assertNotIn("abc123", snapshot.warning or "")

    def test_project_api_path_is_model_endpoint(self):
        from scripts.opencode_model_catalog import PROJECT_MODEL_API_PATH

        self.assertEqual(PROJECT_MODEL_API_PATH, "/api/model")


if __name__ == "__main__":
    unittest.main()