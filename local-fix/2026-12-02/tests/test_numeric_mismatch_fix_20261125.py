from pathlib import Path
from unittest.mock import patch

import fitz

from scripts.pdf_vision_fallback import (
    locate_and_render_pdf_region,
    recover_subchunk_via_pdf_vision,
)
from scripts.translation_validator import validate_translation_chunk


def test_spaced_chemical_formula_symmetry_and_negative_cases():
    # 1. H2 O <-> H2O and Na2 SO4 <-> Na2SO4 equivalence (symmetric)
    src = "In 2 M Na2 SO4 and pure H2 O, [Zn(H2 O)4.34(SO4)0.23] formed."
    zh = "在 2 M Na2SO4 和纯 H2O 中形成了 [Zn(H2O)4.34(SO4)0.23]。"
    assert validate_translation_chunk(src, zh).is_valid
    # Swap direction (H2O in source, H2 O in translation)
    src_swapped = "In 2 M Na2SO4 and pure H2O, [Zn(H2O)4.34(SO4)0.23] formed."
    zh_swapped = "在 2 M Na2 SO4 和纯 H2 O 中形成了 [Zn(H2 O)4.34(SO4)0.23]。"
    assert validate_translation_chunk(src_swapped, zh_swapped).is_valid

    # 2. Stoichiometry mismatch must still fail
    bad_stoich = "在 2 M Na2SO4 和纯 H2O2 中形成了 [Zn(H2O)4.34(SO4)0.23]。"
    res_stoich = validate_translation_chunk(src, bad_stoich)
    assert not res_stoich.is_valid
    assert res_stoich.reason_code == "NUMERIC_MISMATCH"

    # 3. Different element composition must still fail
    bad_elem = "在 2 M K2SO4 和纯 H2O 中形成了 [Zn(H2O)4.34(SO4)0.23]。"
    res_elem = validate_translation_chunk(src, bad_elem)
    assert not res_elem.is_valid

    # 4. Scientific notation, negative sign, range, percentage, and units remain strict
    sci_src = "Barrier dropped from 23.6 to 17.8 kJ mol-1 across -10°C to 60°C (99.6%, -2.30 × 10^-2 eV)."
    sci_zh_ok = "能垒在 -10°C 至 60°C 间从 23.6 降至 17.8 kJ mol-1（99.6%，-2.30 × 10^-2 eV）。"
    assert validate_translation_chunk(sci_src, sci_zh_ok).is_valid

    sci_zh_bad = "能垒在 10°C 至 60°C 间从 23.6 降至 17.8 kJ mol-1（99.6%，-2.30 × 10^-2 eV）。"
    assert not validate_translation_chunk(sci_src, sci_zh_bad).is_valid

    # 5. Normal word spaces must not be merged or corrupted
    prose_src = "Using a CO2 laser for 24 h in 2 M ZnCl2 (Fig. 2 A)."
    prose_zh = "在 2 M ZnCl2 中使用 CO2 激光器处理 24 h（图 2 A）。"
    assert validate_translation_chunk(prose_src, prose_zh).is_valid


def _make_multipage_pdf(pdf_path: Path, pages_text: list[str]) -> None:
    doc = fitz.open()
    for text in pages_text:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 80), text, fontsize=11)
    doc.save(str(pdf_path))
    doc.close()


def test_locate_and_render_single_vs_multipage_and_fail_closed(tmp_path: Path):
    pdf_path = tmp_path / "sample.pdf"
    _make_multipage_pdf(
        pdf_path,
        [
            "Unrelated introduction page with different experiments and temperatures.",
            "First target paragraph on page two about Zn2+ solvation shell reconstruction.\nSecond anchor line on page two.",
            "Continuation on page three about Eigen-Tamm ion-association model and CIPs.\nFinal anchor line on page three.",
            "Page four continuation discussing Raman peak shift and long-term cycling stability.",
            "Unrelated appendix page five with references and acknowledgements.",
        ],
    )

    # Single-page subchunk stays single-page
    single_reg = locate_and_render_pdf_region(
        pdf_path=pdf_path,
        sub_text="First target paragraph on page two about Zn2+ solvation shell reconstruction.\nSecond anchor line on page two.",
        out_dir=tmp_path / "single",
        sub_id="sub_single",
    )
    assert single_reg["is_multipage"] is False
    assert single_reg["page_numbers"] == [2]
    assert len(single_reg["page_regions"]) == 1

    # Two-page subchunk renders pages [2, 3] in PDF order, excluding unrelated pages 1, 4, 5
    two_reg = locate_and_render_pdf_region(
        pdf_path=pdf_path,
        sub_text=(
            "First target paragraph on page two about Zn2+ solvation shell reconstruction.\n"
            "Second anchor line on page two.\n"
            "## --- Page 3 ---\n"
            "Continuation on page three about Eigen-Tamm ion-association model and CIPs.\n"
            "Final anchor line on page three."
        ),
        out_dir=tmp_path / "two",
        sub_id="sub_two",
    )
    assert two_reg["is_multipage"] is True
    assert two_reg["page_numbers"] == [2, 3]
    assert [Path(pr["full_png"]).exists() for pr in two_reg["page_regions"]] == [True, True]

    # Three-page subchunk renders pages [2, 3, 4] in order
    three_reg = locate_and_render_pdf_region(
        pdf_path=pdf_path,
        sub_text=(
            "First target paragraph on page two about Zn2+ solvation shell reconstruction.\n"
            "Continuation on page three about Eigen-Tamm ion-association model and CIPs.\n"
            "Page four continuation discussing Raman peak shift and long-term cycling stability."
        ),
        out_dir=tmp_path / "three",
        sub_id="sub_three",
    )
    assert three_reg["is_multipage"] is True
    assert three_reg["page_numbers"] == [2, 3, 4]

    # Missing anchors fail closed
    try:
        locate_and_render_pdf_region(
            pdf_path=pdf_path,
            sub_text="short\nline",
            out_dir=tmp_path / "missing",
            sub_id="sub_missing",
        )
        assert False, "Expected RuntimeError for missing clean anchors"
    except RuntimeError:
        pass


