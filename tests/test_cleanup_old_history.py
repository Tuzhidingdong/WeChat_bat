from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from scripts.cleanup_old_history import cleanup_old_history


def _set_mtime(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime))


class CleanupOldHistoryTests(unittest.TestCase):
    def test_removes_items_older_than_7_days_and_preserves_recent_and_protected(self) -> None:
        now = 1_800_000_000.0
        old_time = now - (8 * 86400)
        recent_time = now - (2 * 86400)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Old items that SHOULD be removed
            old_lit = root / "data" / "literature_cache" / "10_1000_old_paper" / "pdf_extracted"
            old_lit.mkdir(parents=True)
            old_pdf = old_lit / "paper.pdf"
            old_pdf.write_bytes(b"%PDF-1.4 old")
            _set_mtime(old_pdf, old_time)
            _set_mtime(old_lit, old_time)
            _set_mtime(old_lit.parent, old_time)

            old_run = root / "data" / "autonomous_runs" / "2026-11-20"
            old_run.mkdir(parents=True)
            old_run_file = old_run / "summary.json"
            old_run_file.write_text("{}", encoding="utf-8")
            _set_mtime(old_run_file, old_time)
            _set_mtime(old_run, old_time)

            old_job = root / "data" / "runtime" / "opencode" / "cli_jobs" / "cli-old-done"
            old_job.mkdir(parents=True)
            old_job_json = old_job / "job.json"
            old_job_json.write_text(json.dumps({"state": "completed"}), encoding="utf-8")
            _set_mtime(old_job_json, old_time)
            _set_mtime(old_job, old_time)

            old_archived_jobs = root / "data" / "runtime" / "opencode" / "_archived_cli_jobs_20261120"
            old_archived_jobs.mkdir(parents=True)
            old_arch_file = old_archived_jobs / "marker.txt"
            old_arch_file.write_text("x", encoding="utf-8")
            _set_mtime(old_arch_file, old_time)
            _set_mtime(old_archived_jobs, old_time)

            old_shot = root / "data" / "runtime" / "delivery_screenshots" / "old.png"
            old_shot.parent.mkdir(parents=True)
            old_shot.write_bytes(b"png")
            _set_mtime(old_shot, old_time)

            old_log = root / "logs" / "launcher" / "old.log"
            old_log.parent.mkdir(parents=True)
            old_log.write_text("old", encoding="utf-8")
            _set_mtime(old_log, old_time)

            # Recent item (< 7 days) that MUST be preserved
            recent_lit = root / "data" / "literature_cache" / "10_1000_recent_paper"
            recent_lit.mkdir(parents=True)
            recent_pdf = recent_lit / "paper.pdf"
            recent_pdf.write_bytes(b"%PDF-1.4 new")
            _set_mtime(recent_pdf, recent_time)
            _set_mtime(recent_lit, recent_time)

            # Active job (> 7 days old mtime, but state=running) MUST be preserved
            active_job = root / "data" / "runtime" / "opencode" / "cli_jobs" / "cli-active"
            active_job.mkdir(parents=True)
            active_job_json = active_job / "job.json"
            active_job_json.write_text(json.dumps({"state": "running"}), encoding="utf-8")
            _set_mtime(active_job_json, old_time)
            _set_mtime(active_job, old_time)

            # Protected files/dirs MUST NEVER be touched even if old
            sched_log = root / "data" / "logs" / "analytics_scheduler.log"
            sched_log.parent.mkdir(parents=True)
            sched_log.write_text("keep", encoding="utf-8")
            _set_mtime(sched_log, old_time)

            strategy_file = root / "data" / "strategy" / "weekly_topic_plan.json"
            strategy_file.parent.mkdir(parents=True)
            strategy_file.write_text("{}", encoding="utf-8")
            _set_mtime(strategy_file, old_time)

            profile_dir = root / "data" / "runtime" / "opencode" / "browser_profile"
            profile_dir.mkdir(parents=True)
            profile_cookie = profile_dir / "Cookies"
            profile_cookie.write_text("cookie", encoding="utf-8")
            _set_mtime(profile_cookie, old_time)
            _set_mtime(profile_dir, old_time)

            config_file = root / "config" / "windows_runtime.json"
            config_file.parent.mkdir(parents=True)
            config_file.write_text("{}", encoding="utf-8")
            _set_mtime(config_file, old_time)

            summary = cleanup_old_history(root, days=7, now=now)

            self.assertEqual(summary["removed_count"], 6)
            self.assertEqual(summary["failed_paths"], [])
            self.assertEqual(summary["skipped_active"], [str(Path("data/runtime/opencode/cli_jobs/cli-active"))])

            self.assertFalse(old_lit.parent.exists())
            self.assertFalse(old_run.exists())
            self.assertFalse(old_job.exists())
            self.assertFalse(old_archived_jobs.exists())
            self.assertFalse(old_shot.exists())
            self.assertFalse(old_log.exists())

            self.assertTrue(recent_pdf.exists())
            self.assertTrue(active_job_json.exists())
            self.assertTrue(sched_log.exists())
            self.assertTrue(strategy_file.exists())
            self.assertTrue(profile_cookie.exists())
            self.assertTrue(config_file.exists())

    def test_dry_run_does_not_delete(self) -> None:
        now = time.time()
        old_time = now - (10 * 86400)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_shot = root / "data" / "runtime" / "delivery_screenshots" / "old.png"
            old_shot.parent.mkdir(parents=True)
            old_shot.write_bytes(b"png")
            _set_mtime(old_shot, old_time)

            summary = cleanup_old_history(root, days=7, dry_run=True, now=now)
            self.assertEqual(summary["removed_count"], 1)
            self.assertTrue(old_shot.exists())


if __name__ == "__main__":
    unittest.main()
