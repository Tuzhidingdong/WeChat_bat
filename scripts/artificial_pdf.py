"""Priority local PDF intake for Slot 1 literature reading.

Allows the operator to drop PDFs into account-specific folders under ``Artificial_PDF/``:
  - ``Artificial_PDF/chenghe`` -> ``research_subscription`` (成核生长)
  - ``Artificial_PDF/guoke``   -> ``guoke_lowcarbon`` (国科低碳视界)

Selection semantics (strictly non-destructive and fail-open):
  - Scans only top-level ``*.pdf`` files in the account's folder.
  - Sorts newest-dropped-first using ``max(st_mtime, st_ctime)`` (on Windows, copying a
    file preserves original ``st_mtime`` while updating ``st_ctime`` to the drop time).
  - Skips invalid/corrupted PDFs and any PDF whose SHA256 or extracted DOI is already in
    ``data/runtime/artificial_pdf_seen.json`` or ``excluded_dois`` (ledger + reservations).
  - Never moves or deletes the operator's original PDF; copies it into
    ``data/literature_cache/<doi_slug>/paper.pdf`` and writes ``meta.json`` / ``metadata.json``.
  - Records the PDF in ``artificial_pdf_seen.json`` ONLY after the draft is actually saved
    (``record_seen_artificial_pdf``), so failed runs never burn an unpublished PDF.
  - Returns ``None`` when the folder is missing, empty, or all PDFs were already published,
    so ``resolve_stage1_paper`` falls back seamlessly to the normal automated harvester.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from .common import ROOT
except ImportError:
    from common import ROOT

DEFAULT_ARTIFICIAL_PDF_ROOT = ROOT / "Artificial_PDF"
DEFAULT_SEEN_PATH = ROOT / "data" / "runtime" / "artificial_pdf_seen.json"
DEFAULT_CACHE_DIR = ROOT / "data" / "literature_cache"

ARTIFICIAL_PDF_SUBDIRS: dict[str, str] = {
    "research_subscription": "chenghe",
    "guoke_lowcarbon": "guoke",
}

_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
_MIN_PDF_BYTES = 128


def get_artificial_pdf_dir(
    account_name: str,
    *,
    root_dir: Path = DEFAULT_ARTIFICIAL_PDF_ROOT,
) -> Path | None:
    """Return the drop-in folder for an account, or None if unrecognized."""
    key = (account_name or "").strip().lower()
    subdir = ARTIFICIAL_PDF_SUBDIRS.get(key)
    if not subdir:
        if "guoke" in key:
            subdir = "guoke"
        elif "research" in key or "chenghe" in key:
            subdir = "chenghe"
    if not subdir:
        return None
    return Path(root_dir) / subdir


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_doi(raw: str) -> str:
    d = (raw or "").strip()
    d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d, flags=re.IGNORECASE).strip()
    d = d.rstrip(".,;:)]}'\"")
    return d


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", text.strip()).strip("_")


def _extract_pdf_signals(pdf_path: Path) -> tuple[bool, str, str, list[str]]:
    """Validate a PDF file and best-effort extract (ok, doi, title, authors)."""
    try:
        st = pdf_path.stat()
        if st.st_size < _MIN_PDF_BYTES:
            print(f"  [ArtificialPDF] Skipping unreadable/invalid PDF: {pdf_path.name} (size={st.st_size} < {_MIN_PDF_BYTES})")
            return False, "", "", []
        with pdf_path.open("rb") as f:
            header = f.read(5)
            if header != b"%PDF-":
                print(f"  [ArtificialPDF] Skipping unreadable/invalid PDF: {pdf_path.name} (invalid PDF header)")
                return False, "", "", []
    except OSError as exc:
        print(f"  [ArtificialPDF] Skipping unreadable/invalid PDF: {pdf_path.name} (OSError: {exc})")
        return False, "", "", []

    doi = ""
    title = ""
    authors: list[str] = []

    fitz_mod = None
    try:
        import pymupdf as fitz_mod  # type: ignore[no-redef]
    except ImportError:
        try:
            import fitz as fitz_mod  # type: ignore[no-redef]
        except ImportError:
            fitz_mod = None

    if fitz_mod is not None:
        doc = None
        try:
            doc = fitz_mod.open(str(pdf_path))
            page_count = len(doc)
        except Exception as exc:
            print(f"  [ArtificialPDF] Skipping unreadable/invalid PDF: {pdf_path.name} (open failed: {exc})")
            return False, "", "", []
        try:
            if page_count == 0:
                print(f"  [ArtificialPDF] Skipping unreadable/invalid PDF: {pdf_path.name} (0 pages)")
                return False, "", "", []
            try:
                meta = doc.metadata or {}
                meta_title = str(meta.get("title") or "").strip()
                if len(meta_title) >= 8 and not meta_title.lower().endswith(".pdf"):
                    title = meta_title
                meta_author = str(meta.get("author") or "").strip()
                if meta_author:
                    authors = [a.strip() for a in re.split(r"[;,]", meta_author) if a.strip()][:8]
                for field in (meta.get("doi"), meta.get("subject"), meta.get("keywords"), meta.get("title")):
                    if field and not doi:
                        m = _DOI_RE.search(str(field))
                        if m:
                            doi = _normalize_doi(m.group(1))
                if not doi:
                    for page_idx in range(min(3, page_count)):
                        text = doc[page_idx].get_text("text") or ""
                        m = _DOI_RE.search(text)
                        if m:
                            doi = _normalize_doi(m.group(1))
                            break
                if not title:
                    first_lines = [
                        ln.strip()
                        for ln in (doc[0].get_text("text") or "").splitlines()
                        if 15 <= len(ln.strip()) <= 220 and not ln.strip().lower().startswith(("http", "doi:", "www."))
                    ]
                    if first_lines:
                        title = first_lines[0]
            except Exception as exc:
                # Valid PDF with >=1 page; do not reject just because metadata/text extraction quirked.
                print(f"  [ArtificialPDF] Metadata/text extraction warning for {pdf_path.name}: {exc}")
        finally:
            if doc is not None:
                try:
                    doc.close()
                except Exception:
                    pass

    if not doi:
        m = _DOI_RE.search(pdf_path.stem.replace("_", "/"))
        if m:
            doi = _normalize_doi(m.group(1))
    if not title:
        title = re.sub(r"[_\-]+", " ", pdf_path.stem).strip() or pdf_path.name

    return True, doi, title, authors


def load_seen_artificial_pdfs(seen_path: Path = DEFAULT_SEEN_PATH) -> tuple[set[str], set[str]]:
    """Return (seen_sha256_set, seen_doi_lower_set) from runtime state."""
    if not seen_path.is_file():
        return set(), set()
    try:
        data = json.loads(seen_path.read_text(encoding="utf-8"))
    except Exception:
        return set(), set()
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, list):
        return set(), set()
    shas: set[str] = set()
    dois: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        s = str(rec.get("sha256") or "").strip().lower()
        if s:
            shas.add(s)
        d = _normalize_doi(str(rec.get("doi") or "")).lower()
        if d:
            dois.add(d)
    return shas, dois


def record_seen_artificial_pdf(
    account_name: str,
    *,
    sha256: str,
    doi: str = "",
    filename: str = "",
    appmsgid: str | int | None = None,
    seen_path: Path = DEFAULT_SEEN_PATH,
) -> None:
    """Persist a successfully drafted Artificial PDF so future runs skip it."""
    norm_sha = (sha256 or "").strip().lower()
    norm_doi = _normalize_doi(doi)
    if not norm_sha and not norm_doi:
        return
    try:
        data: dict[str, Any] = {"records": []}
        if seen_path.is_file():
            try:
                loaded = json.loads(seen_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("records"), list):
                    data = loaded
            except Exception:
                pass
        records: list[dict[str, Any]] = data["records"]
        for rec in records:
            if isinstance(rec, dict) and norm_sha and str(rec.get("sha256") or "").lower() == norm_sha:
                if appmsgid is not None:
                    rec["appmsgid"] = str(appmsgid)
                if norm_doi and not rec.get("doi"):
                    rec["doi"] = norm_doi
                break
        else:
            records.append({
                "sha256": norm_sha,
                "doi": norm_doi,
                "filename": filename,
                "account": account_name,
                "appmsgid": str(appmsgid) if appmsgid is not None else "",
                "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        seen_path.parent.mkdir(parents=True, exist_ok=True)
        seen_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def resolve_artificial_pdf_paper(
    account_name: str,
    *,
    excluded_dois: set[str] | None = None,
    metadata_fetcher: Callable[[str], dict[str, Any]] | None = None,
    root_dir: Path = DEFAULT_ARTIFICIAL_PDF_ROOT,
    seen_path: Path = DEFAULT_SEEN_PATH,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[str, Path, dict[str, Any]] | None:
    """Pick the newest unpublished PDF from ``Artificial_PDF/<account_subdir>``.

    Returns ``(doi, paper_dir, meta)`` matching ``resolve_stage1_paper``, or ``None`` if
    no eligible PDF is available.
    """
    folder = get_artificial_pdf_dir(account_name, root_dir=root_dir)
    if folder is None or not folder.is_dir():
        return None

    pdf_files: list[tuple[tuple[float, float, str], Path]] = []
    try:
        for entry in folder.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".pdf":
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            drop_ts = max(float(st.st_mtime), float(st.st_ctime))
            pdf_files.append(((drop_ts, float(st.st_mtime), entry.name.lower()), entry))
    except OSError:
        return None

    if not pdf_files:
        return None

    pdf_files.sort(key=lambda pair: pair[0], reverse=True)
    seen_shas, seen_dois = load_seen_artificial_pdfs(seen_path)
    norm_excluded = {_normalize_doi(str(d)).lower() for d in (excluded_dois or set()) if str(d).strip()}
    norm_excluded |= {str(d).strip().lower() for d in (excluded_dois or set()) if str(d).strip()}
    norm_excluded |= seen_dois

    skipped_seen = 0
    skipped_invalid = 0
    for _, pdf_file in pdf_files:
        try:
            pdf_sha = _compute_sha256(pdf_file)
        except OSError:
            skipped_invalid += 1
            continue
        if pdf_sha in seen_shas:
            skipped_seen += 1
            continue

        ok, extracted_doi, fallback_title, fallback_authors = _extract_pdf_signals(pdf_file)
        if not ok:
            skipped_invalid += 1
            continue

        doi = extracted_doi or f"local/artificial-{pdf_sha[:12]}"
        doi_lower = doi.lower()
        doi_slug = _safe_slug(doi)
        if doi_lower in norm_excluded or doi_slug.lower() in norm_excluded:
            skipped_seen += 1
            continue

        fetched_meta: dict[str, Any] = {}
        if extracted_doi and metadata_fetcher is not None:
            try:
                res = metadata_fetcher(extracted_doi)
                if isinstance(res, dict):
                    fetched_meta = res
            except Exception as exc:
                print(f"  [ArtificialPDF] DOI metadata lookup failed for {extracted_doi} (continuing with PDF metadata): {exc}")

        final_doi = _normalize_doi(str(fetched_meta.get("doi") or "")) or doi
        final_slug = _safe_slug(final_doi)
        if final_doi.lower() in norm_excluded or final_slug.lower() in norm_excluded:
            skipped_seen += 1
            continue

        today_str = datetime.now().strftime("%Y-%m-%d")
        paper_dir = Path(cache_dir) / final_slug
        paper_dir.mkdir(parents=True, exist_ok=True)
        staged_pdf = paper_dir / "paper.pdf"
        shutil.copy2(pdf_file, staged_pdf)

        meta: dict[str, Any] = {
            "account": account_name,
            "doi": final_doi,
            "doi_slug": final_slug,
            "url": f"https://doi.org/{final_doi}" if final_doi.startswith("10.") else "",
            "download_channel": "artificial_pdf",
            "artificial_pdf_path": str(pdf_file.resolve()),
            "artificial_pdf_sha256": pdf_sha,
            "artificial_pdf_filename": pdf_file.name,
            "pdf_path": str(staged_pdf),
            "folder": str(paper_dir),
            "title": str(fetched_meta.get("title") or fallback_title or pdf_file.stem).strip(),
            "journal": str(fetched_meta.get("journal") or "Local PDF (Manual Priority)").strip(),
            "publication_date": str(fetched_meta.get("publication_date") or today_str),
            "year": int(fetched_meta.get("year") or datetime.now().year),
            "cited_by_count": int(fetched_meta.get("cited_by_count") or 0),
            "query_used": f"artificial_pdf:{folder.name}",
            "authors": fetched_meta.get("authors") or fallback_authors or ["Research Team"],
            "institutions": fetched_meta.get("institutions") or ["Manual Selection"],
        }
        (paper_dir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        (paper_dir / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"  [ArtificialPDF] Selected priority PDF for {account_name} "
            f"(from {folder}): {pdf_file.name} | DOI={final_doi} "
            f"(scanned={len(pdf_files)}, skipped_seen={skipped_seen}, skipped_invalid={skipped_invalid})"
        )
        return final_doi, paper_dir, meta

    print(
        f"  [ArtificialPDF] {folder} has no unpublished valid PDF "
        f"(scanned={len(pdf_files)}, skipped_seen={skipped_seen}, skipped_invalid={skipped_invalid}); "
        f"falling back to automated literature harvester."
    )
    return None