def test_recover_subchunk_via_pdf_vision_multipage_and_fail_closed(tmp_path: Path):
    pdf_path = tmp_path / "paper.pdf"
    _make_multipage_pdf(
        pdf_path,
        [
            "Alpha anchor line on page one with 4.34 water molecules in solvation shell.",
            "Beta anchor line on page two with 0.23 SO4 ions in the first solvation shell.",
        ],
    )
    sub_text = (
        "Alpha anchor line on page one with 4.34 water molecules in solvation shell.\n"
        "## --- Page 2 ---\n"
        "Beta anchor line on page two with 0.23 SO4 ions in the first solvation shell."
    )
    catalog = [
        {
            "providerID": "opencode-go",
            "id": "hy4-flash-free",
            "status": "active",
            "modalities": {"input": ["text", "image/png"], "output": ["text"]},
            "limit": {"context": 1048576, "output": 65536},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        }
    ]
    policy = {"paid_fallback_enabled": False, "roles": {"translator": {"allow_paid_fallback": False}}}
    invoked_pages: list[str] = []

    def fake_invoke(**kwargs):
        invoked_pages.append(Path(kwargs["png_path"]).name)
        if "_page_01" in Path(kwargs["png_path"]).name:
            text = (
                "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n"
                "Alpha anchor line on page one with 4.34 water molecules in solvation shell.\n"
                "<<<VISUAL_TRANSLATION_ZH>>>\n"
                "第一页上的 Alpha 锚点行，溶剂化壳层中有 4.34 个水分子。"
            )
        else:
            text = (
                "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n"
                "Beta anchor line on page two with 0.23 SO4 ions in the first solvation shell.\n"
                "<<<VISUAL_TRANSLATION_ZH>>>\n"
                "第二页上的 Beta 锚点行，第一溶剂化壳层中有 0.23 个 SO4 离子。"
            )
        return {
            "model_id": kwargs["model_id"],
            "qualified_model": f"opencode-go/{kwargs['model_id']}",
            "provider": "opencode-go",
            "elapsed_s": 1.5,
            "returncode": 0,
            "timeout_hit": False,
            "session_id": "ses_mp",
            "usage": {"input": 100, "output": 50},
            "errors": [],
            "assistant_text": text,
            "stderr_tail": "",
            "called_at": "2026-11-25T09:10:00Z",
        }

    out_dir = tmp_path / "diag"
    with patch("scripts.pdf_vision_fallback.invoke_vision_model", side_effect=fake_invoke):
        ev = recover_subchunk_via_pdf_vision(
            pdf_path=pdf_path,
            sub_id="sub_mp",
            sub_text=sub_text,
            out_dir=out_dir,
            models=catalog,
            policy=policy,
            project_root=tmp_path,
            registry_path=tmp_path / "reg.json",
        )

    assert ev is not None
    assert ev["page_numbers"] == [1, 2]
    assert len(invoked_pages) == 2
    assert "4.34" in ev["visual_translation_zh"] and "0.23" in ev["visual_translation_zh"]

    # Fail-closed when one page returns unreadable marker
    def fake_invoke_fail(**kwargs):
        return {
            "model_id": kwargs["model_id"],
            "qualified_model": f"opencode-go/{kwargs['model_id']}",
            "provider": "opencode-go",
            "elapsed_s": 1.0,
            "returncode": 0,
            "timeout_hit": False,
            "session_id": "ses_fail",
            "usage": {},
            "errors": [],
            "assistant_text": "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n[原文无法辨认/需核验]\n<<<VISUAL_TRANSLATION_ZH>>>\n[原文无法辨认/需核验]",
            "stderr_tail": "",
            "called_at": "2026-11-25T09:10:00Z",
        }

    with patch("scripts.pdf_vision_fallback.invoke_vision_model", side_effect=fake_invoke_fail):
        ev_fail = recover_subchunk_via_pdf_vision(
            pdf_path=pdf_path,
            sub_id="sub_mp_fail",
            sub_text=sub_text,
            out_dir=tmp_path / "diag_fail",
            models=catalog,
            policy=policy,
            project_root=tmp_path,
            registry_path=tmp_path / "reg2.json",
        )
    assert ev_fail is None


