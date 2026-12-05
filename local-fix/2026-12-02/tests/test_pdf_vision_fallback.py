import json
from pathlib import Path
from unittest.mock import patch

from scripts.pdf_vision_fallback import (
    detect_pdf_extraction_corruption,
    recover_subchunk_via_pdf_vision,
    resolve_opencode_exe,
    select_vision_candidates,
)


def _sample_catalog():
    return [
        {
            "providerID": "opencode-go",
            "id": "beam-free",
            "status": "active",
            "modalities": {"input": ["text"], "output": ["text"]},
            "limit": {"context": 1048576, "output": 131072},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        },
        {
            "providerID": "opencode-go",
            "id": "iceman-contributor-free",
            "status": "active",
            "modalities": {"input": ["text"], "output": ["text"]},
            "limit": {"context": 262144, "output": 131072},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        },
        {
            "providerID": "opencode-go",
            "id": "hy4-flash-free",
            "status": "active",
            "modalities": {"input": ["text", "image/jpeg", "image/png"], "output": ["text"]},
            "limit": {"context": 1048576, "output": 65536},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        },
        {
            "providerID": "opencode-go",
            "id": "longcat-2.5-free",
            "status": "active",
            "modalities": {"input": ["text", "image"], "output": ["text"]},
            "limit": {"context": 1000000, "output": 262144},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        },
        {
            "providerID": "opencode-go",
            "id": "new-vision-free",
            "status": "active",
            "modalities": {"input": ["text", "image/png"], "output": ["text"]},
            "limit": {"context": 262144, "output": 65536},
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}},
        },
        {
            "providerID": "opencode-go",
            "id": "paid-vision-pro",
            "status": "active",
            "modalities": {"input": ["text", "image/png"], "output": ["text"]},
            "limit": {"context": 1000000, "output": 65536},
            "cost": {"text": {"input": {"price": 1.0, "cache": {"read": 0.1}}, "output": {"price": 3.0}}},
        },
    ]


def test_dynamic_vision_filtering_and_new_model(tmp_path: Path):
    reg_path = tmp_path / "vision_reg.json"
    policy = {
        "paid_fallback_enabled": False,
        "roles": {
            "translator": {
                "allow_paid_fallback": False,
                "min_context_tokens": 131072,
                "min_output_tokens": 16384,
            }
        },
    }
    cands = select_vision_candidates(
        models=_sample_catalog(), policy=policy, role="translator", registry_path=reg_path
    )
    ids = [c["model_id"] for c in cands]
    assert "opencode-go/hy4-flash-free" in ids
    assert "opencode-go/longcat-2.5-free" in ids
    assert "opencode-go/new-vision-free" in ids
    assert "opencode-go/beam-free" not in ids
    assert "opencode-go/iceman-contributor-free" not in ids
    assert "opencode-go/paid-vision-pro" not in ids


def test_corruption_detector_only_triggers_on_extraction_damage():
    clean = (
        "Reaction free energies were evaluated using the computational hydrogen-electrode model. "
        "Vibrational frequencies were calculated using a displacement of 0.015 A at 298 K."
    )
    is_bad, reasons = detect_pdf_extraction_corruption(clean, "反应自由能在 298 K 下计算，位移为 0.015 A。")
    assert not is_bad and reasons == []

    garbled = "R\ni\nf\ni\nl\nd\n14/\n3\nReaction free energies"
    is_bad2, reasons2 = detect_pdf_extraction_corruption(garbled, "[原文无法辨认/需核验]")
    assert is_bad2
    assert any("GARBLED_SHORT_LINE_RUN" in r for r in reasons2)
    assert "TRANSLATION_UNREADABLE_MARKER" in reasons2


def test_vision_fallback_stops_on_first_pass_and_rotates_on_fail(tmp_path: Path):
    reg_path = tmp_path / "vision_reg.json"
    out_dir = tmp_path / "diag"
    out_dir.mkdir()
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    png_path = out_dir / "sub_region.png"
    png_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    policy = {"paid_fallback_enabled": False, "roles": {"translator": {"allow_paid_fallback": False}}}
    calls = []

    def fake_invoke(**kwargs):
        calls.append(kwargs["model_id"])
        if len(calls) == 1:
            return {
                "model_id": kwargs["model_id"],
                "qualified_model": f"opencode-go/{kwargs['model_id']}",
                "provider": "opencode-go",
                "elapsed_s": 5.0,
                "returncode": 1,
                "timeout_hit": False,
                "session_id": "ses_1",
                "usage": {},
                "errors": ["503 service unavailable"],
                "assistant_text": "",
                "stderr_tail": "503",
                "called_at": "2026-11-19T08:00:00Z",
            }
        return {
            "model_id": kwargs["model_id"],
            "qualified_model": f"opencode-go/{kwargs['model_id']}",
            "provider": "opencode-go",
            "elapsed_s": 12.0,
            "returncode": 0,
            "timeout_hit": False,
            "session_id": "ses_2",
            "usage": {"input": 100, "output": 50},
            "errors": [],
            "assistant_text": (
                "<<<VISUAL_SOURCE_TRANSCRIPTION>>>\n"
                "Displacement was 0.015 Å at 298 K.\n"
                "<<<VISUAL_TRANSLATION_ZH>>>\n"
                "在 298 K 下的位移为 0.015 Å。"
            ),
            "stderr_tail": "",
            "called_at": "2026-11-19T08:00:12Z",
        }

    with (
        patch("scripts.pdf_vision_fallback.locate_and_render_pdf_region") as mock_loc,
        patch("scripts.pdf_vision_fallback.invoke_vision_model", side_effect=fake_invoke),
    ):
        mock_loc.return_value = {
            "pdf_path": str(pdf_path),
            "page_number": 13,
            "anchor_hits": 2,
            "bbox": [10.0, 20.0, 300.0, 400.0],
            "crop_png": str(png_path),
            "full_png": str(png_path),
            "primary_png": str(png_path),
            "dpi": 300,
        }
        ev = recover_subchunk_via_pdf_vision(
            pdf_path=pdf_path,
            sub_id="body_0008__sub_03",
            sub_text="R\ni\nf\ni\nl\nd\nDisplacement was 0.015 Å at 298 K.",
            out_dir=out_dir,
            models=_sample_catalog(),
            policy=policy,
            project_root=tmp_path,
            registry_path=reg_path,
        )

    assert ev is not None
    assert len(calls) == 2  # failed first candidate, succeeded second, stopped immediately
    assert ev["visual_source_transcription"] == "Displacement was 0.015 Å at 298 K."
    assert (out_dir / "body_0008__sub_03.vision_recovery.json").is_file()


def test_resolve_opencode_exe_avoids_cmd():
    exe = resolve_opencode_exe()
    assert not exe.lower().endswith(".cmd")
