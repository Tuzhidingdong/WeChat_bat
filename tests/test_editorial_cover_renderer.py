from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw
import pytest

from scripts import editorial_cover_renderer as ecr
from scripts import literature_typesetter as lt


def _make_sample_figure_png(path: Path) -> Path:
    im = Image.new("RGB", (640, 480), "#FFFFFF")
    draw = ImageDraw.Draw(im)
    draw.rectangle([(30, 30), (610, 450)], outline="#1E293B", width=3)
    draw.line([(70, 400), (570, 400)], fill="#0F172A", width=3)
    draw.line([(70, 400), (70, 70)], fill="#0F172A", width=3)
    pts = [(90, 360), (190, 260), (290, 290), (410, 140), (540, 110)]
    draw.line(pts, fill="#DC2626", width=5)
    for x, y in pts:
        draw.ellipse([(x - 7, y - 7), (x + 7, y + 7)], fill="#2563EB")
    im.save(path, "PNG")
    return path


def test_split_article_title_for_cover():
    badge, main, sub = ecr.split_article_title_for_cover(
        "康奈尔大学团队最新发表于Nano Letters：氮化钛/蓝宝石界面的三维位错网络重构与原子尺度相互作用机制",
        is_head=True,
    )
    assert badge == ""
    assert "氮化钛/蓝宝石界面的三维位错网络重构" in main
    assert "康奈尔大学团队最新发表于Nano Letters" in sub

    badge2, main2, sub2 = ecr.split_article_title_for_cover(
        "【前沿视野】球差电镜低剂量iDPC成像：分子筛孔道位点识别的参数联调与假阳性排除",
        is_head=False,
    )
    assert badge2 == "前沿视野"
    assert main2 == "球差电镜低剂量iDPC成像"
    assert "分子筛孔道位点识别" in sub2

    badge3, main3, sub3 = ecr.split_article_title_for_cover(
        "被质疑“束流伪影”的夜晚：液体池电镜回信如何把怀疑变成证据",
        is_head=False,
    )
    assert badge3 == ""
    assert main3 == "被质疑“束流伪影”的夜晚"
    assert "液体池电镜回信" in sub3


def test_html_builders_are_offline_and_escaped(tmp_path: Path):
    fig_path = _make_sample_figure_png(tmp_path / "fig1.png")

    head_html = ecr.build_head_cover_html(
        account_name="guoke_lowcarbon",
        journal_tag="Nature Comm. <2026> & Review",
        headline_line1="高电流密度 <Ni-Ru> 协同催化",
        headline_line2="实现 1000 mA/cm² & 稳定运行",
        meta_line="清华 & 中科大团队",
        out_path=tmp_path / "cover_head_guoke_test_20261214_v3_abc123.png",
        hero_figure_path=fig_path,
    )
    assert "http://" not in head_html
    assert "https://" not in head_html
    assert "data:image/png;base64," in head_html
    assert "&lt;Ni-Ru&gt;" in head_html
    assert "&amp;" in head_html
    assert "国科低碳视界" in head_html
    assert "ORIGINAL FIGURE" in head_html

    head_fallback_html = ecr.build_head_cover_html(
        account_name="research_subscription",
        journal_tag="Nano Letters (2026)",
        headline_line1="氮化钛/蓝宝石界面三维位错网络重构",
        headline_line2="康奈尔大学团队最新成果",
        meta_line="Cornell University",
        out_path=tmp_path / "cover_head_chenghue_test_20261214_v3_abc123.png",
        hero_figure_path=None,
    )
    assert "http://" not in head_fallback_html
    assert "https://" not in head_fallback_html
    assert "<svg" in head_fallback_html
    assert "成核生长" in head_fallback_html

    sub_html = ecr.build_sub_cover_html(
        account_name="research_subscription",
        category_label="前沿视野",
        heading_text="相场法 <枝晶> 演进",
        sub_text="固液界面 & 扩散场耦合",
        source_tag="MULTISCALE_SIMULATION",
        out_path=tmp_path / "cover_sub_chenghue_s3_multiscale_20261214_v3_abc123.png",
    )
    assert "http://" not in sub_html
    assert "https://" not in sub_html
    assert ">03<" in sub_html
    assert "成核生长" in sub_html
    assert "&lt;枝晶&gt;" in sub_html