def test_locate_filters_incidental_header_pages_and_parses_short_markers(tmp_path: Path):
    from scripts.pdf_vision_fallback import locate_and_render_pdf_region, _parse_vision_sections

    pdf_path = tmp_path / "headers.pdf"
    header = "Advanced Functional Materials, 2026"
    _make_multipage_pdf(
        pdf_path,
        [
            f"{header}\nUnrelated introduction page one.",
            f"{header}\nUnrelated method page two.",
            f"{header}\nAnchor A unique to page three.\nAnchor B unique to page three.\nAnchor C unique to page three.\nAnchor D unique to page three.",
            f"{header}\nAnchor E unique to page four.\nAnchor F unique to page four.\nAnchor G unique to page four.",
            f"{header}\nUnrelated conclusion page five.",
        ],
    )
    reg = locate_and_render_pdf_region(
        pdf_path=pdf_path,
        sub_text=(
            f"{header}\n"
            "Anchor A unique to page three.\n"
            "Anchor B unique to page three.\n"
            "Anchor C unique to page three.\n"
            "Anchor D unique to page three.\n"
            "Anchor E unique to page four.\n"
            "Anchor F unique to page four.\n"
            "Anchor G unique to page four."
        ),
        out_dir=tmp_path / "out",
        sub_id="sub_hdr",
    )
    assert reg["page_numbers"] == [3, 4]

    src, zh = _parse_vision_sections(
        "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\nZnSO4 4.34 H2O\n<<<VISUAL_TRANSLATION_ZH>>\n硫酸锌 4.34 水分子"
    )
    assert src == "ZnSO4 4.34 H2O"
    assert zh == "硫酸锌 4.34 水分子"


def test_multipage_vision_falls_back_to_full_png_on_short_crop(tmp_path: Path):
    from unittest.mock import patch
    from scripts.pdf_vision_fallback import recover_subchunk_via_pdf_vision

    pdf_path = tmp_path / "paper_crop.pdf"
    _make_multipage_pdf(
        pdf_path,
        [
            "Alpha anchor line on page one with 4.34 water molecules in solvation shell.",
            "Beta anchor line on page two with 0.23 SO4 ions in the first solvation shell.",
        ],
    )
    sub_text = (
        "Alpha anchor line on page one with 4.34 water molecules in solvation shell.\n"
        "## --- Page 2 ---\n"
        "Beta anchor line on page two with 0.23 SO4 ions in the first solvation shell."
    )
    catalog = [
        {
            "providerID": "opencode-go",
            "id": "hy4-flash-free",
            "status": "active",
            "modalities": {"input": ["text", "image/png"], "output": ["text"]},
            "limit": {"context": 1048576, "output": 65536},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        }
    ]
    policy = {"paid_fallback_enabled": False, "roles": {"translator": {"allow_paid_fallback": False}}}
    calls: list[str] = []

    def fake_invoke(**kwargs):
        name = kwargs["png_path"].name
        calls.append(name)
        if "region_300dpi" in name:
            # Simulate truncated crop output
            txt = "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\nShort\n<<<VISUAL_TRANSLATION_ZH>>>\n短"
        elif "page_01" in name:
            txt = (
                "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\nAlpha anchor line on page one with 4.34 water molecules in solvation shell.\n"
                "<<<VISUAL_TRANSLATION_ZH>>>\n第一页溶剂化壳层中含有 4.34 个水分子。"
            )
        else:
            txt = (
                "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\nBeta anchor line on page two with 0.23 SO4 ions in the first solvation shell.\n"
                "<<<VISUAL_TRANSLATION_ZH>>>\n第二页第一溶剂化壳层中含有 0.23 个 SO4 离子。"
            )
        return {
            "model_id": kwargs["model_id"],
            "qualified_model": f"opencode-go/{kwargs['model_id']}",
            "provider": "opencode-go",
            "elapsed_s": 1.0,
            "returncode": 0,
            "timeout_hit": False,
            "session_id": "ses_full",
            "usage": {},
            "errors": [],
            "assistant_text": txt,
            "stderr_tail": "",
            "called_at": "2026-11-25T10:26:00Z",
        }

    with patch("scripts.pdf_vision_fallback.invoke_vision_model", side_effect=fake_invoke):
        ev = recover_subchunk_via_pdf_vision(
            pdf_path=pdf_path,
            sub_id="sub_crop_fb",
            sub_text=sub_text,
            out_dir=tmp_path / "diag_fb",
            models=catalog,
            policy=policy,
            project_root=tmp_path,
            registry_path=tmp_path / "reg_fb.json",
        )
    assert ev is not None
    assert all("250dpi.png" in p for p in ev["used_pngs"])
    assert any("250dpi.png" in c for c in calls)
