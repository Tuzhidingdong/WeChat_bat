from __future__ import annotations

import pytest

from scripts import figure_caption_contract as fcc
from scripts import literature_typesetter as lt
from scripts import render_wechat as rw


def _sample_bundle() -> dict:
    return {
        "meta": {
            "title": "Self-Organized Defect Phases along Dislocations in Irradiated Alloys",
            "journal": "Physical Review Letters",
            "year": 2026,
            "doi": "10.1103/wwnl-8ds1",
            "authors": ["N. T. Saunders", "R. S. Averback", "P. Bellon"],
            "institutions": ["University of Illinois Urbana-Champaign"],
        },
        "figures": [
            {"fig_id": 1, "label": "Fig. 1", "caption": "Fig. 1 Dislocation defect phase."},
            {"fig_id": 2, "label": "Fig. 2", "caption": "Fig. 2 Necklace structure."},
        ],
    }


def test_inline_figure_caption_slot_is_resolved_and_never_leaks_to_html():
    bundle = _sample_bundle()
    # Reproduces the 2026-12-14 bug: Writer placed markers at the END of prose lines!
    md = (
        "# UIUC团队PRL：辐照合金位错线上的自组织缺陷相与纳米项链结构\n\n"
        "> 摘要内容。\n\n"
        "## 1. 位错偏析机制\n\n"
        "实验观测表明溶质原子沿位错线形成周期性团簇，如图 1 所示。<!-- FIGURE_CAPTION_SLOT: 1 -->\n\n"
        "进一步的高分辨表征揭示了纳米项链结构。<!-- FIGURE_CAPTION_SLOT: 2 -->\n\n"
        "撰文：林晨    审核：张斌    编辑：沈青\n"
    )
    approved_captions = {
        1: "位错线上的自组织缺陷相表征。",
        2: "周期性纳米项链结构演化。",
    }
    cdn_map = {
        1: "https://mmbiz.qpic.cn/mmbiz_png/test_fig1/0",
        2: "https://mmbiz.qpic.cn/mmbiz_png/test_fig2/0",
    }

    assembled = fcc.assemble_slot1_figure_captions(md, bundle, approved_captions, cdn_map)
    assembled = fcc.ensure_slot1_authentic_metadata_card(assembled, bundle["meta"])
    fcc.validate_slot1_metadata_card(assembled, bundle["meta"]["doi"])
    fcc.assert_no_leaked_internal_markers(assembled, context="test_md")

    assert "FIGURE_CAPTION_SLOT" not in assembled
    assert "![图 1 ｜ 位错线上的自组织缺陷相表征。](https://mmbiz.qpic.cn/mmbiz_png/test_fig1/0)" in assembled
    assert "![图 2 ｜ 周期性纳米项链结构演化。](https://mmbiz.qpic.cn/mmbiz_png/test_fig2/0)" in assembled
    assert "文献信息" in assembled
    assert "10.1103/wwnl-8ds1" in assembled

    html_body = rw.render(assembled)
    fcc.assert_no_leaked_internal_markers(html_body, context="test_html")
    fcc.validate_slot1_metadata_card(html_body, bundle["meta"]["doi"])
    assert "FIGURE_CAPTION_SLOT" not in html_body
    assert "&lt;!--" not in html_body


def test_render_wechat_deterministically_strips_stray_internal_markers_without_crashing():
    md_with_stray = (
        "# 标题\n\n"
        "正文段落一。<!-- FIGURE_CAPTION_SLOT: 9 -->\n\n"
        "正文段落二。&lt;!-- FIGURE_CAPTION_SLOT: 10 --&gt;\n\n"
        "正文段落三。<!-- COLLECTION_PILLAR_ID: literature_manuscript -->\n"
    )
    html_out = rw.render(md_with_stray)
    assert "正文段落一。" in html_out
    assert "正文段落二。" in html_out
    assert "正文段落三。" in html_out
    assert "FIGURE_CAPTION_SLOT" not in html_out
    assert "COLLECTION_PILLAR_ID" not in html_out
    assert "&lt;!--" not in html_out


