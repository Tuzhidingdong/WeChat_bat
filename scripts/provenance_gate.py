"""Two-tier non-Han content provenance gate for scientific paper translation.

Layer 1 extracts continuous non-Han fragments from the translation and checks
whether each fragment exists as an exact whole token in the current paper's
extracted full text (no bidirectional counting, no domain whitelists, and no
substring collisions).

Layer 2 delegates only Layer-1-unmatched semantic units (grouped by sentence /
paragraph) to the PDF vision LLM reviewer for PASS / MODIFY / DISCARD decisions,
with bounded retries/timeouts and non-blocking PROVENANCE_UNVERIFIED fallback.

Controlled by environment variable ``WECHAT_PROVENANCE_GATE_V1`` (default OFF).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

PROVENANCE_GATE_ENV_VAR = "WECHAT_PROVENANCE_GATE_V1"
PROVENANCE_GATE_VERSION = "v1"

DEFAULT_MAX_UNITS_PER_CHUNK = 5
DEFAULT_MAX_CANDIDATES_PER_UNIT = 2
DEFAULT_PER_CALL_TIMEOUT_SECONDS = 90
DEFAULT_CHUNK_BUDGET_SECONDS = 240

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
_DASH_TRANS = str.maketrans({
    "\u2212": "-",  # minus sign
    "\ufe63": "-",  # small hyphen-minus
    "\uff0d": "-",  # fullwidth hyphen-minus
})

# Non-content scaffolding masked out with spaces before fragment extraction.
_SCAFFOLDING_LINE_RE = re.compile(
    r"(?im)^(?:"
    r">\s*\*\*(?:Total Pages|总页数)\*\*[:：].*"
    r"|(?:##\s*)?---\s*(?:Page|第)\s*\d+\s*(?:页\s*)?---"
    r"|\[\s*---\s*(?:Page|第)\s*\d+\s*(?:页\s*)?---\s*\]"
    r"|1234567890\(\):,;"
    r")\s*$"
)
_UNREADABLE_PLACEHOLDER_RE = re.compile(r"\[原文无法辨认/需核验\]")
_L1_PLACEHOLDER_RE = re.compile(r"⟦P\d+⟧")
_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)），。；：、！？「」『』（）【】《》]+", re.IGNORECASE)
_DOI_RE = re.compile(
    r"\b10\.\d{4,9}/[^\s<>\"'\]\)），。；：、！？「」『』（）【】《》\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_PAGE_MARKER_RE = re.compile(r"(?im)^\s*(?:##\s*)?---\s*(?:Page|第)\s*(\d+)\s*(?:页\s*)?---\s*$")

# Hard delimiters separating continuous non-Han spans:
# - CJK Unified Ideographs + Extensions + Compatibility
# - Whitespace
# - CJK punctuation, range dashes (–, —), middle dot (·, ⋅), brackets, quotes
# - Relational / arithmetic operators (=, <, >, ≤, ≥, ±, ≈, ~, ×)
_SPLIT_DELIM_RE = re.compile(
    r"[\s\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ebef"
    r"。，、；：？！「」『』（）【】《》“”‘’—–…·•⋅"
    r",;:!?()\[\]{}\"'`*#>|\\~≈=<>≤≥±×]+"
)
_HAS_CONTENT_CHAR_RE = re.compile(r"[A-Za-z0-9\u0370-\u03ff\U0001d400-\U0001d7ff]")

_PARA_SPLIT_RE = re.compile(r"\n\s*\n+")
_SENT_ABBREV_RE = re.compile(
    r"(?:Fig|Figs|Tab|Eq|Eqs|Ref|Refs|Vol|No|Dr|Prof|al|et|vs|ca|approx|resp|i\.e|e\.g)\.$",
    re.IGNORECASE,
)


def is_provenance_gate_enabled() -> bool:
    """Return True only when WECHAT_PROVENANCE_GATE_V1 is explicitly '1'."""
    return os.environ.get(PROVENANCE_GATE_ENV_VAR, "0").strip() == "1"


def normalize_fragment_unicode(text: str) -> str:
    """Normalize strictly unambiguous Unicode character representations.

    Uses NFC (not NFKC) and avoids collapsing superscripts, subscripts, or
    charge signs so chemically/scientifically distinct tokens (e.g. Zn²⁺ vs
    Zn2+, Cl- vs Cl) are never conflated. Never performs semantic equivalence
    (e.g. O<->0, Cl<->C1, or Water<->H2O).
    """
    cleaned = _ZERO_WIDTH_RE.sub("", text or "")
    cleaned = unicodedata.normalize("NFC", cleaned)
    cleaned = cleaned.translate(_DASH_TRANS)
    return cleaned


def _strip_edge_punctuation(token: str) -> str:
    """Strip outer punctuation while preserving numeric signs and trailing scientific +/-/charges."""
    cur = token.strip()
    while cur and cur[0] in ".,;:!?()[]{}\"'`*_/~":
        cur = cur[1:]
    # Preserve leading '-' or '+' only when directly preceding a digit (signed number).
    while cur and cur[0] in "+-" and (len(cur) < 2 or not cur[1].isdigit()):
        cur = cur[1:]
    while cur and cur[-1] in ".,;:!?()[]{}\"'`*_/~":
        cur = cur[:-1]
    return cur


def _mask_scaffolding(text: str) -> str:
    """Replace structural scaffolding/URLs/DOIs with equal-length spaces."""
    masked = text or ""
    for pattern in (
        _SCAFFOLDING_LINE_RE,
        _UNREADABLE_PLACEHOLDER_RE,
        _L1_PLACEHOLDER_RE,
        _URL_RE,
        _DOI_RE,
    ):
        masked = pattern.sub(lambda m: " " * (m.end() - m.start()), masked)
    return masked


def _split_paragraphs_with_spans(text: str) -> list[tuple[int, int, str]]:
    """Split text into paragraphs keeping exact character offsets."""
    if not text:
        return []
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for m in _PARA_SPLIT_RE.finditer(text):
        if m.start() > cursor:
            spans.append((cursor, m.start(), text[cursor : m.start()]))
        cursor = m.end()
    if cursor < len(text):
        spans.append((cursor, len(text), text[cursor:]))
    return spans


def _split_sentences_with_spans(para: str) -> list[tuple[int, int, str]]:
    """Split paragraph into sentences without breaking decimals or abbreviations."""
    if not para:
        return []
    spans: list[tuple[int, int, str]] = []
    start = 0
    n = len(para)
    i = 0
    while i < n:
        ch = para[i]
        is_boundary = False
        if ch in "。！？":
            is_boundary = True
        elif ch in ".!?":
            prev_ch = para[i - 1] if i > 0 else ""
            next_ch = para[i + 1] if i + 1 < n else ""
            if ch == "." and prev_ch.isdigit() and next_ch.isdigit():
                is_boundary = False
            elif next_ch and not next_ch.isspace() and next_ch not in "\"'”’）)】」』":
                is_boundary = False
            elif ch == "." and _SENT_ABBREV_RE.search(para[start : i + 1]):
                is_boundary = False
            else:
                is_boundary = True
        if is_boundary:
            end = i + 1
            while end < n and para[end] in "\"'”’）)】」』 \t":
                if para[end] in " \t":
                    # Include trailing horizontal spaces with the separator boundary.
                    end += 1
                    break
                end += 1
            seg = para[start:end].strip()
            if seg:
                spans.append((start, end, para[start:end]))
            start = end
            i = end
            continue
        i += 1
    if start < n and para[start:].strip():
        spans.append((start, n, para[start:]))
    if not spans and para.strip():
        spans.append((0, n, para))
    return spans


@dataclass
class ExtractedFragment:
    raw: str
    normalized: str
    paragraph_index: int
    sentence_index: int
    start_offset: int
    end_offset: int
    sentence_text: str
    paragraph_text: str


def extract_non_han_fragments(text: str) -> list[ExtractedFragment]:
    """Extract continuous non-Han fragments with paragraph and sentence provenance."""
    if not text or not text.strip():
        return []
    fragments: list[ExtractedFragment] = []
    for p_idx, (p_start, _p_end, para_text) in enumerate(_split_paragraphs_with_spans(text)):
        for s_idx, (s_start, _s_end, sent_text) in enumerate(_split_sentences_with_spans(para_text)):
            masked_sent = _mask_scaffolding(sent_text)
            pos = 0
            for delim in _SPLIT_DELIM_RE.finditer(masked_sent):
                chunk = masked_sent[pos : delim.start()]
                if chunk:
                    cleaned_raw = _strip_edge_punctuation(chunk)
                    if cleaned_raw and _HAS_CONTENT_CHAR_RE.search(cleaned_raw):
                        norm = _strip_edge_punctuation(normalize_fragment_unicode(cleaned_raw))
                        if norm and _HAS_CONTENT_CHAR_RE.search(norm):
                            inner_off = sent_text.find(cleaned_raw, pos)
                            abs_start = p_start + s_start + (inner_off if inner_off >= 0 else pos)
                            fragments.append(
                                ExtractedFragment(
                                    raw=cleaned_raw,
                                    normalized=norm,
                                    paragraph_index=p_idx,
                                    sentence_index=s_idx,
                                    start_offset=abs_start,
                                    end_offset=abs_start + len(cleaned_raw),
                                    sentence_text=sent_text,
                                    paragraph_text=para_text,
                                )
                            )
                pos = delim.end()
            if pos < len(masked_sent):
                chunk = masked_sent[pos:]
                cleaned_raw = _strip_edge_punctuation(chunk)
                if cleaned_raw and _HAS_CONTENT_CHAR_RE.search(cleaned_raw):
                    norm = _strip_edge_punctuation(normalize_fragment_unicode(cleaned_raw))
                    if norm and _HAS_CONTENT_CHAR_RE.search(norm):
                        inner_off = sent_text.find(cleaned_raw, pos)
                        abs_start = p_start + s_start + (inner_off if inner_off >= 0 else pos)
                        fragments.append(
                            ExtractedFragment(
                                raw=cleaned_raw,
                                normalized=norm,
                                paragraph_index=p_idx,
                                sentence_index=s_idx,
                                start_offset=abs_start,
                                end_offset=abs_start + len(cleaned_raw),
                                sentence_text=sent_text,
                                paragraph_text=para_text,
                            )
                        )
    return fragments


@dataclass
class PaperProvenanceIndex:
    source_sha256: str
    raw_tokens: set[str] = field(default_factory=set)
    normalized_tokens: set[str] = field(default_factory=set)
    evidence: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    page_count: int = 0

    def lookup(self, fragment: ExtractedFragment) -> list[dict[str, Any]] | None:
        """Exact whole-fragment membership check (never substring matching)."""
        if fragment.raw in self.raw_tokens:
            return self.evidence.get(fragment.raw, [])
        if fragment.normalized in self.normalized_tokens:
            return self.evidence.get(fragment.normalized, [])
        return None


def build_paper_provenance_index(
    full_text: str,
    *,
    source_sha256: str = "",
    extra_verified_texts: list[str] | None = None,
    max_evidence_per_token: int = 5,
) -> PaperProvenanceIndex:
    """Build a per-paper, exact-token provenance index with page and snippet metadata."""
    sha = source_sha256 or hashlib.sha256((full_text or "").encode("utf-8")).hexdigest()
    index = PaperProvenanceIndex(source_sha256=sha)

    def _index_line(line_text: str, page_num: int | None, line_num: int) -> None:
        masked = _mask_scaffolding(line_text)
        snippet = line_text.strip()[:180]
        for raw_piece in _SPLIT_DELIM_RE.split(masked):
            cleaned_raw = _strip_edge_punctuation(raw_piece)
            if not cleaned_raw or not _HAS_CONTENT_CHAR_RE.search(cleaned_raw):
                continue
            norm = _strip_edge_punctuation(normalize_fragment_unicode(cleaned_raw))
            if not norm or not _HAS_CONTENT_CHAR_RE.search(norm):
                continue
            index.raw_tokens.add(cleaned_raw)
            index.normalized_tokens.add(norm)
            for key in {cleaned_raw, norm}:
                locs = index.evidence.setdefault(key, [])
                if len(locs) < max_evidence_per_token:
                    locs.append({
                        "page_number": page_num,
                        "line_number": line_num,
                        "snippet": snippet,
                    })

    current_page: int | None = None
    seen_pages: set[int] = set()
    for lineno, raw_line in enumerate((full_text or "").splitlines(), 1):
        pm = _PAGE_MARKER_RE.match(raw_line)
        if pm:
            current_page = int(pm.group(1))
            seen_pages.add(current_page)
            continue
        _index_line(raw_line, current_page, lineno)

    for extra_idx, extra_text in enumerate(extra_verified_texts or [], 1):
        for lineno, raw_line in enumerate((extra_text or "").splitlines(), 1):
            _index_line(raw_line, None, lineno)

    index.page_count = len(seen_pages)
    return index


@dataclass
class SemanticUnitReviewInput:
    unit_id: str
    paragraph_index: int
    sentence_index: int
    target_sentence: str
    target_paragraph: str
    prev_sentence: str
    next_sentence: str
    unmatched_fragments: list[ExtractedFragment]


@dataclass
class ProvenanceGateResult:
    gate_version: str
    status: str  # "PASS" | "PROVENANCE_UNVERIFIED"
    final_translated_text: str
    source_sha256: str
    input_translation_sha256: str
    final_translation_sha256: str
    matched_count: int
    unmatched_fragments: list[dict[str, Any]] = field(default_factory=list)
    vision_reviews: list[dict[str, Any]] = field(default_factory=list)
    unverified_units: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    modified: bool = False

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "gate_version": self.gate_version,
            "status": self.status,
            "source_sha256": self.source_sha256,
            "input_translation_sha256": self.input_translation_sha256,
            "final_translation_sha256": self.final_translation_sha256,
            "matched_count": self.matched_count,
            "unmatched_count": len(self.unmatched_fragments),
            "unmatched_fragments": list(self.unmatched_fragments),
            "vision_reviews": list(self.vision_reviews),
            "unverified_units": list(self.unverified_units),
            "warnings": list(self.warnings),
            "modified": self.modified,
        }


def _group_unmatched_into_units(
    translated_text: str,
    unmatched: list[ExtractedFragment],
) -> list[SemanticUnitReviewInput]:
    """Aggregate unmatched fragments by (paragraph_index, sentence_index)."""
    para_sentences: dict[int, list[str]] = {}
    for p_idx, (_ps, _pe, p_txt) in enumerate(_split_paragraphs_with_spans(translated_text)):
        para_sentences[p_idx] = [s_txt.strip() for _, _, s_txt in _split_sentences_with_spans(p_txt)]

    grouped: dict[tuple[int, int], list[ExtractedFragment]] = {}
    for frag in unmatched:
        grouped.setdefault((frag.paragraph_index, frag.sentence_index), []).append(frag)

    units: list[SemanticUnitReviewInput] = []
    for (p_idx, s_idx), frags in sorted(grouped.items()):
        sents = para_sentences.get(p_idx, [])
        prev_s = sents[s_idx - 1] if 0 <= s_idx - 1 < len(sents) else ""
        next_s = sents[s_idx + 1] if 0 <= s_idx + 1 < len(sents) else ""
        first = frags[0]
        units.append(
            SemanticUnitReviewInput(
                unit_id=f"p{p_idx}_s{s_idx}",
                paragraph_index=p_idx,
                sentence_index=s_idx,
                target_sentence=first.sentence_text.strip(),
                target_paragraph=first.paragraph_text.strip(),
                prev_sentence=prev_s,
                next_sentence=next_s,
                unmatched_fragments=frags,
            )
        )
    return units


def _passes_independent_revision_checks(
    revised_text: str,
    *,
    source_chunk: str = "",
    allow_empty: bool = False,
) -> tuple[bool, str]:
    """Run independent structural checks (Chinese presence, DOI, untranslated prose) on LLM revision."""
    cleaned = (revised_text or "").strip()
    if not cleaned:
        return (True, "EMPTY_DISCARD_ALLOWED") if allow_empty else (False, "EMPTY_REVISION")
    if not re.search(r"[\u4e00-\u9fff]", cleaned):
        return False, "NO_CHINESE_IN_REVISION"
    from scripts.translation_validator import validate_translation_chunk

    val = validate_translation_chunk(source_chunk or cleaned, cleaned, provenance_mode=True)
    if not val.is_valid:
        return False, f"INDEPENDENT_CHECK_{val.reason_code}"
    return True, "OK"


def _apply_unit_revision(
    text: str,
    unit: SemanticUnitReviewInput,
    revised_text: str,
) -> tuple[str, bool]:
    """Replace the exact complete sentence (or paragraph) without mechanical token deletion."""
    para_spans = _split_paragraphs_with_spans(text)
    if not (0 <= unit.paragraph_index < len(para_spans)):
        return text, False
    p_start, p_end, para_raw = para_spans[unit.paragraph_index]
    sent_spans = _split_sentences_with_spans(para_raw)

    # Check if LLM rewrote the entire paragraph vs single sentence.
    if revised_text and len(sent_spans) > 1 and len(revised_text) > len(unit.target_sentence) * 1.6:
        new_para = revised_text.strip()
        return text[:p_start] + new_para + text[p_end:], True

    if 0 <= unit.sentence_index < len(sent_spans) and sent_spans[unit.sentence_index][2].strip() == unit.target_sentence:
        s_start, s_end, _ = sent_spans[unit.sentence_index]
        replacement = revised_text.strip()
        if not replacement:
            new_para = (para_raw[:s_start].rstrip() + " " + para_raw[s_end:].lstrip()).strip()
        else:
            lead_ws = para_raw[s_start : s_start + (len(para_raw[s_start:s_end]) - len(para_raw[s_start:s_end].lstrip()))]
            trail_ws = para_raw[s_end - (len(para_raw[s_start:s_end]) - len(para_raw[s_start:s_end].rstrip())) : s_end]
            new_para = para_raw[:s_start] + lead_ws + replacement + trail_ws + para_raw[s_end:]
        new_text = text[:p_start] + new_para + text[p_end:]
        return re.sub(r"\n{3,}", "\n\n", new_text).strip() + ("\n" if text.endswith("\n") else ""), True

    if unit.target_sentence and unit.target_sentence in para_raw:
        new_para = para_raw.replace(unit.target_sentence, revised_text.strip(), 1).strip()
        new_text = text[:p_start] + new_para + text[p_end:]
        return re.sub(r"\n{3,}", "\n\n", new_text).strip() + ("\n" if text.endswith("\n") else ""), True

    if unit.target_sentence and unit.target_sentence in text:
        return text.replace(unit.target_sentence, revised_text.strip(), 1), True
    return text, False


def run_provenance_gate(
    *,
    source_chunk: str,
    translated_text: str,
    paper_index: PaperProvenanceIndex,
    vision_reviewer: Callable[[SemanticUnitReviewInput], dict[str, Any]] | None = None,
    max_units: int = DEFAULT_MAX_UNITS_PER_CHUNK,
    chunk_budget_seconds: float = DEFAULT_CHUNK_BUDGET_SECONDS,
) -> ProvenanceGateResult:
    """Execute Layer 1 full-text provenance matching and bounded Layer 2 vision review."""
    in_sha = hashlib.sha256((translated_text or "").encode("utf-8")).hexdigest()
    fragments = extract_non_han_fragments(translated_text)

    matched_count = 0
    unmatched: list[ExtractedFragment] = []
    for frag in fragments:
        if paper_index.lookup(frag) is not None:
            matched_count += 1
        else:
            unmatched.append(frag)

    unmatched_records = [
        {
            "raw": f.raw,
            "normalized": f.normalized,
            "paragraph_index": f.paragraph_index,
            "sentence_index": f.sentence_index,
            "sentence_text": f.sentence_text.strip(),
        }
        for f in unmatched
    ]

    if not unmatched:
        return ProvenanceGateResult(
            gate_version=PROVENANCE_GATE_VERSION,
            status="PASS",
            final_translated_text=translated_text,
            source_sha256=paper_index.source_sha256,
            input_translation_sha256=in_sha,
            final_translation_sha256=in_sha,
            matched_count=matched_count,
            unmatched_fragments=[],
        )

    units = _group_unmatched_into_units(translated_text, unmatched)
    current_text = translated_text
    reviews: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    warnings: list[str] = []
    modified = False
    t0 = time.monotonic()

    for idx_u, unit in enumerate(units):
        tokens = [f.raw for f in unit.unmatched_fragments]
        if idx_u >= max_units:
            reason = f"UNIT_CAP_EXCEEDED({max_units})"
            unverified.append({"unit_id": unit.unit_id, "tokens": tokens, "reason": reason})
            warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {reason} tokens={tokens}")
            continue

        if (time.monotonic() - t0) >= chunk_budget_seconds:
            reason = f"CHUNK_BUDGET_EXCEEDED({chunk_budget_seconds}s)"
            unverified.append({"unit_id": unit.unit_id, "tokens": tokens, "reason": reason})
            warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {reason} tokens={tokens}")
            continue

        if vision_reviewer is None:
            reason = "VISION_REVIEWER_UNAVAILABLE"
            unverified.append({"unit_id": unit.unit_id, "tokens": tokens, "reason": reason})
            warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {reason} tokens={tokens}")
            continue

        try:
            verdict = vision_reviewer(unit) or {}
        except Exception as exc:
            verdict = {
                "decision": "UNVERIFIED",
                "unverified_reason": f"REVIEW_EXCEPTION:{type(exc).__name__}:{str(exc)[:120]}",
                "evidence_source": "vision_model_reported",
            }

        decision = str(verdict.get("decision") or "UNVERIFIED").strip().upper()
        evidence_quote = str(verdict.get("evidence_quote") or "").strip()
        page_numbers = list(verdict.get("page_numbers") or [])
        model_id = verdict.get("model_id")
        reason_text = str(verdict.get("reason") or verdict.get("unverified_reason") or "")

        if decision == "PASS":
            reviews.append({
                "unit_id": unit.unit_id,
                "tokens": tokens,
                "decision": "PASS",
                "page_numbers": page_numbers,
                "evidence_quote": evidence_quote,
                "evidence_source": "vision_model_reported",
                "model_id": model_id,
                "reason": reason_text,
            })
            continue

        if decision in {"MODIFY", "DISCARD"}:
            revised = str(verdict.get("revised_text") or "")
            allow_empty = decision == "DISCARD"
            chk_ok, chk_reason = _passes_independent_revision_checks(
                revised,
                source_chunk="",  # Revised unit may legitimately be shorter than full chunk
                allow_empty=allow_empty,
            )
            if not chk_ok:
                fail_reason = f"REVISION_FAILED_{chk_reason}"
                unverified.append({"unit_id": unit.unit_id, "tokens": tokens, "reason": fail_reason})
                warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {fail_reason}")
                reviews.append({
                    "unit_id": unit.unit_id,
                    "tokens": tokens,
                    "decision": "UNVERIFIED",
                    "raw_model_decision": decision,
                    "page_numbers": page_numbers,
                    "evidence_quote": evidence_quote,
                    "evidence_source": "vision_model_reported",
                    "model_id": model_id,
                    "reason": fail_reason,
                })
                continue

            updated_text, applied = _apply_unit_revision(current_text, unit, revised)
            if not applied:
                fail_reason = "REVISION_SPAN_NOT_APPLIED"
                unverified.append({"unit_id": unit.unit_id, "tokens": tokens, "reason": fail_reason})
                warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {fail_reason}")
                continue

            current_text = updated_text
            modified = True
            reviews.append({
                "unit_id": unit.unit_id,
                "tokens": tokens,
                "decision": decision,
                "page_numbers": page_numbers,
                "evidence_quote": evidence_quote,
                "evidence_source": "vision_model_reported",
                "model_id": model_id,
                "reason": reason_text,
                "revised_text": revised,
            })
            continue

        # Safe fallback: preserve original text and mark UNVERIFIED
        unv_reason = str(verdict.get("unverified_reason") or reason_text or "UNVERIFIED")
        unverified.append({
            "unit_id": unit.unit_id,
            "tokens": tokens,
            "reason": unv_reason,
            "page_numbers": page_numbers,
        })
        warnings.append(f"PROVENANCE_UNVERIFIED[{unit.unit_id}]: {unv_reason} tokens={tokens}")
        reviews.append({
            "unit_id": unit.unit_id,
            "tokens": tokens,
            "decision": "UNVERIFIED",
            "page_numbers": page_numbers,
            "evidence_quote": evidence_quote,
            "evidence_source": "vision_model_reported",
            "model_id": model_id,
            "reason": unv_reason,
        })

    final_sha = hashlib.sha256((current_text or "").encode("utf-8")).hexdigest()
    status = "PROVENANCE_UNVERIFIED" if unverified else "PASS"
    return ProvenanceGateResult(
        gate_version=PROVENANCE_GATE_VERSION,
        status=status,
        final_translated_text=current_text,
        source_sha256=paper_index.source_sha256,
        input_translation_sha256=in_sha,
        final_translation_sha256=final_sha,
        matched_count=matched_count,
        unmatched_fragments=unmatched_records,
        vision_reviews=reviews,
        unverified_units=unverified,
        warnings=warnings,
        modified=modified,
    )
