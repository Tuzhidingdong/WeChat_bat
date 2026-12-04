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


def test_worker_orchestrator_no_hardcoded_models_and_dynamic_free_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    source = Path(worker_orchestrator.__file__).read_text(encoding="utf-8")
    assert "FREE_MODELS" not in source
    assert "beam-free" not in source
    assert "longcat-2.5-free" not in source

    catalog = [
        {"providerID": "opencode", "id": "free-alpha", "status": "active", "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}},
        {"providerID": "opencode", "id": "paid-beta", "status": "active", "cost": {"input": 1.5, "output": 2.0, "cache": {"read": 0, "write": 0}}},
        {"providerID": "opencode", "id": "unknown-cost", "status": "active"},
        {"providerID": "opencode", "id": "disabled-free", "status": "disabled", "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}},
        {"providerID": "opencode", "id": "free-gamma", "status": "active", "cost": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}},
    ]
    assert worker_orchestrator._extract_free_model_ids_from_catalog(catalog) == [
        "opencode/free-alpha",
        "opencode/free-gamma",
    ]

    monkeypatch.setattr(worker_orchestrator, "discover_free_models", lambda *_args, **_kwargs: ["opencode/free-alpha", "opencode/free-gamma"])
    assert worker_orchestrator._build_free_cascade_chain(tmp_path) == [
        "opencode/free-alpha",
        "opencode/free-gamma",
    ]
    assert worker_orchestrator._build_free_cascade_chain(tmp_path, "opencode/free-gamma") == [
        "opencode/free-gamma",
        "opencode/free-alpha",
    ]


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


def test_tiered_grounding_degraded_pass_and_rerender_without_duplicate_header(tmp_path: Path):
    from scripts.multi_draft_builder import prepare_literature_article

    bundle_path = tmp_path / "full_paper_bundle.json"
    bundle_data = {
        "abstract": "Tested at 300 K.",
        "sections": [{"title": "Results", "paragraphs": ["Yield reached 92.5% at 1.5 V."]}],
        "figures": [
            {
                "fig_id": 1,
                "subpanels_detected": ["a", "b"],
                "full_caption": "Fig. 1 | XRD and TEM. a, XRD. b, TEM.",
                "subpanel_clauses": {"a": "a, XRD.", "b": "b, TEM."},
            },
            {
                "fig_id": 2,
                "subpanels_detected": ["a", "b"],
                "full_caption": "Fig. 2 | LSV and EIS. a, LSV. b, EIS.",
                "subpanel_clauses": {"a": "a, LSV.", "b": "b, EIS."},
            },
        ],
    }
    bundle_path.write_text(json.dumps(bundle_data, ensure_ascii=False), encoding="utf-8")

    # Missing fig 2 in markdown -> repaired deterministically, re-rendered without duplicating # title or > digest,
    # and audit_failed=True triggers '[待复核] ' prefix without raising AssertionError.
    md_body = (
        "<!-- COLLECTION_PILLAR_ID: literature_manuscript -->\n"
        "# 独家顶刊精读：测试标题\n\n"
        "> 导语摘要内容，不应出现在正文重复渲染中。\n\n"
        "## 1. 研究背景\n\n"
        "![图 1 ｜ XRD 与 TEM。a，XRD 图谱](https://mmbiz.qpic.cn/fig1.png)\n\n"
        "实验在 300 K 与 1.5 V 下获得 92.5% 的收率。\n"
    )
    art = {
        "slot": 1,
        "title": "独家顶刊精读：测试标题",
        "pillar_id": "literature_manuscript",
        "bundle_path": str(bundle_path),
        "figures_cdn_map": {1: "https://mmbiz.qpic.cn/fig1.png", 2: "https://mmbiz.qpic.cn/fig2.png"},
        "md_body": md_body,
        "html_body": "<p>stale</p>",
        "audit_failed": True,
    }

    html_out = prepare_literature_article(art, "guoke_lowcarbon", idx=0)
    assert art["title"].startswith("[待复核] ")
    # Calling again does not duplicate [待复核]
    prepare_literature_article(art, "guoke_lowcarbon", idx=0)
    assert not art["title"].startswith("[待复核] [待复核] ")
    # Re-rendered HTML must not contain duplicate H1 or blockquote digest
    assert "独家顶刊精读：测试标题" not in html_out
    assert "导语摘要内容" not in html_out
    assert "https://mmbiz.qpic.cn/fig2.png" in html_out


def test_tiered_grounding_minor_subpanel_flaw_degrades_gracefully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from scripts import multi_draft_builder

    bundle_path = tmp_path / "full_paper_bundle.json"
    bundle_path.write_text(
        json.dumps(
            {
                "figures": [
                    {"fig_id": 1, "subpanels_detected": ["a", "b"], "full_caption": "Fig. 1 | A. a, X. b, Y."},
                    {"fig_id": 2, "subpanels_detected": ["a"], "full_caption": "Fig. 2 | B. a, Z."},
                ]
            }
        ),
        encoding="utf-8",
    )

    def _raise_minor(*args, **kwargs):
        raise AssertionError("[SUBPANEL_TRUNCATION_VIOLATION] simulated minor tail mismatch")

    monkeypatch.setattr(multi_draft_builder, "auto_repair_and_verify_grounding", _raise_minor)
    art = {
        "slot": 1,
        "title": "论文精读测试",
        "pillar_id": "literature_manuscript",
        "bundle_path": str(bundle_path),
        "figures_cdn_map": {1: "https://mmbiz.qpic.cn/fig1.png", 2: "https://mmbiz.qpic.cn/fig2.png"},
        "md_body": "# 论文精读测试\n\n![图 1 ｜ A。a，X](https://mmbiz.qpic.cn/fig1.png)\n\n![图 2 ｜ B。a，Z](https://mmbiz.qpic.cn/fig2.png)\n",
        "html_body": '<img src="https://mmbiz.qpic.cn/fig1.png"><img src="https://mmbiz.qpic.cn/fig2.png">',
    }
    multi_draft_builder.prepare_literature_article(art, "guoke_lowcarbon", idx=0)
    assert art["title"].startswith("[待复核] ")


def test_check_numerical_consistency_reads_section_paragraphs():
    bundle = {
        "abstract": "",
        "sections": [
            {
                "title": "2. Electrochemical Performance at 350 K",
                "paragraphs": [
                    "The cell delivered 185.4 mAh/g over 500 cycles.",
                    "Retention remained 96.1% after cycling.",
                ],
            }
        ],
        "figures": [],
    }
    md_text = "在 350 K 下，电池比容量为 185.4 mAh/g，循环 500 cycles 后容量保持率为 96.1%。"
    assert check_numerical_consistency(bundle, md_text) == []


def test_legacy_ledger_auto_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    legacy_path = Path("data/editorial/history_ledger.json")
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "records": [
                    {"id": "1", "account": "guoke_lowcarbon", "doi": "10.1000/g1", "title": "Guoke Old"},
                    {"id": "2", "account": "research_subscription", "doi": "10.1000/r1", "title": "Research Old"},
                    {"id": "3", "account": "both", "doi": "10.1000/both1", "title": "Shared Seed"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    guoke_ledger = dedup_checker.load_ledger("guoke_lowcarbon")
    guoke_dois = {r["doi"] for r in guoke_ledger["records"]}
    assert guoke_dois == {"10.1000/g1", "10.1000/both1"}
    assert Path("data/editorial/history_ledger_guoke.json").exists()

    is_dup, _ = dedup_checker.check_duplicate(
        {"title": "New Title", "html_body": "<p>body</p>", "doi": "10.1000/g1"},
        "guoke_lowcarbon",
    )
    assert is_dup


def test_match_uploaded_file_item_rejects_previous_cover():
    from scripts.literature_typesetter import _match_uploaded_file_item

    seen = {"1001"}
    latest = [
        {"file_id": "1001", "name": "cover_sub_chenghue_s4.png", "cdn_url": "https://mmbiz.qpic.cn/cover4"},
        {"file_id": "1000", "name": "cover_head_chenghue.png", "cdn_url": "https://mmbiz.qpic.cn/cover1"},
    ]
    assert _match_uploaded_file_item(latest, "paper_chenghue_fig1.png", seen) is None

    latest_after = [
        {"file_id": "1002", "name": "paper_chenghue_fig1.png", "cdn_url": "https://mmbiz.qpic.cn/fig1"},
        *latest,
    ]
    matched = _match_uploaded_file_item(latest_after, "paper_chenghue_fig1.png", seen)
    assert matched is not None
    assert matched["file_id"] == "1002"
    assert matched["cdn_url"] == "https://mmbiz.qpic.cn/fig1"


def test_validate_uploaded_assets_isolation_blocks_cover_collision():
    from scripts.literature_typesetter import validate_uploaded_assets_isolation

    covers = {
        "slot1": {"cdn_url": "https://mmbiz.qpic.cn/cover1"},
        "slot4": {"cdn_url": "https://mmbiz.qpic.cn/cover4"},
    }
    validate_uploaded_assets_isolation(
        {1: "https://mmbiz.qpic.cn/fig1", 2: "https://mmbiz.qpic.cn/fig2"},
        covers,
    )

    with pytest.raises(AssertionError, match="ASSET_ISOLATION_VIOLATION"):
        validate_uploaded_assets_isolation(
            {1: "https://mmbiz.qpic.cn/cover4", 2: "https://mmbiz.qpic.cn/fig2"},
            covers,
        )

    with pytest.raises(AssertionError, match="ASSET_ISOLATION_VIOLATION"):
        validate_uploaded_assets_isolation(
            {1: "https://mmbiz.qpic.cn/fig1", 2: "https://mmbiz.qpic.cn/fig1"},
            covers,
        )


def test_prepare_literature_article_blocks_cover_url_in_body(tmp_path: Path):
    from scripts.multi_draft_builder import prepare_literature_article

    bundle = {
        "figures": [
            {"fig_id": 1, "subpanels_detected": [], "full_caption": "Fig. 1 | A"},
            {"fig_id": 2, "subpanels_detected": [], "full_caption": "Fig. 2 | B"},
        ]
    }
    bp = tmp_path / "bundle.json"
    bp.write_text(json.dumps(bundle), encoding="utf-8")
    md = (
        "# 测试标题\n\n"
        "> 测试摘要\n\n"
        "![图 1 ｜ A](https://mmbiz.qpic.cn/cover4)\n\n"
        "![图 2 ｜ B](https://mmbiz.qpic.cn/fig2)\n"
    )
    art = {
        "slot": 1,
        "title": "测试标题",
        "pillar_id": "scientific_agents",
        "bundle_path": str(bp),
        "md_body": md,
        "figures_cdn_map": {1: "https://mmbiz.qpic.cn/cover4", 2: "https://mmbiz.qpic.cn/fig2"},
        "html_body": '<p><img src="https://mmbiz.qpic.cn/cover4" /><img src="https://mmbiz.qpic.cn/fig2" /></p>',
        "cdn_url": "https://mmbiz.qpic.cn/cover1",
    }
    with pytest.raises(AssertionError, match="COVER_FIGURE_COLLISION"):
        prepare_literature_article(
            art,
            "research_subscription",
            idx=0,
            all_cover_urls={"https://mmbiz.qpic.cn/cover1", "https://mmbiz.qpic.cn/cover4"},
        )


def test_build_multi_article_draft_offline_e2e_and_no_post_write_dedup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import contextlib
    from scripts import multi_draft_builder

    # Verify post-writing check_duplicate is completely removed from multi_draft_builder
    builder_src = Path(multi_draft_builder.__file__).read_text(encoding="utf-8")
    assert "check_duplicate" not in builder_src

    bundle = {
        "figures": [
            {"fig_id": 1, "subpanels_detected": [], "full_caption": "Fig. 1 | A"},
            {"fig_id": 2, "subpanels_detected": [], "full_caption": "Fig. 2 | B"},
        ]
    }
    bp = tmp_path / "bundle.json"
    bp.write_text(json.dumps(bundle), encoding="utf-8")

    class _FakePage:
        url = "https://mp.weixin.qq.com/cgi-bin/home?t=home/index&token=123456"

        def goto(self, *_args, **_kwargs):
            return None

        def wait_for_timeout(self, *_args, **_kwargs):
            return None

        def evaluate(self, script, *_args, **_kwargs):
            if "operate_appmsg" in str(script):
                return {"base_resp": {"ret": 0}, "appMsgId": "999888"}
            return ["card1"]

        def screenshot(self, path, **_kwargs):
            Path(path).write_bytes(b"PNG")

    class _FakeContext:
        pages = [_FakePage()]

        def new_page(self):
            return self.pages[0]

        def close(self):
            return None

    class _FakePlaywright:
        chromium = type("_Chr", (), {"launch_persistent_context": lambda *_a, **_kw: _FakeContext()})()

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "accounts.json").write_text(
        json.dumps({"accounts": {"guoke_lowcarbon": {"display_name": "Guoke Test", "profile_dir": str(tmp_path / "profile")}}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(multi_draft_builder, "sync_playwright", lambda: contextlib.nullcontext(_FakePlaywright()))
    monkeypatch.setattr(multi_draft_builder, "ensure_publication_footer", lambda html, _acc, _pid: (html + "<p>footer</p>", {}))
    recorded = []
    monkeypatch.setattr(multi_draft_builder, "record_draft_batch", lambda acc, arts, aid: recorded.append((acc, len(arts), aid)))

    articles = [
        {
            "slot": 1,
            "title": "主篇测试",
            "pillar_id": "literature_manuscript",
            "bundle_path": str(bp),
            "md_body": "# 主篇测试\n\n> 摘要\n\n![图 1 ｜ A](https://mmbiz.qpic.cn/fig1)\n\n![图 2 ｜ B](https://mmbiz.qpic.cn/fig2)\n",
            "figures_cdn_map": {1: "https://mmbiz.qpic.cn/fig1", 2: "https://mmbiz.qpic.cn/fig2"},
            "html_body": '<p><img src="https://mmbiz.qpic.cn/fig1" /><img src="https://mmbiz.qpic.cn/fig2" /></p>',
            "file_id": "cov1",
            "cdn_url": "https://mmbiz.qpic.cn/cover1",
        },
        {
            "slot": 2,
            "title": "次篇测试",
            "pillar_id": "scientific_agents",
            "html_body": "<p>次篇正文</p>",
            "file_id": "cov2",
            "cdn_url": "https://mmbiz.qpic.cn/cover2",
        },
    ]

    res = multi_draft_builder.build_multi_article_draft("guoke_lowcarbon", articles)
    assert res["appmsgid"] == "999888"
    assert recorded == [("guoke_lowcarbon", 2, "999888")]