def test_static_brand_covers_exist_and_render_without_playwright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Even if Playwright is unavailable, static zero-text brand covers must succeed immediately.
    monkeypatch.setattr(ecr, "sync_playwright", None)

    for acc in ("research_subscription", "guoke_lowcarbon"):
        head_src = ecr.get_static_brand_cover_path(acc, is_head=True)
        sub_src = ecr.get_static_brand_cover_path(acc, is_head=False)
        assert head_src.is_file(), f"Missing static head cover: {head_src}"
        assert sub_src.is_file(), f"Missing static sub cover: {sub_src}"

        head_out = ecr.render_editorial_head_cover(
            out_path=tmp_path / f"brand_cover_{acc}_head_v4.png",
            account_name=acc,
            journal_tag="Nature Communications (2026)",
            headline_line1="ignored for static zero-text cover",
            headline_line2="",
            meta_line="",
        )
        sub_out = ecr.render_editorial_sub_cover(
            out_path=tmp_path / f"brand_cover_{acc}_sub_v4.png",
            account_name=acc,
            category_label="前沿视野",
            heading_text="ignored",
            sub_text="ignored",
            source_tag="FRONTIER",
        )
        with Image.open(head_out) as im:
            assert im.size == (900, 383)
        with Image.open(sub_out) as im:
            assert im.size == (500, 500)


def test_make_covers_render_exact_dimensions_with_real_figure(tmp_path: Path):
    if ecr.sync_playwright is None:
        pytest.skip("Playwright not installed in test environment")

    fig_path = _make_sample_figure_png(tmp_path / "paper_fig1.png")

    g_head = ecr.render_editorial_head_cover(
        out_path=tmp_path / "cover_head_guoke_demo_20261214_v4.png",
        account_name="guoke_lowcarbon",
        journal_tag="Nature Communications (2026) · 10.1038/s41467-026-00001-1",
        headline_line1="非均相氧中间体耦合机制实现长期海水电解",
        headline_line2="韩晓鹏团队最新自然·通讯",
        meta_line="天津大学韩晓鹏团队",
        hero_figure_path=fig_path,
    )
    c_head = ecr.render_editorial_head_cover(
        out_path=tmp_path / "cover_head_chenghue_demo_20261214_v4.png",
        account_name="research_subscription",
        journal_tag="Nano Letters (2026) · 10.1021/acs.nanolett.6b00001",
        headline_line1="氮化钛/蓝宝石界面的三维位错网络重构与原子尺度相互作用",
        headline_line2="康奈尔大学团队最新发表于Nano Letters",
        meta_line="Cornell University 团队",
        hero_figure_path=fig_path,
    )
    g_sub = ecr.render_editorial_sub_cover(
        out_path=tmp_path / "cover_sub_guoke_s2_industrial_rd_20261214_v4.png",
        account_name="guoke_lowcarbon",
        category_label="青年成长",
        heading_text="从「跟跑」到「领跑」",
        sub_text="青年学者的独立方向觉醒",
        source_tag="ACADEMIC_GROWTH",
    )
    c_sub = ecr.render_editorial_sub_cover(
        out_path=tmp_path / "cover_sub_chenghue_s3_microscopy_20261214_v4.png",
        account_name="research_subscription",
        category_label="前沿视野",
        heading_text="球差电镜低剂量iDPC成像",
        sub_text="分子筛孔道位点识别的参数联调与假阳性排除",
        source_tag="FRONTIER_VIEW",
    )

    for head_path in (g_head, c_head):
        assert head_path.is_file()
        with Image.open(head_path) as im:
            assert im.size == (900, 383)

    for sub_path in (g_sub, c_sub):
        assert sub_path.is_file()
        with Image.open(sub_path) as im:
            assert im.size == (500, 500)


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
        journal_tag="Nature Comm. 2026",
        headline_line1="测试回退主标题",
        headline_line2="测试回退副标题",
        meta_line="测试机构",
        hero_figure_path=None,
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
