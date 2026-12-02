"""translation_context.py
======================
Paper-level persistent translation context, terminology trust governance, and
immutable per-chunk pre-context snapshots for continuous-context translation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

CONTEXT_SCHEMA_VERSION = 1

TRUST_PROVISIONAL = "provisional"
TRUST_SOURCE_EXTRACTED = "source_extracted"
TRUST_VALIDATED = "validated"
TRUST_REVIEWER_APPROVED = "reviewer_approved"

TRUST_RANK = {
    TRUST_PROVISIONAL: 1,
    TRUST_SOURCE_EXTRACTED: 2,
    TRUST_VALIDATED: 3,
    TRUST_REVIEWER_APPROVED: 4,
}


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def context_file_path(translation_dir: Path) -> Path:
    return Path(translation_dir) / "translation_context.json"


def snapshots_dir_path(translation_dir: Path) -> Path:
    return Path(translation_dir) / "context_snapshots"


def compute_semantic_context_sha256(ctx: dict[str, Any]) -> str:
    """Hash stable semantic knowledge (meta, glossary, symbols, materials, facts)."""
    semantic = {
        "schema_version": ctx.get("schema_version", CONTEXT_SCHEMA_VERSION),
        "paper_meta": ctx.get("paper_meta", {}),
        "glossary": ctx.get("glossary", []),
        "symbols_and_units": ctx.get("symbols_and_units", []),
        "materials_and_conditions": ctx.get("materials_and_conditions", []),
        "key_facts": ctx.get("key_facts", []),
    }
    raw = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def compute_context_sha256(ctx: dict[str, Any]) -> str:
    """Hash complete transferable translation context excluding volatile session timestamps."""
    payload = {
        "schema_version": ctx.get("schema_version", CONTEXT_SCHEMA_VERSION),
        "paper_meta": ctx.get("paper_meta", {}),
        "glossary": ctx.get("glossary", []),
        "symbols_and_units": ctx.get("symbols_and_units", []),
        "materials_and_conditions": ctx.get("materials_and_conditions", []),
        "key_facts": ctx.get("key_facts", []),
        "rolling_summary": ctx.get("rolling_summary", []),
        "prev_chunk_tail": ctx.get("prev_chunk_tail", {}),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def _extract_section_outline(source_text: str, max_items: int = 24) -> list[str]:
    outline: list[str] = []
    seen: set[str] = set()
    for raw_line in (source_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--- Page "):
            continue
        is_heading = False
        cleaned = line
        if line.startswith("#"):
            cleaned = line.lstrip("#").strip()
            is_heading = bool(cleaned)
        elif re.match(
            r"^(?:Abstract|Introduction|Results(?:\s+and\s+discussion)?|Discussion|Methods|"
            r"Experimental(?:\s+Section|\s+Procedures)?|Conclusions?|Acknowledgements?|References)\b",
            line,
            re.IGNORECASE,
        ):
            is_heading = len(line) <= 100
        elif re.match(r"^\d+(?:\.\d+)?\s+[A-Z][A-Za-z0-9\s\-:,()]{3,80}$", line):
            is_heading = True
        if is_heading and cleaned not in seen:
            seen.add(cleaned)
            outline.append(cleaned[:140])
            if len(outline) >= max_items:
                break
    return outline


def _extract_abstract(source_text: str) -> str:
    text = (source_text or "").replace("\r\n", "\n")
    m = re.search(
        r"(?im)(?:^|\n)(?:#+\s*)?Abstract\s*\n+(.{80,2500}?)(?=\n(?:#+\s*|(?:Introduction|Results|Main|1\s+[A-Z])))",
        text,
        re.DOTALL,
    )
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()[:1800]
    return ""


def _extract_symbols_and_units(text: str, limit: int = 40) -> list[str]:
    patterns = [
        r"\b(?:mV|V|mA|A|cm−2|cm-2|cm\^-2|g−1|g-1|mAh|Wh|wt%|at%|mol%|K|°C|nm|μm|µm|mm|s|ms|min|h|Hz|kHz|MHz|GPa|MPa|kPa|bar|atm|eV|keV|meV|ppm|ppb|M|mM|μM)\b",
        r"\b[A-Z][a-z]?(?:\d*[A-Z][a-z]?\d*)+(?:[+-]\d*)?\b",
    ]
    found: list[str] = []
    seen: set[str] = set()
    for pat in patterns:
        for match in re.findall(pat, text or ""):
            tok = match.strip()
            if len(tok) < 2 or tok in seen:
                continue
            if pat.endswith(r"\b") and tok in {"In", "As", "At", "To", "By", "Or", "He", "Be", "No", "So", "If", "It", "Is", "On"}:
                continue
            seen.add(tok)
            found.append(tok)
            if len(found) >= limit:
                return found
    return found


def _extract_acronym_glossary(text: str, *, introduced_chunk: str = "paper_meta", limit: int = 35) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for full_name, abbr in re.findall(r"([A-Za-z][A-Za-z0-9\-\s/]{4,70})\s*\(([A-Z][A-Za-z0-9\-]{1,14})\)", text or ""):
        full_clean = re.sub(r"\s+", " ", full_name).strip(" ,;:-")
        abbr_clean = abbr.strip()
        if not full_clean or not abbr_clean:
            continue
        key = abbr_clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        entries.append({
            "source_term": full_clean,
            "abbreviation": abbr_clean,
            "target_term": "",
            "trust_level": TRUST_SOURCE_EXTRACTED,
            "evidence": f"{full_clean} ({abbr_clean})",
            "introduced_chunk": introduced_chunk,
            "conflicts": [],
        })
        if len(entries) >= limit:
            break
    return entries


def _extract_materials_and_conditions(text: str, limit: int = 24) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for sent in re.split(r"(?<=[.!?。！？])\s+", text or ""):
        s = re.sub(r"\s+", " ", sent).strip()
        if len(s) < 25 or len(s) > 260:
            continue
        if re.search(
            r"(?i)\b(?:catalyst|electrolyte|electrode|membrane|anneal|calcin|temperature|pressure|"
            r"potential|current density|voltage|XRD|XPS|TEM|SEM|DFT|operando|in situ|under\s+N2|under\s+Ar|CO2)\b",
            s,
        ):
            if s not in seen:
                seen.add(s)
                hits.append(s)
                if len(hits) >= limit:
                    break
    return hits


def init_or_load_translation_context(
    translation_dir: Path,
    bundle: dict[str, Any],
    source_text: str,
) -> dict[str, Any]:
    """Initialize or load the paper-level persistent translation context."""
    path = context_file_path(translation_dir)
    title = str(bundle.get("title") or "").strip()
    doi = str(bundle.get("doi") or "").strip()
    journal = str(bundle.get("journal") or bundle.get("venue") or "").strip()
    authors = bundle.get("authors") or []
    if isinstance(authors, str):
        authors = [a.strip() for a in authors.split(",") if a.strip()]
    abstract = str(bundle.get("abstract") or "").strip() or _extract_abstract(source_text)
    outline = _extract_section_outline(source_text)
    source_sha = _sha256_bytes((source_text or "").encode("utf-8"))

    if not doi and not title and not (source_text or "").strip():
        raise RuntimeError("[Context Translation Fail-Closed] Cannot initialize translation_context: missing paper metadata and source text.")

    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"[Context Translation Fail-Closed] Unreadable translation_context.json: {exc}") from exc
        if (
            isinstance(existing, dict)
            and existing.get("schema_version") == CONTEXT_SCHEMA_VERSION
            and existing.get("source_sha256") == source_sha
        ):
            existing.setdefault("paper_meta", {}).setdefault("section_outline", outline)
            return existing

    initial_glossary = _extract_acronym_glossary(source_text[:25000], introduced_chunk="paper_meta")
    symbols = _extract_symbols_and_units(source_text[:30000])
    materials = _extract_materials_and_conditions(source_text[:30000])

    key_facts: list[dict[str, Any]] = []
    if abstract:
        for idx, sent in enumerate(re.split(r"(?<=[.!?])\s+", abstract)[:4], 1):
            clean_s = sent.strip()
            if len(clean_s) >= 20:
                key_facts.append({
                    "fact": clean_s[:240],
                    "source_evidence": f"Abstract sentence {idx}",
                    "chunk_id": "paper_meta",
                    "trust_level": TRUST_SOURCE_EXTRACTED,
                })

    ctx: dict[str, Any] = {
        "schema_version": CONTEXT_SCHEMA_VERSION,
        "context_version": 1,
        "source_sha256": source_sha,
        "created_at": _now(),
        "updated_at": _now(),
        "paper_meta": {
            "doi": doi,
            "title": title,
            "journal": journal,
            "authors": authors[:12] if isinstance(authors, list) else [],
            "abstract": abstract,
            "section_outline": outline,
        },
        "glossary": initial_glossary,
        "symbols_and_units": symbols,
        "materials_and_conditions": materials,
        "key_facts": key_facts,
        "rolling_summary": [],
        "prev_chunk_tail": {
            "chunk_id": None,
            "source_tail": "",
            "zh_tail": "",
        },
        "session_state": {
            "active_session_id": None,
            "last_verified_session_id": None,
            "last_verified_message_id": None,
            "last_verified_chunk_id": None,
            "current_model_id": None,
            "event_seq": 0,
            "contaminated_sessions": [],
            "session_history": [],
        },
    }
    ctx["semantic_context_sha256"] = compute_semantic_context_sha256(ctx)
    ctx["context_sha256"] = compute_context_sha256(ctx)
    _atomic_write_json(path, ctx)
    return ctx


def save_translation_context(translation_dir: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    ctx["updated_at"] = _now()
    ctx["semantic_context_sha256"] = compute_semantic_context_sha256(ctx)
    ctx["context_sha256"] = compute_context_sha256(ctx)
    _atomic_write_json(context_file_path(translation_dir), ctx)
    return ctx


def save_pre_chunk_snapshot(
    translation_dir: Path,
    chunk_id: str,
    ctx: dict[str, Any],
) -> tuple[Path, str]:
    """Persist an immutable pre-context snapshot before dispatching a chunk."""
    if not isinstance(ctx, dict) or not ctx.get("paper_meta"):
        raise RuntimeError(f"[Context Translation Fail-Closed] Cannot snapshot empty context for {chunk_id}.")
    pre_sha = compute_context_sha256(ctx)
    sem_sha = compute_semantic_context_sha256(ctx)
    snap_dir = snapshots_dir_path(translation_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)
    versioned = snap_dir / f"{chunk_id}.v{int(ctx.get('context_version') or 1)}_{pre_sha[:12]}.pre_context.json"
    primary = snap_dir / f"{chunk_id}.pre_context.json"
    payload = {
        "schema_version": CONTEXT_SCHEMA_VERSION,
        "chunk_id": chunk_id,
        "saved_at": _now(),
        "context_version": ctx.get("context_version", 1),
        "pre_context_sha256": pre_sha,
        "semantic_context_sha256": sem_sha,
        "context": json.loads(json.dumps(ctx, ensure_ascii=False)),
    }
    if not versioned.is_file():
        _atomic_write_json(versioned, payload)
    if not primary.is_file():
        _atomic_write_json(primary, payload)
    return versioned, pre_sha


def load_pre_chunk_snapshot(snapshot_path: Path | str) -> dict[str, Any]:
    path = Path(snapshot_path)
    if not path.is_file():
        raise RuntimeError(f"[Context Translation Fail-Closed] Missing pre-context snapshot: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("context"), dict):
        raise RuntimeError(f"[Context Translation Fail-Closed] Corrupt pre-context snapshot: {path}")
    return data["context"]


def merge_glossary_entry(
    ctx: dict[str, Any],
    *,
    source_term: str,
    target_term: str,
    abbreviation: str = "",
    trust_level: str = TRUST_PROVISIONAL,
    evidence: str = "",
    introduced_chunk: str = "",
) -> bool:
    """Merge a terminology record while enforcing trust hierarchy and conflict preservation."""
    src_clean = (source_term or "").strip()
    tgt_clean = (target_term or "").strip()
    abbr_clean = (abbreviation or "").strip()
    if not src_clean and not abbr_clean:
        return False
    glossary = ctx.setdefault("glossary", [])
    new_rank = TRUST_RANK.get(trust_level, 1)

    for entry in glossary:
        same_src = src_clean and str(entry.get("source_term") or "").casefold() == src_clean.casefold()
        same_abbr = abbr_clean and str(entry.get("abbreviation") or "").casefold() == abbr_clean.casefold()
        if not (same_src or same_abbr):
            continue

        cur_target = str(entry.get("target_term") or "").strip()
        cur_trust = str(entry.get("trust_level") or TRUST_SOURCE_EXTRACTED)
        cur_rank = TRUST_RANK.get(cur_trust, 1)

        if not cur_target and tgt_clean:
            entry["target_term"] = tgt_clean
            if new_rank > cur_rank:
                entry["trust_level"] = trust_level
            if evidence and not entry.get("evidence"):
                entry["evidence"] = evidence
            return True

        if cur_target and tgt_clean and cur_target != tgt_clean:
            if new_rank >= TRUST_RANK[TRUST_REVIEWER_APPROVED] and (new_rank >= cur_rank or evidence):
                entry.setdefault("conflicts", []).append({
                    "previous_target": cur_target,
                    "previous_trust_level": cur_trust,
                    "replaced_by_target": tgt_clean,
                    "chunk_id": introduced_chunk,
                    "evidence": evidence,
                    "status": "resolved_by_reviewer",
                })
                entry["target_term"] = tgt_clean
                entry["trust_level"] = trust_level
                return True
            if new_rank > cur_rank and evidence and cur_rank < TRUST_RANK[TRUST_VALIDATED]:
                entry["target_term"] = tgt_clean
                entry["trust_level"] = trust_level
                return True
            # Never silently overwrite validated/reviewer_approved terms; retain and mark pending review
            conflicts = entry.setdefault("conflicts", [])
            if not any(c.get("proposed_target") == tgt_clean for c in conflicts):
                conflicts.append({
                    "proposed_target": tgt_clean,
                    "proposed_trust_level": trust_level,
                    "chunk_id": introduced_chunk,
                    "evidence": evidence,
                    "status": "pending_review",
                })
                return True
            return False

        if new_rank > cur_rank and cur_target == tgt_clean:
            entry["trust_level"] = trust_level
            return True
        return False

    glossary.append({
        "source_term": src_clean or abbr_clean,
        "abbreviation": abbr_clean,
        "target_term": tgt_clean,
        "trust_level": trust_level,
        "evidence": evidence,
        "introduced_chunk": introduced_chunk,
        "conflicts": [],
    })
    return True


def _extract_bilingual_terms_from_pair(source_chunk: str, translated_chunk: str, chunk_id: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    # Look for "中文术语（English / ABBR）" or "中文（ABBR）" emitted in verified Chinese output
    for zh_term, en_ref in re.findall(r"([\u4e00-\u9fffA-Za-z0-9\-]{2,24})\s*[（(]([A-Za-z][A-Za-z0-9\-\s/]{1,45})[)）]", translated_chunk or ""):
        zh_clean = zh_term.strip()
        en_clean = en_ref.strip()
        if not zh_clean or not en_clean:
            continue
        if en_clean.casefold() not in (source_chunk or "").casefold():
            continue
        key = en_clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        is_abbr = bool(re.fullmatch(r"[A-Z][A-Za-z0-9\-]{1,12}", en_clean))
        found.append({
            "source_term": "" if is_abbr else en_clean,
            "abbreviation": en_clean if is_abbr else "",
            "target_term": zh_clean,
            "evidence": f"{zh_clean} ({en_clean}) in {chunk_id}",
        })
        if len(found) >= 20:
            break
    return found


def _summarize_verified_chunk(source_chunk: str, translated_chunk: str, chunk_id: str) -> str:
    headings = [
        ln.lstrip("# ").strip()
        for ln in (translated_chunk or "").splitlines()
        if ln.strip().startswith("#") or len(ln.strip()) <= 45 and re.match(r"^(?:\d+[\.\、]\s*|摘要|引言|结果|讨论|实验|方法|结论)", ln.strip())
    ]
    zh_paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n{2,}", translated_chunk or "") if len(re.sub(r"\s+", "", p)) >= 30]
    lead = zh_paras[0][:140] if zh_paras else re.sub(r"\s+", " ", translated_chunk or "")[:140]
    head_str = "; ".join(headings[:3])
    if head_str:
        return f"[{chunk_id}] {head_str}: {lead}"
    return f"[{chunk_id}] {lead}"


def _next_session_event_seq(sstate: dict[str, Any]) -> int:
    """Return and persist a strictly monotonic session_history sequence counter."""
    cur_seq = int(sstate.get("event_seq") or 0)
    max_hist_seq = 0
    for entry in sstate.get("session_history") or []:
        if isinstance(entry, dict) and entry.get("event_seq") is not None:
            try:
                max_hist_seq = max(max_hist_seq, int(entry["event_seq"]))
            except (TypeError, ValueError):
                pass
    next_seq = max(cur_seq, max_hist_seq) + 1
    sstate["event_seq"] = next_seq
    return next_seq


def _parse_iso_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def update_context_after_verified_chunk(
    translation_dir: Path,
    ctx: dict[str, Any],
    *,
    asset_name: str,
    chunk_id: str,
    source_chunk: str,
    translated_chunk: str,
    session_id: str | None,
    last_message_id: str | None,
    model_id: str | None,
    job_id: str | None,
) -> dict[str, Any]:
    """Update persistent paper context ONLY after a chunk passes validation."""
    # Upgrade existing glossary terms seen in this verified chunk to validated if they now have a target_term
    for pair in _extract_bilingual_terms_from_pair(source_chunk, translated_chunk, chunk_id):
        merge_glossary_entry(
            ctx,
            source_term=pair["source_term"],
            abbreviation=pair["abbreviation"],
            target_term=pair["target_term"],
            trust_level=TRUST_VALIDATED,
            evidence=pair["evidence"],
            introduced_chunk=chunk_id,
        )

    for ac in _extract_acronym_glossary(source_chunk, introduced_chunk=chunk_id, limit=12):
        merge_glossary_entry(
            ctx,
            source_term=ac["source_term"],
            abbreviation=ac["abbreviation"],
            target_term="",
            trust_level=TRUST_SOURCE_EXTRACTED,
            evidence=ac["evidence"],
            introduced_chunk=chunk_id,
        )

    existing_syms = set(ctx.get("symbols_and_units") or [])
    for sym in _extract_symbols_and_units(source_chunk, limit=20):
        if sym not in existing_syms and len(existing_syms) < 80:
            existing_syms.add(sym)
            ctx.setdefault("symbols_and_units", []).append(sym)

    existing_mats = set(ctx.get("materials_and_conditions") or [])
    for mat in _extract_materials_and_conditions(source_chunk, limit=8):
        if mat not in existing_mats and len(existing_mats) < 40:
            existing_mats.add(mat)
            ctx.setdefault("materials_and_conditions", []).append(mat)

    summary_line = _summarize_verified_chunk(source_chunk, translated_chunk, chunk_id)
    rolling = ctx.setdefault("rolling_summary", [])
    if not any(item.startswith(f"[{chunk_id}]") for item in rolling):
        rolling.append(summary_line)
    if len(rolling) > 12:
        ctx["rolling_summary"] = rolling[-12:]

    if asset_name == "body":
        src_clean = re.sub(r"\s+", " ", (source_chunk or "")).strip()
        zh_clean = re.sub(r"\s+", " ", (translated_chunk or "")).strip()
        ctx["prev_chunk_tail"] = {
            "chunk_id": chunk_id,
            "source_tail": src_clean[-380:] if src_clean else "",
            "zh_tail": zh_clean[-380:] if zh_clean else "",
        }

    sstate = ctx.setdefault("session_state", {})
    if session_id:
        sstate["active_session_id"] = session_id
        sstate["last_verified_session_id"] = session_id
    if last_message_id:
        sstate["last_verified_message_id"] = last_message_id
    sstate["last_verified_chunk_id"] = chunk_id
    if model_id:
        sstate["current_model_id"] = model_id
    history = sstate.setdefault("session_history", [])
    history.append({
        "event_seq": _next_session_event_seq(sstate),
        "chunk_id": chunk_id,
        "asset_name": asset_name,
        "status": "verified",
        "job_id": job_id,
        "session_id": session_id,
        "last_message_id": last_message_id,
        "model_id": model_id,
        "timestamp": _now(),
    })
    ctx["context_version"] = int(ctx.get("context_version") or 1) + 1
    return save_translation_context(translation_dir, ctx)


def mark_session_contaminated(
    translation_dir: Path,
    ctx: dict[str, Any],
    *,
    session_id: str | None,
    job_id: str | None,
    model_id: str | None,
    chunk_id: str,
    reason: str,
) -> dict[str, Any]:
    """Record session contamination on a failed job and clear active_session_id so retry starts clean."""
    sstate = ctx.setdefault("session_state", {})
    if session_id:
        contam = sstate.setdefault("contaminated_sessions", [])
        if session_id not in contam:
            contam.append(session_id)
        if sstate.get("active_session_id") == session_id:
            sstate["active_session_id"] = None
    sstate.setdefault("session_history", []).append({
        "event_seq": _next_session_event_seq(sstate),
        "chunk_id": chunk_id,
        "status": "contaminated",
        "job_id": job_id,
        "session_id": session_id,
        "model_id": model_id,
        "reason": str(reason or "")[:300],
        "timestamp": _now(),
    })
    return save_translation_context(translation_dir, ctx)


def parse_reviewer_term_updates(review_text: str) -> list[dict[str, str]]:
    """Extract explicit terminology update directives from Translation Reviewer feedback."""
    updates: list[dict[str, str]] = []
    for line in (review_text or "").splitlines():
        m = re.match(r"(?i)^\s*(?:[-*]\s*)?TERM_UPDATE\s*[:：]\s*(.+?)\s*(?:=>|->)\s*(.+?)\s*$", line)
        if m:
            updates.append({
                "source_term": m.group(1).strip(),
                "target_term": m.group(2).strip(),
                "evidence": line.strip()[:240],
            })
    return updates


def apply_reviewer_term_updates(
    translation_dir: Path,
    ctx: dict[str, Any],
    review_text: str,
    *,
    body_chunks: list[str],
    body_records: list[dict],
    caption_chunks: list[str],
    caption_records: list[dict],
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Promote Reviewer-approved term corrections and identify only affected chunks."""
    updates = parse_reviewer_term_updates(review_text)
    if not updates:
        return ctx, {}, {}

    changed_terms: list[tuple[str, str]] = []
    for item in updates:
        if merge_glossary_entry(
            ctx,
            source_term=item["source_term"],
            target_term=item["target_term"],
            trust_level=TRUST_REVIEWER_APPROVED,
            evidence=item["evidence"],
            introduced_chunk="translation_reviewer",
        ):
            changed_terms.append((item["source_term"], item["target_term"]))

    if not changed_terms:
        return ctx, {}, {}

    ctx["context_version"] = int(ctx.get("context_version") or 1) + 1
    save_translation_context(translation_dir, ctx)

    body_affected: dict[str, str] = {}
    caption_affected: dict[str, str] = {}
    for idx, src in enumerate(body_chunks):
        if idx >= len(body_records):
            break
        cid = str(body_records[idx].get("chunk_id") or "")
        hits = [f"Use '{tgt}' for '{src_term}'" for src_term, tgt in changed_terms if src_term.casefold() in src.casefold()]
        if hits and cid:
            body_affected[cid] = "Approved glossary updates: " + "; ".join(hits)
    for idx, src in enumerate(caption_chunks):
        if idx >= len(caption_records):
            break
        cid = str(caption_records[idx].get("chunk_id") or "")
        hits = [f"Use '{tgt}' for '{src_term}'" for src_term, tgt in changed_terms if src_term.casefold() in src.casefold()]
        if hits and cid:
            caption_affected[cid] = "Approved glossary updates: " + "; ".join(hits)
    return ctx, body_affected, caption_affected