def test_ensure_and_validate_slot1_metadata_card():
    bundle = _sample_bundle()
    md_without_card = "# 标题\n\n正文段落。\n\n撰文：林晨    审核：张斌    编辑：沈青\n"
    with pytest.raises(ValueError, match="ACADEMIC_METADATA_MISSING"):
        fcc.validate_slot1_metadata_card(md_without_card, "10.1103/wwnl-8ds1")

    fixed = fcc.ensure_slot1_authentic_metadata_card(md_without_card, bundle["meta"])
    fcc.validate_slot1_metadata_card(fixed, "10.1103/wwnl-8ds1")
    assert fixed.index("文献信息") < fixed.index("撰文：林晨")
    assert "Physical Review Letters (2026)" in fixed
    assert "N. T. Saunders" in fixed
    assert "10.1103/wwnl-8ds1" in fixed

    # Wrong DOI must still fail validation
    with pytest.raises(ValueError, match="ACADEMIC_METADATA_MISSING"):
        fcc.validate_slot1_metadata_card(fixed, "10.1038/other-doi")


def test_sanitize_wechat_title_unwraps_literal_prompt_brackets_but_keeps_crystal_indices():
    raw = "[N. T. Saunders 团队] [最新] [PRL]：[辐照合金位错线上的自组织缺陷相与纳米项链结构]"
    cleaned = lt.sanitize_wechat_title(raw)
    assert "[" not in cleaned and "]" not in cleaned
    assert "N. T. Saunders 团队" in cleaned
    assert "PRL：辐照合金位错线上的自组织缺陷相与纳米项链结构" in cleaned

    crystal = "构筑单一 [0001] 取向锌负极消除晶格错配"
    assert lt.sanitize_wechat_title(crystal) == crystal


def test_extract_meta_strips_llm_conversational_preamble_and_meta_h1():
    from scripts import run_daily_draft as rdd

    leaked_md = (
        "# 文章生成任务\n\n"
        "依据任务要求，我将撰写一篇关于AI4S开源工具与表征计算实操——微动力学模拟与火山图绘制框架"
        "（聚焦：本地轻量部署与自动化工作流）的微信专栏文章。文章将严格避免与已完成文章主题、方法、案例重复，确保原创性与新意。\n\n"
        "下面是完整的Markdown正文:\n\n"
        "🏷️ 专栏：【计算实战】\n"
        "# 微动力学模拟与火山图绘制：本地轻量部署与自动化工作流实战\n\n"
        "> 在催化材料设计与功能材料筛选的浩瀚海洋中，微动力学模拟起着关键作用。\n\n"
        "## 1. 核心数学模型\n正文内容。\n"
    )
    title, digest, body_md = rdd.extract_meta_from_markdown(
        leaked_md, "AI4S开源工具与表征计算实操：微动力学模拟与火山图绘制"
    )
    assert title == "微动力学模拟与火山图绘制：本地轻量部署与自动化工作流实战"
    assert "文章生成任务" not in title
    assert "依据任务要求" not in body_md
    assert "下面是完整的Markdown正文" not in body_md
    assert "🏷️ 专栏：【计算实战】" in body_md
    assert "微动力学模拟起着关键作用" in digest

    # Even when the LLM omitted a second H1 after stripping the preamble, fallback_title is used cleanly.
    leaked_no_second_h1 = leaked_md.replace(
        "# 微动力学模拟与火山图绘制：本地轻量部署与自动化工作流实战\n\n", ""
    )
    title2, _digest2, body2 = rdd.extract_meta_from_markdown(
        leaked_no_second_h1, "AI4S开源工具与表征计算实操：微动力学模拟与火山图绘制"
    )
    assert title2 == "AI4S开源工具与表征计算实操：微动力学模拟与火山图绘制"
    assert "依据任务要求" not in body2
