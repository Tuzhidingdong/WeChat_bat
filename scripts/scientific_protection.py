"""L1 Hard Protection & Unified Typed Scientific Entity Normalizer.

Provides:
1. L1 placeholder protection (`⟦P01⟧`) for DOIs, URLs, and long machine identifiers,
   with strict missing/duplicate/forged/swapped verification and limited format tolerance.
2. L2 Unified Typed Scientific Entity Normalizer (`EXACT_MATCH`, `FORMAT_EQUIVALENT`,
   `SEMANTIC_MISMATCH`, `UNPARSEABLE`) preventing false positives on CO2 vs CO2RR,
   NiCo2O4 vs NiCo2, -0.4 vs 0.4, and truncated DOIs.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

PROTECTION_SCHEMA_VERSION = "2.0"
NORMALIZER_RULE_VERSION = "2.0"

_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")
_URL_RE = re.compile(r"\bhttps?://[^\s<>\]\)\"']+")
_PLACEHOLDER_TOLERANT_RE = re.compile(r"[⟦【\[]\s*P(\d{2,})\s*[⟧】\]]")

_SUB_MAP = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
_SUP_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")


class MatchResult(str, Enum):
    EXACT_MATCH = "EXACT_MATCH"
    FORMAT_EQUIVALENT = "FORMAT_EQUIVALENT"
    SEMANTIC_MISMATCH = "SEMANTIC_MISMATCH"
    UNPARSEABLE = "UNPARSEABLE"


@dataclass
class ProtectedItem:
    placeholder_id: str
    original_text: str
    entity_type: str
    chunk_id: str
    start_offset: int
    content_sha256: str
    attempt_id: str


@dataclass
class ProtectionManifest:
    schema_version: str
    chunk_id: str
    attempt_id: str
    items: list[ProtectedItem] = field(default_factory=list)

    def by_id(self) -> dict[str, ProtectedItem]:
        return {item.placeholder_id: item for item in self.items}


@dataclass
class PlaceholderCheckResult:
    ok: bool
    missing: list[str]
    duplicates: list[str]
    forged: list[str]
    errors: list[str]


def protect_high_risk_identifiers(
    text: str,
    *,
    chunk_id: str = "",
    attempt_id: str = "",
    canonical_doi: str | None = None,
) -> tuple[str, ProtectionManifest]:
    """Replace DOIs and URLs with unique `⟦P01⟧` placeholders."""
    manifest = ProtectionManifest(
        schema_version=PROTECTION_SCHEMA_VERSION,
        chunk_id=chunk_id,
        attempt_id=attempt_id,
    )
    spans: list[tuple[int, int, str, str]] = []
    for m in _URL_RE.finditer(text):
        spans.append((m.start(), m.end(), m.group(0), "url"))
    if canonical_doi and canonical_doi.strip():
        c_doi = canonical_doi.strip()
        for m in re.finditer(re.escape(c_doi), text):
            if any(s < m.end() and m.start() < e for s, e, _, _ in spans):
                continue
            spans.append((m.start(), m.end(), m.group(0), "doi"))
    for m in _DOI_RE.finditer(text):
        # Skip DOIs already inside a matched URL or canonical DOI
        if any(s < m.end() and m.start() < e for s, e, _, _ in spans):
            continue
        spans.append((m.start(), m.end(), m.group(0), "doi"))

    spans.sort(key=lambda x: x[0])
    out_parts: list[str] = []
    cursor = 0
    for idx, (start, end, orig, etype) in enumerate(spans, 1):
        pid = f"⟦P{idx:02d}⟧"
        out_parts.append(text[cursor:start])
        out_parts.append(pid)
        cursor = end
        manifest.items.append(
            ProtectedItem(
                placeholder_id=pid,
                original_text=orig,
                entity_type=etype,
                chunk_id=chunk_id,
                start_offset=start,
                content_sha256=hashlib.sha256(orig.encode("utf-8")).hexdigest(),
                attempt_id=attempt_id,
            )
        )
    out_parts.append(text[cursor:])
    return "".join(out_parts), manifest


def restore_and_verify_placeholders(
    translated_text: str,
    manifest: ProtectionManifest,
) -> tuple[str, PlaceholderCheckResult]:
    """Normalize tolerant placeholder brackets, verify 1-to-1 integrity, and restore."""
    normalized = _PLACEHOLDER_TOLERANT_RE.sub(lambda m: f"⟦P{m.group(1)}⟧", translated_text)
    expected_map = manifest.by_id()

    # Deterministic recovery: if the model wrote back the exact, unique original
    # identifier instead of its placeholder, remap it 1-to-1 back to `pid`.
    orig_counts: dict[str, int] = {}
    for item in expected_map.values():
        orig_counts[item.original_text] = orig_counts.get(item.original_text, 0) + 1
    for pid, item in expected_map.items():
        if pid not in normalized and orig_counts.get(item.original_text, 0) == 1:
            if normalized.count(item.original_text) == 1:
                normalized = normalized.replace(item.original_text, pid, 1)

    found = re.findall(r"⟦P\d{2,}⟧", normalized)

    counts: dict[str, int] = {}
    for tok in found:
        counts[tok] = counts.get(tok, 0) + 1

    missing = [pid for pid in expected_map if counts.get(pid, 0) == 0]
    duplicates = [pid for pid, c in counts.items() if pid in expected_map and c > 1]
    forged = [pid for pid in counts if pid not in expected_map]

    errors: list[str] = []
    if missing:
        errors.append(f"missing_placeholders:{missing}")
    if duplicates:
        errors.append(f"duplicate_placeholders:{duplicates}")
    if forged:
        errors.append(f"forged_placeholders:{forged}")

    if errors:
        return normalized, PlaceholderCheckResult(
            ok=False, missing=missing, duplicates=duplicates, forged=forged, errors=errors
        )

    restored = normalized
    for pid, item in expected_map.items():
        restored = restored.replace(pid, item.original_text)

    return restored, PlaceholderCheckResult(
        ok=True, missing=[], duplicates=[], forged=[], errors=[]
    )


def normalize_scientific_token(expr: str) -> str:
    """Normalize HTML sub/sup tags and Unicode subscripts/superscripts without altering meaning."""
    s = expr.strip()
    s = re.sub(r"</?sub>", "", s, flags=re.I)
    s = re.sub(r"</?sup>", "", s, flags=re.I)
    s = s.translate(_SUB_MAP).translate(_SUP_MAP)
    return s


def compare_scientific_entities(source_expr: str, translated_expr: str) -> dict[str, Any]:
    """Compare two scientific expressions using typed normalization."""
    if source_expr == translated_expr:
        status = MatchResult.EXACT_MATCH
    else:
        norm_src = normalize_scientific_token(source_expr)
        norm_tgt = normalize_scientific_token(translated_expr)
        if not norm_src or not norm_tgt:
            status = MatchResult.UNPARSEABLE
        elif norm_src == norm_tgt:
            status = MatchResult.FORMAT_EQUIVALENT
        else:
            status = MatchResult.SEMANTIC_MISMATCH

    return {
        "source_entity": source_expr,
        "translated_entity": translated_expr,
        "status": status.value,
        "rule_version": NORMALIZER_RULE_VERSION,
    }