def render_context_brief(
    ctx: dict[str, Any],
    *,
    model_context_tokens: int | None = None,
    is_session_continuation: bool = False,
    asset_name: str = "body",
    include_pending_conflicts: bool = False,
    glossary_file_path: str | Path | None = None,
) -> str:
    """Render an adaptive budget-bounded continuity brief referencing the local glossary file by path only."""
    budget = 4500
    if isinstance(model_context_tokens, int) and model_context_tokens > 0:
        # Allocate at most ~10% of model context window (approx 3 chars/token), clamped [1800, 6000].
        budget = min(6000, max(1800, int(model_context_tokens * 0.10 * 3)))
    if is_session_continuation:
        budget = min(budget, 2600)

    meta = ctx.get("paper_meta") or {}
    lines: list[str] = [
        "PAPER CONTINUITY CONTEXT (DO NOT OVERRIDE VALIDATED/APPROVED TERMINOLOGY WITHOUT EXPLICIT SOURCE EVIDENCE):",
        f"- DOI: {meta.get('doi') or 'N/A'} | Journal: {meta.get('journal') or 'N/A'}",
        f"- Title: {str(meta.get('title') or 'N/A')[:220]}",
        f"- Context Version: {ctx.get('context_version', 1)} | Target Asset: {asset_name}",
    ]
    outline = meta.get("section_outline") or []
    if outline and not is_session_continuation:
        lines.append("- Section Outline: " + " > ".join(str(x) for x in outline[:14]))
    abstract = str(meta.get("abstract") or "").strip()
    if abstract and not is_session_continuation:
        lines.append(f"- Abstract Summary: {abstract[:550]}")

    # Strict file-path-only glossary contract: NEVER inject glossary term entries or serialized JSON into prompts.
    if glossary_file_path is not None and str(glossary_file_path).strip():
        resolved_glossary = str(Path(glossary_file_path).resolve())
        conflict_note = (
            " Inspect both validated `glossary` entries and any `pending_review` conflicts."
            if include_pending_conflicts
            else " Follow its validated `glossary` entries."
        )
        lines.append(
            "- Local Glossary File (MANDATORY: BEFORE translating or reviewing, use your `read` tool to read this exact local file and follow its terminology rules."
            f"{conflict_note}):"
        )
        lines.append(f"  * Glossary File Path: {resolved_glossary}")

    syms = ctx.get("symbols_and_units") or []
    if syms:
        lines.append("- Preserved Symbols/Units/Formulas: " + ", ".join(str(s) for s in syms[:30]))

    mats = ctx.get("materials_and_conditions") or []
    if mats and not is_session_continuation:
        lines.append("- Materials & Experimental Conditions:")
        for m in mats[:8]:
            lines.append(f"  * {str(m)[:180]}")

    facts = ctx.get("key_facts") or []
    if facts and not is_session_continuation:
        lines.append("- Verified Paper Key Facts:")
        for f in facts[:6]:
            lines.append(f"  * {str(f.get('fact') or '')[:180]} ({f.get('source_evidence') or ''})")

    tail = ctx.get("prev_chunk_tail") or {}
    if tail.get("chunk_id") and (tail.get("source_tail") or tail.get("zh_tail")):
        lines.append(f"- Immediate Previous Chunk Boundary ({tail.get('chunk_id')}):")
        if tail.get("source_tail"):
            lines.append(f"  * Prev Source Tail: ...{str(tail['source_tail'])[-260:]}")
        if tail.get("zh_tail"):
            lines.append(f"  * Prev Chinese Tail: ...{str(tail['zh_tail'])[-260:]}")

    rolling = ctx.get("rolling_summary") or []
    if rolling:
        lines.append("- Prior Sections Progress Summary:")
        for item in rolling[-6:]:
            lines.append(f"  * {str(item)[:220]}")

    rendered = "\n".join(lines)
    if len(rendered) > budget:
        # Trim lower-priority lines from rolling summary / materials while preserving header, glossary & prev_chunk_tail
        rendered = rendered[: budget - 40].rstrip() + "\n[context trimmed to budget]"
    return rendered


