from __future__ import annotations

from pathlib import Path
from PIL import Image
import pytest

from scripts import editorial_cover_renderer as ecr
from scripts import literature_typesetter as lt


def test_procedural_svg_deterministic_and_unique():
    v1 = ecr.generate_voronoi_svg("doi:10.1038/a", 335, 383)
    v2 = ecr.generate_voronoi_svg("doi:10.1038/a", 335, 383)
    v3 = ecr.generate_voronoi_svg("doi:10.1038/b", 335, 383)
    assert v1 == v2
    assert v1 != v3
    assert "<polygon" in v1

    e1 = ecr.generate_energy_contour_svg("doi:10.1038/c", 335, 383)
    e2 = ecr.generate_energy_contour_svg("doi:10.1038/c", 335, 383)
    e3 = ecr.generate_energy_contour_svg("doi:10.1038/d", 335, 383)
    assert e1 == e2
    assert e1 != e3
    assert "<polyline" in e1


def test_html_builders_are_offline_and_escaped(tmp_path: Path):
    head_html = ecr.build_head_cover_html(
        account_name="guoke_lowcarbon",
        journal_tag="Nature Comm. <2024> & Review",
        headline_line1="高电流密度 <Ni-Ru> 协同催化",
        headline_line2="实现 1000 mA/cm² & 稳定运行",
        meta_line="清华 & 中科大团队",
        out_path=tmp_path / "cover_head_guoke_test_20261212_v2.png",
    )
    head_without_xmlns = head_html.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in head_without_xmlns
    assert "https://" not in head_without_xmlns
    assert "&lt;Ni-Ru&gt;" in head_html
    assert "&amp;" in head_html
    assert "国科低碳视界" in head_html
    assert "2026.12" in head_html

    sub_html = ecr.build_sub_cover_html(
        account_name="research_subscription",
        category_label="多尺度模拟",
        heading_text="相场法 <枝晶> 演进",
        sub_text="固液界面 & 扩散场耦合",
        source_tag="TOPIC: MULTISCALE_SIMULATION",
        out_path=tmp_path / "cover_sub_chenghue_s3_multiscale_20261212.png",
    )
    sub_without_xmlns = sub_html.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in sub_without_xmlns
    assert "https://" not in sub_without_xmlns
    assert ">03<" in sub_html
    assert "成核生长" in sub_html


def test_make_covers_render_exact_dimensions(tmp_path: Path):
    if ecr.sync_playwright is None:
        pytest.skip("Playwright not installed in test environment")

    try:
        g_head = ecr.render_editorial_head_cover(
            out_path=tmp_path / "cover_head_guoke_demo_20261212_v2.png",
            account_name="guoke_lowcarbon",
            journal_tag="Nature Communications (2024) | 10.1038/s41467-024-46553-9",
            headline_line1="工业级高电流密度析氢催化剂协同突破",
            headline_line2="缺陷碳桥联 Ni 单原子与 Ru 纳米颗粒实现 1000 mA/cm²",
            meta_line="清华大学 & 中科大团队",
        )
    except Exception as exc:
        pytest.skip(f"Headless browser executable unavailable in CI: {exc}")

    c_head = ecr.render_editorial_head_cover(
        out_path=tmp_path / "cover_head_chenghue_demo_20261212_v2.png",
        account_name="research_subscription",
        journal_tag="Nature Communications (2024) | 10.1038/s41467-024-47101-1",
        headline_line1="纯液态金属晶体生长动力学新统一模型",
        headline_line2="固-液界面两步耦合机制终结深过冷生长速率争议",
        meta_line="英国布鲁奈尔大学 Hua Men 团队",
    )
    g_sub = ecr.render_editorial_sub_cover(
        out_path=tmp_path / "cover_sub_guoke_s2_industrial_rd_20261212.png",
        account_name="guoke_lowcarbon",
        category_label="科技要闻",
        heading_text="微反应器连续流动转化",
        sub_text="千吨级绿色甲醇电催化工业化路径",
        source_tag="TOPIC: INDUSTRIAL_RD",
    )
    c_sub = ecr.render_editorial_sub_cover(
        out_path=tmp_path / "cover_sub_chenghue_s4_multiscale_20261212.png",
        account_name="research_subscription",
        category_label="多尺度模拟",
        heading_text="相场法模拟枝晶生长",
        sub_text="耦合热力学自由能与扩散场演进",
        source_tag="TOPIC: MULTISCALE_SIMULATION",
    )

    for head_path in (g_head, c_head):
        assert head_path.is_file()
        with Image.open(head_path) as im:
            assert im.size == (900, 383)
            # Warm archival paper background check
            r, g, b = im.convert("RGB").getpixel((20, 300))
            assert r > 220 and g > 220 and b > 210

    for sub_path in (g_sub, c_sub):
        assert sub_path.is_file()
        with Image.open(sub_path) as im:
            assert im.size == (500, 500)
            r, g, b = im.convert("RGB").getpixel((20, 200))
            assert r > 220 and g > 220 and b > 210


def test_make_covers_fallback_to_pillow_on_playwright_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated headless launch failure")

    monkeypatch.setattr(lt, "render_editorial_head_cover", _boom)
    monkeypatch.setattr(lt, "render_editorial_sub_cover", _boom)

    head_out = lt.make_head_cover(
        out_path=tmp_path / "fallback_head.png",
        account_name="guoke_lowcarbon",
        journal_tag="Nature Comm. 2024",
        headline_line1="测试回退主标题",
        headline_line2="测试回退副标题",
        meta_line="测试机构",
    )
    sub_out = lt.make_sub_cover(
        out_path=tmp_path / "fallback_sub.png",
        account_name="research_subscription",
        category_label="前沿专栏",
        heading_text="测试次条标题",
        sub_text="测试次条副标题",
        source_tag="TOPIC: TEST",
    )
    assert head_out.is_file()
    assert sub_out.is_file()
    with Image.open(head_out) as im:
        assert im.size == (900, 383)
    with Image.open(sub_out) as im:
        assert im.size == (500, 500)
