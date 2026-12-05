from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import windows_launcher


RUN_ID = "20261201T093908-523ab243"
CONTROLLER_ID = "20261201T093910-controller"


def write_research_manifest(root: Path, *, run_id: str = RUN_ID, controller_id: str = CONTROLLER_ID) -> Path:
    run_dir = root / "2026-12-01" / controller_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 1,
        "controller_run_id": controller_id,
        "controller_scope": "research_subscription",
        "target_accounts": ["research_subscription"],
        "skip_collections": True,
        "use_api_draft": True,
        "status": "NEEDS_RECOVERY",
        "accounts": {
            "research_subscription": {
                "status": "RECOVERY_REQUIRED",
                "pipeline_run_id": run_id,
            }
        },
    }
    (run_dir / "controller_manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return run_dir


class ExplicitResearchRunResolutionTests(unittest.TestCase):
    def test_resolves_cross_day_pipeline_id_to_unique_research_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = write_research_manifest(root)
            resolved, manifest = windows_launcher._resolve_explicit_research_controller(RUN_ID, root)
            self.assertEqual(resolved, run_dir.resolve())
            self.assertEqual(manifest["controller_run_id"], CONTROLLER_ID)

    def test_missing_run_id_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "was not found"):
                windows_launcher._resolve_explicit_research_controller(RUN_ID, Path(temp))

    def test_blank_run_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "non-empty"):
                windows_launcher._resolve_explicit_research_controller("  ", Path(temp))

    def test_non_unique_manifest_mapping_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_research_manifest(root, controller_id="controller-a")
            write_research_manifest(root, controller_id="controller-b")
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                windows_launcher._resolve_explicit_research_controller(RUN_ID, root)

    def test_wrong_account_mapping_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "2026-12-01" / CONTROLLER_ID
            run_dir.mkdir(parents=True)
            manifest = {
                "controller_run_id": CONTROLLER_ID,
                "controller_scope": "guoke_lowcarbon",
                "target_accounts": ["guoke_lowcarbon"],
                "status": "NEEDS_RECOVERY",
                "accounts": {
                    "guoke_lowcarbon": {
                        "status": "RECOVERY_REQUIRED",
                        "pipeline_run_id": RUN_ID,
                    }
                },
            }
            (run_dir / "controller_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "research_subscription"):
                windows_launcher._resolve_explicit_research_controller(RUN_ID, root)

    def test_completed_run_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = write_research_manifest(root)
            manifest_path = run_dir / "controller_manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["status"] = "COMPLETED"
            manifest["accounts"]["research_subscription"]["status"] = "COMPLETED"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "already completed"):
                windows_launcher._resolve_explicit_research_controller(RUN_ID, root)


