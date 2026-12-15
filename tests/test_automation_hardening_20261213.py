"""Regression tests for 2026-12-13 automation hardening:
1. Title sanitization (LLM meta prefixes & leaked raw English suffixes).
2. Safe move-only archival of stale (>24h) confirmed-dead CLI jobs.
3. Aggressive exponential cooldown ramp on repeated transient/rate-limit failures.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import literature_typesetter as lt
from scripts import opencode_cli_runner as cli
from scripts import run_daily_draft as rdd
from scripts import worker_orchestrator as wo


def _write_cli_job(root: Path, job_id: str, *, state: str = "interrupted", mtime: float | None = None) -> Path:
    job_dir = root / "data" / "runtime" / "opencode" / "cli_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    events_path = job_dir / "events.jsonl"
    events_path.write_text("", encoding="utf-8")
    (job_dir / "stderr.log").write_text("", encoding="utf-8")
    from datetime import datetime, timezone
    created_iso = (
        datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        if mtime is not None
        else "2026-12-10T00:00:00+00:00"
    )
    record = {
        "schema_version": 1,
        "engine": "opencode_cli",
        "job_id": job_id,
        "attempt_id": job_id,
        "role": "translator",
        "worker_slot": "translator_body_1_abcd1234",
        "model_id": "opencode/free-test",
        "input_signature": "sig-old",
        "task_sha256": "task-sha",
        "agent_policy_sha256": "policy-sha",
        "artifact_path": None,
        "result_path": None,
        "events_path": str(events_path.resolve()),
        "stderr_path": str((job_dir / "stderr.log").resolve()),
        "state": state,
        "created_at": created_iso,
        "started_at": created_iso,
        "finished_at": "2026-12-10T00:01:00+00:00",
        "pid": 999991,
        "supervisor_pid": 999991,
        "process_start_token": "windows:111111",
        "exit_code": 1,
        "final_text_sha256": None,
        "session_id": None,
        "requested_session_id": None,
        "error": "Worker was cancelled by the local controller.",
        "cancelled_by_controller": True,
    }
    sidecar = {
        "schema_version": 3,
        "chunk_id": job_id,
        "attempt_id": job_id,
        "job_id": job_id,
        "supervisor_pid": 999991,
        "child_pid": 999992,
        "supervisor_start_token": "windows:111111",
        "child_start_token": "windows:222222",
        "remote_state": "failed",
        "local_state": "terminal_failure",
        "child_exit_code": 1,
        "output_path": str(events_path.resolve()),
        "updated_at": "2026-12-10T00:01:00+00:00",
    }
    (job_dir / "job.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    (job_dir / f"{job_id}.supervisor.json").write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
    if mtime is not None:
        for p in [*job_dir.iterdir(), job_dir]:
            os.utime(p, (mtime, mtime))
    return job_dir


class TitleSanitizationTests(unittest.TestCase):
    def test_strips_article_draft_and_meta_prefixes(self):
        raw = "Article Draft: 从「跟跑」到「领跑」——青年学者的独立方向觉醒"
        self.assertEqual(
            lt.sanitize_wechat_title(raw),
            "从「跟跑」到「领跑」——青年学者的独立方向觉醒",
        )
        self.assertEqual(
            lt.sanitize_wechat_title("**Title:** 新型电催化析氧机制解析"),
            "新型电催化析氧机制解析",
        )
        self.assertEqual(
            lt.sanitize_wechat_title("草稿：固态电池界面输运与枝晶抑制"),
            "固态电池界面输运与枝晶抑制",
        )

    def test_strips_leaked_raw_english_paper_suffix(self):
        raw = "学术生态观察与青年科研成长 · Development of hybrid inorganic oxyhalide"
        self.assertEqual(
            lt.sanitize_wechat_title(raw),
            "学术生态观察与青年科研成长",
        )

    def test_preserves_valid_scientific_terms_and_journal_names(self):
        valid_titles = [
            "康奈尔大学团队最新发表于Nano Letters：氮化钛/蓝宝石界面的三维位错网络重构与原子尺度相互作用机制",
            "国内大科学装置与科研方法：工况电化学阻抗(Operando EIS)弛豫时间分布",
            "【前沿视野】球差电镜低剂量iDPC成像：分子筛孔道位点识别的参数联调与假阳性排除",
        ]
        for title in valid_titles:
            self.assertEqual(lt.sanitize_wechat_title(title), title)

    def test_extract_meta_from_markdown_sanitizes_title(self):
        md = "# Article Draft: 从「跟跑」到「领跑」——青年学者的独立方向觉醒\n\n> 摘要内容。\n\n正文。"
        title, digest, _body = rdd.extract_meta_from_markdown(md, "兜底标题")
        self.assertEqual(title, "从「跟跑」到「领跑」——青年学者的独立方向觉醒")
        self.assertEqual(digest, "摘要内容。")


class StaleDeadJobArchivalTests(unittest.TestCase):
    def test_archives_only_stale_confirmed_dead_jobs_and_preserves_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            now_ts = 1_800_000_000.0
            old_ts = now_ts - 30 * 3600.0
            recent_ts = now_ts - 2 * 3600.0

            old_dead_id = "cli-" + "1" * 32
            recent_dead_id = "cli-" + "2" * 32
            old_active_id = "cli-" + "3" * 32
            old_unknown_id = "cli-" + "4" * 32

            _write_cli_job(root, old_dead_id, mtime=old_ts)
            _write_cli_job(root, recent_dead_id, mtime=recent_ts)
            _write_cli_job(root, old_active_id, state="running", mtime=old_ts)
            _write_cli_job(root, old_unknown_id, state="running", mtime=old_ts)

            def fake_inspect(_root, jid, **_kw):
                if jid == old_dead_id:
                    return {"state": "TERMINAL_INTERRUPTED", "job_id": jid}
                if jid == old_active_id:
                    return {"state": "ACTIVE_VERIFIED", "job_id": jid}
                return {"state": "PROCESS_IDENTITY_UNKNOWN", "job_id": jid}

            with patch.object(cli, "inspect_cli_job_lifecycle", side_effect=fake_inspect):
                res = cli.archive_stale_dead_cli_jobs(root, max_age_hours=24.0, now_ts=now_ts)

            self.assertEqual(res["archived"], [old_dead_id])
            self.assertEqual(res["skipped_recent"], [recent_dead_id])
            self.assertEqual(res["skipped_active"], [old_active_id])
            self.assertEqual(res["skipped_unknown"], [old_unknown_id])

            jobs_root = root / "data" / "runtime" / "opencode" / "cli_jobs"
            self.assertFalse((jobs_root / old_dead_id).exists())
            self.assertTrue((jobs_root / recent_dead_id).exists())
            self.assertTrue((jobs_root / old_active_id).exists())
            self.assertTrue((jobs_root / old_unknown_id).exists())

            archived_job_json = Path(res["archive_dir"]) / old_dead_id / "job.json"
            self.assertTrue(archived_job_json.is_file())


class AggressiveCooldownRampTests(unittest.TestCase):
    def setUp(self) -> None:
        wo._reset_worker_throttle_state()

    def tearDown(self) -> None:
        wo._reset_worker_throttle_state()

    def test_transient_service_ramps_aggressively_after_first_failure(self):
        model_id = "opencode/flaky-timeout-free"
        with patch.object(wo, "_persist_model_cooldown_locked"):
            wo._note_worker_rate_limit("504 timeout", model_id=model_id, remote_state="failed")
            _, rem1, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertGreater(rem1, 50.0)
            self.assertLessEqual(rem1, 65.0)

            wo._note_worker_rate_limit("504 timeout", model_id=model_id, remote_state="failed")
            _, rem2, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertGreater(rem2, 220.0)
            self.assertLessEqual(rem2, 245.0)

            wo._note_worker_rate_limit("504 timeout", model_id=model_id, remote_state="failed")
            _, rem3, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertGreater(rem3, 940.0)
            self.assertLessEqual(rem3, 965.0)

    def test_rate_limit_transient_ramps_per_model(self):
        model_id = "opencode/flaky-429-free"
        with patch.object(wo, "_persist_model_cooldown_locked"):
            wo._note_worker_rate_limit("429 too many requests", model_id=model_id, remote_state="failed")
            _, rem1, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertGreater(rem1, 20.0)

            wo._note_worker_rate_limit("429 too many requests", model_id=model_id, remote_state="failed")
            _, rem2, _ = wo._is_model_temporarily_unavailable(model_id)
            self.assertGreater(rem2, 80.0)


if __name__ == "__main__":
    unittest.main()
