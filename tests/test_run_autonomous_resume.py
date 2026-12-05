from __future__ import annotations

import json
import tempfile
import unittest
import sys
from unittest.mock import patch
from pathlib import Path

from scripts import run_autonomous
from scripts.run_autonomous import _resolve_resume_run_arg


class RunAutonomousResumeIdTests(unittest.TestCase):
    def test_short_run_id_resolves_to_unique_date_scoped_controller(self):
        run_id = "20261201T093908-523ab243"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "2026-12-01" / run_id
            run_dir.mkdir(parents=True)
            (run_dir / "controller_manifest.json").write_text(
                json.dumps({"controller_run_id": run_id}),
                encoding="utf-8",
            )

            self.assertEqual(_resolve_resume_run_arg(run_id, root), run_dir.resolve())
            self.assertEqual(_resolve_resume_run_arg(str(run_dir), root), run_dir.resolve())

    def test_pipeline_run_id_resolves_owning_controller_manifest(self):
        controller_id = "20261201T093910-controller"
        pipeline_id = "20261201T093908-523ab243"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "2026-12-01" / controller_id
            run_dir.mkdir(parents=True)
            (run_dir / "controller_manifest.json").write_text(
                json.dumps({
                    "controller_run_id": controller_id,
                    "accounts": {
                        "research_subscription": {"pipeline_run_id": pipeline_id}
                    },
                }),
                encoding="utf-8",
            )
            self.assertEqual(_resolve_resume_run_arg(pipeline_id, root), run_dir.resolve())

    def test_short_run_id_requires_exact_manifest_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "2026-12-01" / "20261201T093908-523ab243"
            run_dir.mkdir(parents=True)
            (run_dir / "controller_manifest.json").write_text(
                json.dumps({"controller_run_id": "different-run"}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "was not found"):
                _resolve_resume_run_arg("20261201T093908-523ab243", root)

    def test_unknown_explicit_resume_does_not_create_a_fresh_controller(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch.object(run_autonomous, "ROOT", root),
                patch.object(sys, "argv", [
                    "run_autonomous.py",
                    "--resume-run", "20261201T093908-missing",
                    "--accounts", "research_subscription",
                ]),
            ):
                code = run_autonomous.main()
            self.assertEqual(code, 2)
            self.assertFalse((root / "data" / "autonomous_runs").exists())


if __name__ == "__main__":
    unittest.main()