class ExplicitResearchLauncherFlowTests(unittest.TestCase):
    def run_launcher(self, argv: list[str], *, preflight_code: int = 0, confirm: bool = True, worker_code: int = 2):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "scripts").mkdir()
        autonomous = root / "scripts" / "run_autonomous.py"
        autonomous.write_text("# test stub; subprocess is mocked\n", encoding="utf-8")
        runs_root = root / "data" / "autonomous_runs"
        write_research_manifest(runs_root)

        calls: list[list[str]] = []

        def fake_run(command, log_path, mode, started_at):
            calls.append(list(command))
            return preflight_code if "--preflight-only" in command else worker_code

        with (
            patch.object(windows_launcher, "ROOT", root),
            patch.object(windows_launcher, "LOG_ROOT", root / "logs" / "launcher"),
            patch.object(windows_launcher, "AUTONOMOUS", autonomous),
            patch.object(windows_launcher, "_run_streaming", side_effect=fake_run),
            patch.object(windows_launcher, "_load_preflight_report", return_value={"status": "PREFLIGHT_PASSED"}),
            patch.object(windows_launcher, "_print_manual_plan"),
            patch.object(windows_launcher, "_confirm_worker_dispatch", return_value=confirm),
            patch.object(windows_launcher, "_latest_controller_manifest", return_value=(None, {})),
            patch.object(windows_launcher, "_discover_recoverable_controller", return_value=("none", None, "")) as discover,
            patch.object(sys, "argv", ["windows_launcher.py", *argv]),
        ):
            code = windows_launcher.main()

        logs = list((root / "logs" / "launcher").glob("*.log"))
        log_text = logs[0].read_text(encoding="utf-8") if logs else ""
        return code, calls, discover, log_text

    def test_explicit_cross_day_run_is_passed_verbatim_and_logs_all_identities(self):
        code, calls, discover, log_text = self.run_launcher([
            "--account", "research_subscription", "--resume-run", RUN_ID,
        ])
        self.assertEqual(code, 2)  # mocked recovery command returns failure
        self.assertEqual(len(calls), 2)
        self.assertIn("--skip-collections", calls[0])
        self.assertIn("--use-api-draft", calls[0])
        worker_command = calls[1]
        self.assertIn("--skip-collections", worker_command)
        self.assertIn("--use-api-draft", worker_command)
        self.assertIn("--resume-run", worker_command)
        self.assertEqual(worker_command[worker_command.index("--resume-run") + 1], RUN_ID)
        self.assertIn("research_subscription", worker_command)
        discover.assert_not_called()
        self.assertIn(f"requested_run_id={RUN_ID}", log_text)
        self.assertIn(f"controller_run_id={CONTROLLER_ID}", log_text)
        self.assertIn(f"pipeline_run_id={RUN_ID}", log_text)
        self.assertIn("account_key=research_subscription", log_text)
        self.assertIn("controller_manifest.json", log_text)

    def test_explicit_recovery_failure_never_falls_back_to_fresh_run(self):
        code, calls, discover, _ = self.run_launcher([
            "--account", "research_subscription", "--resume-run", RUN_ID,
        ], worker_code=2)
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 2)
        self.assertIn("--resume-run", calls[1])
        discover.assert_not_called()

    def test_preflight_failure_prevents_worker_dispatch(self):
        code, calls, discover, _ = self.run_launcher([
            "--account", "research_subscription", "--resume-run", RUN_ID,
        ], preflight_code=2)
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 1)
        self.assertIn("--preflight-only", calls[0])
        discover.assert_not_called()

    def test_user_cancellation_prevents_worker_dispatch(self):
        code, calls, discover, _ = self.run_launcher([
            "--account", "research_subscription", "--resume-run", RUN_ID,
        ], confirm=False)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("--preflight-only", calls[0])
        discover.assert_not_called()

    def test_without_resume_argument_keeps_existing_daily_discovery_behavior(self):
        code, calls, discover, _ = self.run_launcher(["--account", "research_subscription"])
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 2)
        self.assertIn("--preflight-only", calls[0])
        self.assertNotIn("--resume-run", calls[1])
        discover.assert_called_once_with("research_subscription")

    def test_missing_explicit_id_stops_before_preflight_or_auto_discovery(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        with (
            patch.object(windows_launcher, "ROOT", root),
            patch.object(windows_launcher, "LOG_ROOT", root / "logs" / "launcher"),
            patch.object(sys, "argv", [
                "windows_launcher.py", "--account", "research_subscription",
                "--resume-run", "20261201T093908-not-present",
            ]),
            patch.object(windows_launcher, "_run_streaming") as run,
            patch.object(windows_launcher, "_discover_recoverable_controller") as discover,
        ):
            self.assertEqual(windows_launcher.main(), 2)
        run.assert_not_called()
        discover.assert_not_called()

    def test_resume_argument_is_rejected_for_wrong_scope_or_non_manual_mode(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        with (
            patch.object(windows_launcher, "ROOT", root),
            patch.object(sys, "argv", ["windows_launcher.py", "--account", "guoke_lowcarbon", "--resume-run", RUN_ID]),
        ):
            self.assertEqual(windows_launcher.main(), 2)
        with (
            patch.object(windows_launcher, "ROOT", root),
            patch.object(sys, "argv", ["windows_launcher.py", "--mode", "scheduled", "--account", "research_subscription", "--resume-run", RUN_ID]),
        ):
            self.assertEqual(windows_launcher.main(), 2)


class ResearchBatArgumentBridgeTests(unittest.TestCase):
    def test_bat_and_powershell_bridge_forward_resume_run_and_reject_empty_or_conflicts(self):
        root = Path(__file__).resolve().parents[1]
        bat = (root / "Run_WeChat_Drafts_Research.bat").read_text(encoding="utf-8")
        ps = (root / "scripts" / "Run_WeChat_Drafts.ps1").read_text(encoding="utf-8-sig")
        self.assertIn('if /I "%~1"=="--resume-run" goto parse_resume_run', bat)
        self.assertIn('if "%~2"=="" goto resume_missing_value', bat)
        self.assertIn("goto resume_conflicting_values", bat)
        self.assertIn('-ResumeRun "%RESUME_RUN%"', bat)
        self.assertIn("[AllowEmptyString()][string]$ResumeRun", ps)
        self.assertIn('$launchArgs += @("--resume-run", $ResumeRun)', ps)

    @unittest.skipUnless(os.name == "nt", "cmd.exe BAT integration is Windows-only")
    def test_real_research_bat_consumes_value_and_rejects_missing_or_conflicting_values(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            scripts_dir = tmp / "scripts"
            scripts_dir.mkdir()
            shutil.copy2(root / "Run_WeChat_Drafts_Research.bat", tmp / "Run_WeChat_Drafts_Research.bat")
            mock_ps1 = scripts_dir / "Run_WeChat_Drafts.ps1"
            mock_ps1.write_text(
                "param([string]$Mode='manual', [string]$Account='all', [switch]$SkipCollections, [string]$ResumeRun='')\n"
                "Write-Host \"MOCK_PS1 account=$Account resume=$ResumeRun\"\n"
                "exit 0\n",
                encoding="utf-8",
            )

            common_env = dict(os.environ)
            accepted = subprocess.run(
                ["cmd.exe", "/c", str(tmp / "Run_WeChat_Drafts_Research.bat"), "--resume-run", RUN_ID],
                cwd=str(tmp), input=b"\r\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=common_env, timeout=30,
            )
            accepted_out = accepted.stdout.decode("utf-8", errors="replace")
            self.assertEqual(accepted.returncode, 0, accepted_out + accepted.stderr.decode("utf-8", errors="replace"))
            self.assertIn(f"MOCK_PS1 account=research_subscription resume={RUN_ID}", accepted_out)

            missing = subprocess.run(
                ["cmd.exe", "/c", str(tmp / "Run_WeChat_Drafts_Research.bat"), "--resume-run"],
                cwd=str(tmp), input=b"\r\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=common_env, timeout=30,
            )
            missing_out = missing.stdout.decode("utf-8", errors="replace")
            self.assertEqual(missing.returncode, 2)
            self.assertIn("--resume-run 必须提供非空 run ID", missing_out)
            self.assertNotIn("MOCK_PS1", missing_out)

            conflict = subprocess.run(
                ["cmd.exe", "/c", str(tmp / "Run_WeChat_Drafts_Research.bat"),
                 "--resume-run", RUN_ID, "--resume-run", "20261201T093909-other"],
                cwd=str(tmp), input=b"\r\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=common_env, timeout=30,
            )
            conflict_out = conflict.stdout.decode("utf-8", errors="replace")
            self.assertEqual(conflict.returncode, 2)
            self.assertIn("多个不同的 --resume-run 值", conflict_out)
            self.assertNotIn("MOCK_PS1", conflict_out)


if __name__ == "__main__":
    unittest.main()
