from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from scripts.artificial_pdf import (
    get_artificial_pdf_dir,
    record_seen_artificial_pdf,
    resolve_artificial_pdf_paper,
)


def _make_pdf(path: Path, text: str, *, title: str = "", author: str = "") -> None:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    # Pad text slightly so file size comfortably exceeds _MIN_PDF_BYTES
    body = text + "\n" + ("Supplemental scientific manuscript body text. " * 40)
    page.insert_text((72, 72), body)
    doc.set_metadata({"title": title, "author": author})
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


def test_account_folder_mapping(tmp_path: Path):
    assert get_artificial_pdf_dir("research_subscription", root_dir=tmp_path) == tmp_path / "chenghe"
    assert get_artificial_pdf_dir("guoke_lowcarbon", root_dir=tmp_path) == tmp_path / "guoke"
    assert get_artificial_pdf_dir("unknown_account", root_dir=tmp_path) is None


def test_missing_or_empty_folder_returns_none(tmp_path: Path):
    assert resolve_artificial_pdf_paper("research_subscription", root_dir=tmp_path) is None
    (tmp_path / "chenghe").mkdir()
    assert resolve_artificial_pdf_paper("research_subscription", root_dir=tmp_path) is None


def test_picks_newest_skips_seen_and_preserves_originals(tmp_path: Path):
    root = tmp_path / "Artificial_PDF"
    seen = tmp_path / "seen.json"
    cache = tmp_path / "cache"
    older = root / "chenghe" / "older_paper.pdf"
    newer = root / "chenghe" / "newer_paper.pdf"

    _make_pdf(older, "Older Paper\nDOI: 10.1038/s41467-026-00001-1", title="Older Catalyst Study")
    _make_pdf(newer, "Newer Paper\nDOI: 10.1038/s41467-026-00002-2", title="Newer Nucleation Study")
    now = time.time()
    os.utime(older, (now + 10, now + 10))
    os.utime(newer, (now + 200, now + 200))

    # First pick -> newer
    picked = resolve_artificial_pdf_paper(
        "research_subscription", root_dir=root, seen_path=seen, cache_dir=cache
    )
    assert picked is not None
    doi, pdir, meta = picked
    assert doi == "10.1038/s41467-026-00002-2"
    assert meta["download_channel"] == "artificial_pdf"
    assert meta["artificial_pdf_filename"] == "newer_paper.pdf"
    assert (pdir / "paper.pdf").is_file()
    assert json.loads((pdir / "meta.json").read_text(encoding="utf-8"))["doi"] == doi
    assert newer.is_file()  # Original never moved/deleted

    # Without recording as seen (e.g., failed run), it is still picked again
    picked_again = resolve_artificial_pdf_paper(
        "research_subscription", root_dir=root, seen_path=seen, cache_dir=cache
    )
    assert picked_again is not None and picked_again[0] == doi

    # Record as seen (draft saved) -> next run picks older
    record_seen_artificial_pdf(
        "research_subscription",
        sha256=meta["artificial_pdf_sha256"],
        doi=doi,
        filename=meta["artificial_pdf_filename"],
        appmsgid="100009999",
        seen_path=seen,
    )
    picked2 = resolve_artificial_pdf_paper(
        "research_subscription", root_dir=root, seen_path=seen, cache_dir=cache
    )
    assert picked2 is not None
    assert picked2[0] == "10.1038/s41467-026-00001-1"

    # Rename already-sent newer file -> SHA256 still skips it
    renamed = root / "chenghe" / "renamed_copy.pdf"
    newer.rename(renamed)
    os.utime(renamed, (now + 500, now + 500))
    record_seen_artificial_pdf(
        "research_subscription",
        sha256=picked2[2]["artificial_pdf_sha256"],
        doi=picked2[0],
        filename="older_paper.pdf",
        appmsgid="100010000",
        seen_path=seen,
    )
    assert resolve_artificial_pdf_paper(
        "research_subscription", root_dir=root, seen_path=seen, cache_dir=cache
    ) is None


def test_skips_excluded_doi_and_corrupt_pdf_and_handles_fetcher_failure(tmp_path: Path):
    root = tmp_path / "Artificial_PDF"
    seen = tmp_path / "seen.json"
    cache = tmp_path / "cache"

    bad = root / "guoke" / "corrupt.pdf"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"not a pdf" * 300)

    already_in_ledger = root / "guoke" / "already.pdf"
    _make_pdf(already_in_ledger, "DOI: 10.1126/science.abc1234", title="Already Published")

    fresh_no_doi = root / "guoke" / "Solid_State_Electrolyte_Review.pdf"
    _make_pdf(fresh_no_doi, "A preprint manuscript with no DOI yet.", title="Solid State Electrolyte Review")

    now = time.time()
    os.utime(fresh_no_doi, (now + 10, now + 10))
    os.utime(already_in_ledger, (now + 100, now + 100))
    os.utime(bad, (now + 200, now + 200))

    def _boom(_doi: str):
        raise RuntimeError("network offline")

    picked = resolve_artificial_pdf_paper(
        "guoke_lowcarbon",
        excluded_dois={"10.1126/science.abc1234"},
        metadata_fetcher=_boom,
        root_dir=root,
        seen_path=seen,
        cache_dir=cache,
    )
    assert picked is not None
    doi, _, meta = picked
    assert doi.startswith("local/artificial-")
    assert meta["title"] == "Solid State Electrolyte Review"
