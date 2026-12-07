"""Regression tests for model catalog retry, Windows replace resilience, and error surfacing."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import opencode_model_catalog, worker_orchestrator
from scripts.opencode_model_catalog import ModelCatalogError, _atomic_write_json, load_model_catalog


def _sample_model(model_id: str = "hy4-flash-free") -> dict:
    return {
        "providerID": "opencode",
        "id": model_id,
        "name": model_id,
        "type": "chat",
        "status": "active",
        "capabilities": {"input": ["text"], "output": ["text"]},
        "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
    }


class ModelCatalogResilienceTests(unittest.TestCase):
    def test_load_model_catalog_retries_transient_cli_failure(self):
        calls = []

        def runner(executable, arguments, **kwargs):
            calls.append(arguments)
            # Fail both commands in round 1; succeed on first command in round 2.
            if len(calls) <= 2:
                return subprocess.CompletedProcess(
                    [executable, *arguments],
                    1,
                    stdout="",
                    stderr="transient busy",
                )
            return subprocess.CompletedProcess(
                [executable, *arguments],
                0,
                stdout=json.dumps({"data": [_sample_model()]}),
                stderr="",
            )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(opencode_model_catalog.time, "sleep"):
                snapshot = load_model_catalog(
                    root / "models.json",
                    project_root=root,
                    cli_executable="opencode",
                    cli_runner=runner,
                )
            self.assertEqual(snapshot.source, "live")
            self.assertEqual(len(snapshot.models), 1)
            self.assertEqual(len(calls), 3)

    def test_load_model_catalog_retries_transient_empty_data_array(self):
        calls = []

        def runner(executable, arguments, **kwargs):
            calls.append(arguments)
            # Return empty data array across round 1 and 2; succeed on round 3.
            if len(calls) <= 4:
                return subprocess.CompletedProcess(
                    [executable, *arguments],
                    0,
                    stdout=json.dumps({"data": []}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                [executable, *arguments],
                0,
                stdout=json.dumps({"data": [_sample_model()]}),
                stderr="",
            )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(opencode_model_catalog.time, "sleep"):
                snapshot = load_model_catalog(
                    root / "models.json",
                    project_root=root,
                    cli_executable="opencode",
                    cli_runner=runner,
                )
            self.assertEqual(snapshot.source, "live")
            self.assertEqual(len(snapshot.models), 1)
            self.assertEqual(len(calls), 5)

    def test_atomic_write_json_retries_transient_permission_error(self):
        real_replace = os.replace
        attempts = {"count": 0}

        def flaky_replace(src, dst):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise PermissionError("file locked by peer process")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "models.json"
            with patch.object(opencode_model_catalog.os, "replace", side_effect=flaky_replace):
                with patch.object(opencode_model_catalog.time, "sleep"):
                    _atomic_write_json(target, [{"id": "ok"}])
            self.assertEqual(attempts["count"], 3)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), [{"id": "ok"}])

    def test_router_error_surfaces_snapshot_warning(self):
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
                fetched_at="2026-12-06T00:00:00+00:00",
                snapshot_sha256="old-snapshot",
                models=[_sample_model()],
                warning="Live OpenCode project model query failed; reused last valid cache: timeout",
            )
            try:
                with patch.object(worker_orchestrator, "load_model_catalog", return_value=snapshot):
                    with self.assertRaises(ModelCatalogError) as ctx:
                        worker_orchestrator._load_runtime_model_routes(str(root))
                self.assertIn("stale cached catalogue", str(ctx.exception))
                self.assertIn("Reason: Live OpenCode project model query failed", str(ctx.exception))
                self.assertIn("timeout", str(ctx.exception))
            finally:
                worker_orchestrator._MODEL_ROUTE_CACHE.pop(cache_key, None)


if __name__ == "__main__":
    unittest.main()
