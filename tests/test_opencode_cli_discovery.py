from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import opencode_cli_runner, opencode_model_catalog


REPO_ROOT = Path(__file__).resolve().parents[1]


class OpenCodeCliDiscoveryTests(unittest.TestCase):
    def test_uses_existing_opencode_cli_path_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            configured = root / "custom" / "opencode-cli.exe"
            configured.parent.mkdir(parents=True)
            configured.write_text("", encoding="utf-8")

            with patch.dict(os.environ, {"OPENCODE_CLI_PATH": str(configured)}, clear=False):
                self.assertEqual(opencode_cli_runner.resolve_cli(), str(configured.resolve()))
                self.assertEqual(opencode_model_catalog._resolve_cli(), str(configured.resolve()))

    def test_stale_opencode_cli_path_falls_back_to_highest_semver_in_appdata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / "ai.opencode.desktop" / "cli" / "2.4.4-x64" / "opencode-cli.exe"
            v245 = root / "ai.opencode.desktop" / "cli" / "2.4.5-x64" / "opencode-cli.exe"
            v2410 = root / "ai.opencode.desktop" / "cli" / "2.4.10-x64" / "opencode-cli.exe"
            v245.parent.mkdir(parents=True)
            v2410.parent.mkdir(parents=True)
            v245.write_text("", encoding="utf-8")
            v2410.write_text("", encoding="utf-8")

            with patch.dict(
                os.environ,
                {"OPENCODE_CLI_PATH": str(stale), "APPDATA": str(root)},
                clear=False,
            ), patch("scripts.opencode_model_catalog.shutil.which", return_value=None):
                self.assertEqual(opencode_cli_runner.resolve_cli(), str(v2410.resolve()))
                self.assertEqual(opencode_model_catalog._resolve_cli(), str(v2410.resolve()))

    def test_falls_back_to_path_when_appdata_has_no_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / "missing" / "opencode-cli.exe"
            with patch.dict(
                os.environ,
                {"OPENCODE_CLI_PATH": str(stale), "APPDATA": str(root)},
                clear=False,
            ), patch("scripts.opencode_model_catalog.shutil.which", return_value="C:\\tools\\opencode.cmd"):
                self.assertEqual(opencode_cli_runner.resolve_cli(), "C:\\tools\\opencode.cmd")
                self.assertEqual(opencode_model_catalog._resolve_cli(), "C:\\tools\\opencode.cmd")

    def test_missing_everywhere_returns_none_or_raises_catalog_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(
                os.environ,
                {"OPENCODE_CLI_PATH": str(root / "nope.exe"), "APPDATA": str(root)},
                clear=False,
            ), patch("scripts.opencode_model_catalog.shutil.which", return_value=None):
                self.assertIsNone(opencode_cli_runner.resolve_cli())
                with self.assertRaises(opencode_model_catalog.ModelCatalogError):
                    opencode_model_catalog._resolve_cli()

    @unittest.skipUnless(os.name == "nt", "PowerShell discovery test runs on Windows")
    def test_powershell_resolver_selects_highest_semver_and_writes_utf8_no_bom(self) -> None:
        helper = REPO_ROOT / "scripts" / "Resolve_OpenCode_CLI.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / "ai.opencode.desktop" / "cli" / "2.4.4-x64" / "opencode-cli.exe"
            v245 = root / "ai.opencode.desktop" / "cli" / "2.4.5-x64" / "opencode-cli.exe"
            v2410 = root / "ai.opencode.desktop" / "cli" / "2.4.10-x64" / "opencode-cli.exe"
            v245.parent.mkdir(parents=True)
            v2410.parent.mkdir(parents=True)
            v245.write_text("", encoding="utf-8")
            v2410.write_text("", encoding="utf-8")
            runtime_cfg = root / "config" / "windows_runtime.json"

            ps_script = (
                f". '{helper}'; "
                f"$resolved = Resolve-OpenCodeCliPath -PreferredPath '{stale}' -AppDataDir '{root}'; "
                f"$obj = [ordered]@{{ opencode_cli_path = $resolved }}; "
                f"Save-WindowsRuntimeConfig -Path '{runtime_cfg}' -Runtime $obj; "
                "Write-Output $resolved"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(proc.stdout.strip(), str(v2410.resolve()))
            raw = runtime_cfg.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(json.loads(raw.decode("utf-8"))["opencode_cli_path"], str(v2410.resolve()))


if __name__ == "__main__":
    unittest.main()
