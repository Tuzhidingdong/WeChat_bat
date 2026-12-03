from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import dedup_checker, worker_orchestrator
from scripts.literature_typesetter import (
    auto_repair_and_verify_grounding,
    check_numerical_consistency,
)
from scripts.run_daily_draft import run_daily_pipeline


def test_resolve_ledger_path_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    assert dedup_checker.resolve_ledger_path() == Path("data/editorial/history_ledger.json")
    assert dedup_checker.resolve_ledger_path("guoke_lowcarbon") == Path(
        "data/editorial/history_ledger_guoke.json"
    )
    assert dedup_checker.resolve_ledger_path("research_subscription") == Path(
        "data/editorial/history_ledger_chenghue.json"
    )

    dedup_checker.record_draft_batch(
        "guoke_lowcarbon",
        [{"title": "Guoke Article", "html_body": "<p>Guoke body</p>", "doi": "10.1000/guoke1"}],
        appmsgid="101",
    )
    assert Path("data/editorial/history_ledger_guoke.json").exists()
    assert not Path("data/editorial/history_ledger_chenghue.json").exists()

    is_dup_other, _ = dedup_checker.check_duplicate(
        {"title": "Guoke Article", "html_body": "<p>Guoke body</p>", "doi": "10.1000/guoke1"},
        "research_subscription",
    )
    assert not is_dup_other

    is_dup_same, _ = dedup_checker.check_duplicate(
        {"title": "Guoke Article", "html_body": "<p>Guoke body</p>", "doi": "10.1000/guoke1"},
        "guoke_lowcarbon",
    )
    assert is_dup_same


def test_opencode_bridge_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    custom_dir = tmp_path / "custom_bridge"
    custom_dir.mkdir()
    monkeypatch.setenv("OPENCODE_BRIDGE_DIR", str(custom_dir))
    reloaded = importlib.reload(worker_orchestrator)
    try:
        assert reloaded.OPENCODE_BRIDGE_DIR == custom_dir
        monkeypatch.delenv("OPENCODE_BRIDGE_DIR", raising=False)
        reloaded_default = importlib.reload(worker_orchestrator)
        assert str(reloaded_default.OPENCODE_BRIDGE_DIR) == worker_orchestrator.DEFAULT_OPENCODE_BRIDGE_DIR
    finally:
        monkeypatch.delenv("OPENCODE_BRIDGE_DIR", raising=False)
        importlib.reload(worker_orchestrator)


def test_opencode_bridge_lock_mutual_exclusion_and_timeout(tmp_path: Path):
    lock_file = tmp_path / "opencode_bridge.lock"
    with worker_orchestrator.opencode_bridge_lock(timeout_seconds=1.0, poll_interval=0.05, lock_path=lock_file):
        # Attempting to acquire the same lock from another handle/context must time out
        with pytest.raises(TimeoutError):
            with worker_orchestrator.opencode_bridge_lock(
                timeout_seconds=0.25, poll_interval=0.05, lock_path=lock_file
            ):
                pass
    # Once released, re-acquiring succeeds immediately
    with worker_orchestrator.opencode_bridge_lock(timeout_seconds=0.5, poll_interval=0.05, lock_path=lock_file):
        assert lock_file.exists()


def test_auto_repair_and_verify_grounding_single_pass():
    bundle = {
        "figures": [
            {
                "fig_id": 1,
                "subpanels_detected": ["a", "b"],
                "full_caption": "Fig. 1 | Characterization. a, XRD pattern. b, TEM image.",
                "subpanel_clauses": {"a": "a, XRD pattern.", "b": "b, TEM image."},
            }
        ]
    }
    broken_md = (
        "# 标题\n\n"
        "![图 1 ｜ 表征结果。a，XRD图谱](https://mmbiz.qpic.cn/fig1.png)\n\n"
        "文献信息：测试\n"
    )
    repaired = auto_repair_and_verify_grounding(
        bundle, broken_md, fig_cdn_map={1: "https://mmbiz.qpic.cn/fig1.png"}
    )
    assert "b，" in repaired

    # Invalid bundle where figure order cannot be repaired (duplicate fig_id) still fails cleanly
    bad_bundle = {
        "figures": [
            {"fig_id": 1, "subpanels_detected": [], "full_caption": "Fig. 1 | A"},
            {"fig_id": 1, "subpanels_detected": [], "full_caption": "Fig. 1 | B"},
        ]
    }
    with pytest.raises(AssertionError):
        auto_repair_and_verify_grounding(bad_bundle, broken_md)


def test_check_numerical_consistency_non_blocking(capsys: pytest.CaptureFixture[str]):
    bundle = {
        "abstract": "The catalyst achieved 95.2% Faradaic efficiency at 300 K and 1.2 V.",
        "sections": [{"text": "Stability lasted for 100 h at 10 mA."}],
        "figures": [{"full_caption": "Fig. 1 | LSV at 50 mV."}],
    }
    md_ok = "在 300 K 和 1.2 V 下法拉第效率达 95.2%，在 10 mA 下稳定运行 100 h。"
    assert check_numerical_consistency(bundle, md_ok) == []

    md_mismatch = "在 450 K 下性能达到 88.8%。"
    mismatches = check_numerical_consistency(bundle, md_mismatch)
    assert "450K" in mismatches
    assert "88.8%" in mismatches
    captured = capsys.readouterr()
    assert "[Numeric Spot-Check WARNING]" in captured.out


def test_no_workers_fails_fast_when_slots_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        run_daily_pipeline(account_name="guoke_lowcarbon", use_workers=False)
    assert exc_info.value.code == 2