def compute_session_chain_sha256(
    chain_entries: list[dict[str, Any]] | None,
    *,
    mode: str = "isolated_new_session",
) -> str:
    """Compute canonical SHA-256 over the ordered session conversation chain before a chunk."""
    if mode != "continued_session" or not chain_entries:
        return _sha256_bytes(b'{"mode":"isolated_new_session"}')
    normalized = [
        {
            "chunk_id": str(e.get("chunk_id") or ""),
            "output_sha256": str(e.get("output_sha256") or ""),
            "session_id": str(e.get("session_id") or ""),
            "last_message_id": str(e.get("last_message_id") or ""),
        }
        for e in chain_entries
        if isinstance(e, dict)
    ]
    raw = json.dumps(
        {"mode": "continued_session", "entries": normalized},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(raw)


def compute_translation_request_fingerprint(
    *,
    asset_name: str,
    chunk_id: str,
    prompt_version: str,
    role: str = "translator",
    agent_policy_sha256: str | None = None,
    model_id: str | None = None,
    input_contract_sha256: str | None = None,
    pre_context_sha256: str | None = None,
    session_chain_sha256: str | None = None,
    context_brief_sha256: str | None = None,
    key_params: dict[str, Any] | None = None,
) -> str:
    """Build a secret-free request identity hash covering prompt, role policy, model, context, and params."""
    payload = {
        "schema": "translation-request-id-v1",
        "asset_name": str(asset_name or ""),
        "chunk_id": str(chunk_id or ""),
        "role": str(role or "translator"),
        "prompt_version": str(prompt_version or ""),
        "agent_policy_sha256": str(agent_policy_sha256 or ""),
        "model_id": str(model_id or ""),
        "input_contract_sha256": str(input_contract_sha256 or ""),
        "pre_context_sha256": str(pre_context_sha256 or ""),
        "session_chain_sha256": str(session_chain_sha256 or ""),
        "context_brief_sha256": str(context_brief_sha256 or ""),
        "key_params": key_params or {},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def build_initial_prefix_context(
    live_context: dict[str, Any],
    first_chunk_snapshot_path: Path | None = None,
    *,
    asset_name: str = "body",
) -> dict[str, Any]:
    """Initialize an ordered in-memory prefix context for deterministic re-entry compatibility checks."""
    if first_chunk_snapshot_path is not None and Path(first_chunk_snapshot_path).is_file():
        try:
            snap_ctx = load_pre_chunk_snapshot(first_chunk_snapshot_path)
            if snap_ctx.get("source_sha256") == live_context.get("source_sha256"):
                prefix = copy.deepcopy(snap_ctx)
                # Propagate reviewer_approved terms from live_context so approved updates trigger invalidation.
                for entry in live_context.get("glossary") or []:
                    if isinstance(entry, dict) and entry.get("trust_level") == TRUST_REVIEWER_APPROVED:
                        merge_glossary_entry(
                            prefix,
                            source_term=str(entry.get("source_term") or ""),
                            target_term=str(entry.get("target_term") or ""),
                            abbreviation=str(entry.get("abbreviation") or ""),
                            trust_level=TRUST_REVIEWER_APPROVED,
                            evidence=str(entry.get("evidence") or ""),
                            introduced_chunk=str(entry.get("introduced_chunk") or "translation_reviewer"),
                        )
                return prefix
        except Exception:
            pass

    prefix = copy.deepcopy(live_context)
    if asset_name == "body":
        prefix["glossary"] = [
            copy.deepcopy(e)
            for e in (live_context.get("glossary") or [])
            if isinstance(e, dict)
            and (e.get("introduced_chunk") == "paper_meta" or e.get("trust_level") == TRUST_REVIEWER_APPROVED)
        ]
        prefix["rolling_summary"] = []
        prefix["prev_chunk_tail"] = {"chunk_id": None, "source_tail": "", "zh_tail": ""}
    else:
        prefix["rolling_summary"] = [
            item
            for item in (live_context.get("rolling_summary") or [])
            if isinstance(item, str) and not item.startswith(f"[{asset_name}_")
        ]
    return prefix


def advance_prefix_context_in_memory(
    prefix_ctx: dict[str, Any],
    *,
    asset_name: str,
    chunk_id: str,
    source_chunk: str,
    translated_chunk: str,
) -> dict[str, Any]:
    """Deterministically advance in-memory prefix_ctx after a verified chunk without mutating disk."""
    for pair in _extract_bilingual_terms_from_pair(source_chunk, translated_chunk, chunk_id):
        merge_glossary_entry(
            prefix_ctx,
            source_term=pair["source_term"],
            abbreviation=pair["abbreviation"],
            target_term=pair["target_term"],
            trust_level=TRUST_VALIDATED,
            evidence=pair["evidence"],
            introduced_chunk=chunk_id,
        )
    for ac in _extract_acronym_glossary(source_chunk, introduced_chunk=chunk_id, limit=12):
        merge_glossary_entry(
            prefix_ctx,
            source_term=ac["source_term"],
            abbreviation=ac["abbreviation"],
            target_term="",
            trust_level=TRUST_SOURCE_EXTRACTED,
            evidence=ac["evidence"],
            introduced_chunk=chunk_id,
        )
    existing_syms = set(prefix_ctx.get("symbols_and_units") or [])
    for sym in _extract_symbols_and_units(source_chunk, limit=20):
        if sym not in existing_syms and len(existing_syms) < 80:
            existing_syms.add(sym)
            prefix_ctx.setdefault("symbols_and_units", []).append(sym)
    existing_mats = set(prefix_ctx.get("materials_and_conditions") or [])
    for mat in _extract_materials_and_conditions(source_chunk, limit=8):
        if mat not in existing_mats and len(existing_mats) < 40:
            existing_mats.add(mat)
            prefix_ctx.setdefault("materials_and_conditions", []).append(mat)
    summary_line = _summarize_verified_chunk(source_chunk, translated_chunk, chunk_id)
    rolling = prefix_ctx.setdefault("rolling_summary", [])
    if not any(isinstance(item, str) and item.startswith(f"[{chunk_id}]") for item in rolling):
        rolling.append(summary_line)
    if len(rolling) > 12:
        prefix_ctx["rolling_summary"] = rolling[-12:]
    if asset_name == "body":
        src_clean = re.sub(r"\s+", " ", (source_chunk or "")).strip()
        zh_clean = re.sub(r"\s+", " ", (translated_chunk or "")).strip()
        prefix_ctx["prev_chunk_tail"] = {
            "chunk_id": chunk_id,
            "source_tail": src_clean[-380:] if src_clean else "",
            "zh_tail": zh_clean[-380:] if zh_clean else "",
        }
    return prefix_ctx


def _glossary_term_signature(entries: list[dict[str, Any]] | None) -> dict[str, tuple[str, str]]:
    sigs: dict[str, tuple[str, str]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        key = (
            str(entry.get("source_term") or "").strip().casefold(),
            str(entry.get("abbreviation") or "").strip().casefold(),
        )
        sigs[f"{key[0]}||{key[1]}"] = (
            str(entry.get("target_term") or "").strip(),
            str(entry.get("trust_level") or ""),
        )
    return sigs


def _term_hits_source_chunk(source_term: str, abbr: str, source_chunk: str) -> bool:
    src_cf = (source_chunk or "").casefold()
    if len(source_term.strip()) >= 3 and source_term.strip().casefold() in src_cf:
        return True
    if len(abbr.strip()) >= 2:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(abbr.strip())}(?![A-Za-z0-9])", source_chunk or "", re.IGNORECASE):
            return True
    return False


def _was_chunk_verified_before_session_contamination(
    *,
    live_context: dict[str, Any],
    chunk_id: str,
    session_id: str,
    old_record: dict[str, Any],
) -> bool:
    """Return True only when persisted session_history ordering (event_seq or valid timestamps) proves chunk_id was verified before session_id was contaminated."""
    sstate = live_context.get("session_state") or {}
    history = sstate.get("session_history") or []
    if not isinstance(history, list) or not history:
        return False
    rec_sid = str(old_record.get("session_id") or "").strip()
    if rec_sid and rec_sid != session_id:
        return False

    contam_entries: list[tuple[int, int | None, datetime | None]] = []
    for idx, entry in enumerate(history):
        if not isinstance(entry, dict):
            continue
        if entry.get("session_id") == session_id and entry.get("status") == "contaminated":
            raw_seq = entry.get("event_seq")
            try:
                seq_val = int(raw_seq) if raw_seq is not None and int(raw_seq) > 0 else None
            except (TypeError, ValueError):
                seq_val = None
            contam_entries.append((idx, seq_val, _parse_iso_ts(entry.get("timestamp"))))
    if not contam_entries:
        return False

    sequenced_contam = [c for c in contam_entries if c[1] is not None]
    if sequenced_contam:
        first_contam_idx, first_contam_seq, first_contam_dt = min(sequenced_contam, key=lambda c: c[1])  # type: ignore[arg-type]
    else:
        first_contam_idx, first_contam_seq, first_contam_dt = contam_entries[0]

    rec_job = str(old_record.get("job_id") or "").strip()
    rec_msg = str(old_record.get("last_verified_message_id") or old_record.get("last_message_id") or "").strip()
    for idx, entry in enumerate(history):
        if not isinstance(entry, dict):
            continue
        if entry.get("chunk_id") != chunk_id or entry.get("session_id") != session_id or entry.get("status") != "verified":
            continue
        if rec_job and str(entry.get("job_id") or "").strip() != rec_job:
            continue
        if rec_msg and str(entry.get("last_message_id") or "").strip() != rec_msg:
            continue

        raw_ver_seq = entry.get("event_seq")
        try:
            ver_seq = int(raw_ver_seq) if raw_ver_seq is not None and int(raw_ver_seq) > 0 else None
        except (TypeError, ValueError):
            ver_seq = None
        ver_dt = _parse_iso_ts(entry.get("timestamp"))

        if ver_seq is not None and first_contam_seq is not None:
            if ver_seq >= first_contam_seq:
                continue
            if ver_dt is not None and first_contam_dt is not None and ver_dt > first_contam_dt:
                continue
            return True

        # Legacy format without event_seq: require BOTH earlier list position AND valid parsed timestamps.
        if idx < first_contam_idx and ver_dt is not None and first_contam_dt is not None and ver_dt <= first_contam_dt:
            return True
    return False


def verify_chunk_context_compatibility(
    *,
    translation_dir: Path,
    chunk_id: str,
    source_chunk: str,
    old_record: dict[str, Any],
    live_context: dict[str, Any],
    prefix_ctx: dict[str, Any],
    active_session_chains: dict[str, dict[str, Any]],
    upstream_retranslated_chunk_ids: set[str],
    current_prompt_version: str | None = None,
    current_agent_policy_sha256: str | None = None,
    authorized_model_ids: set[str] | None = None,
    current_input_contract_sha256: str | None = None,
) -> tuple[bool, str]:
    """Verify explicit context snapshot, request identity, and session chain identity for chunk reuse."""
    if old_record.get("context_mode") != "context_continuous":
        return False, "LEGACY_NON_CONTINUOUS_MODE"
    old_schema = old_record.get("context_schema_version")
    if old_schema is not None and int(old_schema) != CONTEXT_SCHEMA_VERSION:
        return False, "CONTEXT_SCHEMA_MISMATCH"
    old_pre = str(old_record.get("pre_context_sha256") or "").strip()
    old_sem = str(old_record.get("semantic_context_sha256") or "").strip()
    if not old_pre or not old_sem:
        return False, "MISSING_CONTEXT_HASH"

    # Gate 1: Bound pre-context snapshot integrity
    snap_raw = old_record.get("pre_context_snapshot")
    snap_path = Path(str(snap_raw)) if snap_raw else (snapshots_dir_path(translation_dir) / f"{chunk_id}.pre_context.json")
    if not snap_path.is_file():
        return False, "SNAPSHOT_MISSING"
    try:
        snap_payload = json.loads(snap_path.read_text(encoding="utf-8"))
        snap_ctx = snap_payload.get("context") if isinstance(snap_payload, dict) else None
    except (OSError, json.JSONDecodeError):
        return False, "SNAPSHOT_CORRUPT"
    if not isinstance(snap_ctx, dict) or not snap_ctx.get("paper_meta"):
        return False, "SNAPSHOT_CORRUPT"
    if snap_payload.get("chunk_id") and snap_payload.get("chunk_id") != chunk_id:
        return False, "SNAPSHOT_CHUNK_MISMATCH"
    if snap_payload.get("pre_context_sha256") != old_pre or snap_payload.get("semantic_context_sha256") != old_sem:
        return False, "SNAPSHOT_HASH_MISMATCH"
    if snap_ctx.get("source_sha256") != live_context.get("source_sha256"):
        return False, "SOURCE_SHA_MISMATCH"

    # Gate 2: Request identity (new-version fields checked when present; legacy records remain compatible)
    if current_prompt_version and old_record.get("prompt_version") and old_record.get("prompt_version") != current_prompt_version:
        return False, "PROMPT_VERSION_CHANGED"
    if current_agent_policy_sha256 and old_record.get("agent_policy_sha256") and old_record.get("agent_policy_sha256") != current_agent_policy_sha256:
        return False, "AGENT_POLICY_CHANGED"
    if old_record.get("request_fingerprint"):
        if authorized_model_ids and old_record.get("model_id") and old_record.get("model_id") not in authorized_model_ids:
            return False, "MODEL_IDENTITY_CHANGED"
        if current_input_contract_sha256 and old_record.get("input_contract_sha256") and old_record.get("input_contract_sha256") != current_input_contract_sha256:
            return False, "INPUT_CONTRACT_CHANGED"

    # Gate 3: Session conversation chain identity
    if old_record.get("session_mismatch"):
        return False, "SESSION_MISMATCH"
    req_sid = str(old_record.get("requested_session_id") or "").strip() or None
    continued = bool(old_record.get("session_continued"))
    chain_mode = old_record.get("session_chain_mode")
    if continued or (req_sid and chain_mode != "isolated_new_session"):
        sid = req_sid or str(old_record.get("parent_session_id") or "").strip() or None
        if not sid:
            return False, "SESSION_CHAIN_UNVERIFIABLE"
        contam = set((live_context.get("session_state") or {}).get("contaminated_sessions") or [])
        if sid in contam and not _was_chunk_verified_before_session_contamination(
            live_context=live_context,
            chunk_id=chunk_id,
            session_id=sid,
            old_record=old_record,
        ):
            return False, "SESSION_CONTAMINATED"
        live_chain = active_session_chains.get(sid)
        if not live_chain or live_chain.get("dirty"):
            return False, "SESSION_CHAIN_INVALIDATED"
        if old_record.get("session_chain_sha256"):
            if live_chain.get("chain_sha256") != old_record.get("session_chain_sha256"):
                return False, "SESSION_CHAIN_INVALIDATED"
            if old_record.get("parent_message_id") and live_chain.get("last_message_id") != old_record.get("parent_message_id"):
                return False, "SESSION_CHAIN_INVALIDATED"
            if old_record.get("parent_chunk_output_sha256") and live_chain.get("last_output_sha256") != old_record.get("parent_chunk_output_sha256"):
                return False, "SESSION_CHAIN_INVALIDATED"
        else:
            # Legacy continued-session record without session_chain_sha256: require verifiable clean predecessor
            if not live_chain.get("entries") or not live_chain.get("last_message_id") or not live_chain.get("last_output_sha256"):
                return False, "SESSION_CHAIN_UNVERIFIABLE"

    # Gate 4: Explicit prefix context & reviewer-approved term propagation
    snap_glossary_sigs = _glossary_term_signature(snap_ctx.get("glossary"))
    for entry in live_context.get("glossary") or []:
        if not isinstance(entry, dict) or entry.get("trust_level") != TRUST_REVIEWER_APPROVED:
            continue
        src_t = str(entry.get("source_term") or "").strip()
        abbr_t = str(entry.get("abbreviation") or "").strip()
        tgt_t = str(entry.get("target_term") or "").strip()
        sig_key = f"{src_t.casefold()}||{abbr_t.casefold()}"
        if snap_glossary_sigs.get(sig_key) != (tgt_t, TRUST_REVIEWER_APPROVED) and _term_hits_source_chunk(src_t, abbr_t, source_chunk):
            return False, "GLOSSARY_TERM_UPDATED_FOR_CHUNK"

    prefix_pre_sha = compute_context_sha256(prefix_ctx)
    prefix_sem_sha = compute_semantic_context_sha256(prefix_ctx)
    if prefix_pre_sha == old_pre:
        return True, "EXACT_PREFIX_MATCH"
    if prefix_sem_sha == old_sem and not upstream_retranslated_chunk_ids:
        return True, "SEMANTIC_PREFIX_MATCH"

    # Upstream chunk changed (or prefix_ctx diverged): verify whether chunk_id's own semantic dependencies changed.
    for field_name in ("paper_meta", "symbols_and_units", "materials_and_conditions", "key_facts"):
        if prefix_ctx.get(field_name) != snap_ctx.get(field_name):
            return False, f"UPSTREAM_{field_name.upper()}_CHANGED"

    for entry in prefix_ctx.get("glossary") or []:
        if not isinstance(entry, dict):
            continue
        src_t = str(entry.get("source_term") or "").strip()
        abbr_t = str(entry.get("abbreviation") or "").strip()
        tgt_t = str(entry.get("target_term") or "").strip()
        trust_t = str(entry.get("trust_level") or "")
        sig_key = f"{src_t.casefold()}||{abbr_t.casefold()}"
        if snap_glossary_sigs.get(sig_key) != (tgt_t, trust_t) and _term_hits_source_chunk(src_t, abbr_t, source_chunk):
            return False, "UPSTREAM_GLOSSARY_CHANGED_FOR_CHUNK"

    snap_tail = snap_ctx.get("prev_chunk_tail") or {}
    pred_cid = snap_tail.get("chunk_id")
    if pred_cid and pred_cid in upstream_retranslated_chunk_ids:
        live_tail = prefix_ctx.get("prev_chunk_tail") or {}
        if live_tail.get("zh_tail") != snap_tail.get("zh_tail") or live_tail.get("source_tail") != snap_tail.get("source_tail"):
            return False, "UPSTREAM_TAIL_CHANGED"

    return True, "COMPATIBLE_INDEPENDENT_DOWNSTREAM"


def verify_unchanged_chunk_for_localized_repair(
    *,
    translation_dir: Path,
    chunk_id: str,
    old_record: dict[str, Any],
    live_context: dict[str, Any],
) -> tuple[bool, str]:
    """During Reviewer-triggered localized repair, an unflagged downstream chunk remains reusable
    as long as its own first-translation context snapshot and source hash are intact.
    Upstream single-sentence edits must not cascade-invalidate verified downstream chunks.
    """
    if old_record.get("context_mode") != "context_continuous":
        return False, "LEGACY_NON_CONTINUOUS_MODE"
    old_pre = str(old_record.get("pre_context_sha256") or "").strip()
    old_sem = str(old_record.get("semantic_context_sha256") or "").strip()
    if not old_pre or not old_sem:
        return False, "MISSING_CONTEXT_HASH"
    snap_raw = old_record.get("pre_context_snapshot")
    snap_path = Path(str(snap_raw)) if snap_raw else (snapshots_dir_path(translation_dir) / f"{chunk_id}.pre_context.json")
    if not snap_path.is_file():
        return False, "SNAPSHOT_MISSING"
    try:
        snap_payload = json.loads(snap_path.read_text(encoding="utf-8"))
        snap_ctx = snap_payload.get("context") if isinstance(snap_payload, dict) else None
    except (OSError, json.JSONDecodeError):
        return False, "SNAPSHOT_CORRUPT"
    if not isinstance(snap_ctx, dict) or not snap_ctx.get("paper_meta"):
        return False, "SNAPSHOT_CORRUPT"
    if snap_payload.get("pre_context_sha256") != old_pre or snap_payload.get("semantic_context_sha256") != old_sem:
        return False, "SNAPSHOT_HASH_MISMATCH"
    if snap_ctx.get("source_sha256") != live_context.get("source_sha256"):
        return False, "SOURCE_SHA_MISMATCH"
    return True, "LOCALIZED_REPAIR_DOWNSTREAM_PRESERVED"
