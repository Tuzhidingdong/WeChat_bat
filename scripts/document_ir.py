"""Minimal Document IR & L0 Structural Bypass for WeChat translation pipeline.

Classifies extracted paper blocks into typed DocumentBlock records before chunking,
ensuring REFERENCES and standalone EQUATION blocks are bypassed at L0 while
Author Contributions, Acknowledgements, Funding, Data Availability, and
Conflict of Interest remain translatable.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

DOC_CLASSIFICATION_VERSION = "2.0"
CHUNKER_VERSION = "2.0"


class BlockType(str, Enum):
    TITLE = "TITLE"
    ABSTRACT = "ABSTRACT"
    BODY_PROSE = "BODY_PROSE"
    SECTION_HEADING = "SECTION_HEADING"
    FIGURE_CAPTION = "FIGURE_CAPTION"
    TABLE = "TABLE"
    EQUATION = "EQUATION"
    REFERENCES = "REFERENCES"
    AUTHOR_CONTRIBUTIONS = "AUTHOR_CONTRIBUTIONS"
    ACKNOWLEDGEMENTS = "ACKNOWLEDGEMENTS"
    FUNDING = "FUNDING"
    DATA_AVAILABILITY = "DATA_AVAILABILITY"
    CONFLICT_OF_INTEREST = "CONFLICT_OF_INTEREST"
    APPENDIX = "APPENDIX"
    UNCLASSIFIED = "UNCLASSIFIED"


BYPASS_BLOCK_TYPES = frozenset({BlockType.REFERENCES, BlockType.EQUATION})

_HEADING_PATTERNS: list[tuple[re.Pattern[str], BlockType, str]] = [
    (re.compile(r"^\s*(?:#+\s*)?(?:references|bibliography|literature\s+cited)\s*$", re.I), BlockType.REFERENCES, "explicit_references_heading"),
    (re.compile(r"^\s*(?:#+\s*)?author\s+contributions?\s*$", re.I), BlockType.AUTHOR_CONTRIBUTIONS, "explicit_author_contributions_heading"),
    (re.compile(r"^\s*(?:#+\s*)?acknowledg(?:e)?ments?\s*$", re.I), BlockType.ACKNOWLEDGEMENTS, "explicit_acknowledgements_heading"),
    (re.compile(r"^\s*(?:#+\s*)?(?:funding|financial\s+support)\s*$", re.I), BlockType.FUNDING, "explicit_funding_heading"),
    (re.compile(r"^\s*(?:#+\s*)?data\s+availability(?:\s+statement)?\s*$", re.I), BlockType.DATA_AVAILABILITY, "explicit_data_availability_heading"),
    (re.compile(r"^\s*(?:#+\s*)?(?:conflict|competing)\s+of\s+interests?\s*$", re.I), BlockType.CONFLICT_OF_INTEREST, "explicit_coi_heading"),
    (re.compile(r"^\s*(?:#+\s*)?(?:supporting\s+information|supplementary\s+(?:material|information|data|notes?|methods?|text)|appendix)\b", re.I), BlockType.APPENDIX, "explicit_appendix_heading"),
    (re.compile(r"^\s*(?:#+\s*)?S\.\s*\d+\b", re.I), BlockType.SECTION_HEADING, "explicit_supplementary_section_heading"),
    (re.compile(r"^\s*(?:#+\s*)?abstract\s*:?\s*$", re.I), BlockType.ABSTRACT, "explicit_abstract_heading"),
    (
        re.compile(
            r"^\s*(?:#+\s*)?(?:online\s+|materials\s+and\s+|computational\s+|theoretical\s+|experimental\s+)?"
            r"(?:methods?|methodology|experimental(?:\s+(?:section|procedures?))?|extended\s+data(?:\s+(?:figures?|tables?))?)\s*:?\s*$",
            re.I,
        ),
        BlockType.SECTION_HEADING,
        "explicit_methods_heading",
    ),
    (
        re.compile(
            r"^\s*(?:#+\s*)?(?:sample\s+preparation|materials(?:\s+and\s+methods)?|synthesis|fabrication|"
            r"device\s+fabrication|characteri[sz]ation|electron\s+microscopy|electrochemical\s+measurements?|"
            r"computational\s+(?:details|methods?)|simulation\s+details|theoretical\s+(?:methods?|details)|"
            r"experimental\s+(?:details|procedures?|setup))\s*:\s+",
            re.I,
        ),
        BlockType.BODY_PROSE,
        "explicit_methods_subsection",
    ),
]

_REF_LINE_RE = re.compile(
    r"^\s*(?:\[\d+\]|\d+\.\s+[A-Z]\.|[A-Z]\.\s+[A-Z][a-z]+,).*?(?:10\.\d{4,9}/|\(\d{4}\)|et\s+al\.)",
    re.M,
)
_STANDALONE_EQ_RE = re.compile(r"^\s*\$\$[\s\S]+?\$\$\s*$|^\s*\\\[[\s\S]+?\\\]\s*$")
_FIGURE_CAP_RE = re.compile(r"^\s*(?:Figure|Fig\.)\s+\d+[A-Za-z]?[.:]\s+", re.I)


@dataclass
class DocumentBlock:
    block_id: str
    block_type: BlockType
    content: str
    order: int
    source_file: str
    page: int | None
    content_sha256: str
    classification_reason: str
    confidence: float

    @property
    def bypass_translation(self) -> bool:
        return self.block_type in BYPASS_BLOCK_TYPES

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["block_type"] = self.block_type.value
        d["bypass_translation"] = self.bypass_translation
        return d


def ir_version_metadata() -> dict[str, str]:
    return {
        "document_classification_version": DOC_CLASSIFICATION_VERSION,
        "chunker_version": CHUNKER_VERSION,
    }


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def classify_and_build_ir(
    text: str,
    *,
    source_file: str = "full_text_extracted.md",
) -> list[DocumentBlock]:
    """Split extracted document text into paragraphs and classify each into a DocumentBlock."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    blocks: list[DocumentBlock] = []
    current_section: BlockType | None = None

    for idx, para in enumerate(paragraphs):
        first_line = para.splitlines()[0].strip()
        btype: BlockType | None = None
        reason = "default_body_prose"
        conf = 0.85

        for pat, target_type, pat_reason in _HEADING_PATTERNS:
            if pat.match(first_line):
                current_section = target_type
                btype = target_type
                reason = pat_reason
                conf = 0.98
                break

        if btype is None:
            if current_section in {
                BlockType.REFERENCES,
                BlockType.AUTHOR_CONTRIBUTIONS,
                BlockType.ACKNOWLEDGEMENTS,
                BlockType.FUNDING,
                BlockType.DATA_AVAILABILITY,
                BlockType.CONFLICT_OF_INTEREST,
            }:
                btype = current_section
                reason = f"inherited_section:{current_section.value}"
                conf = 0.95
            elif _STANDALONE_EQ_RE.match(para):
                btype = BlockType.EQUATION
                reason = "standalone_equation_block"
                conf = 0.95
            elif _FIGURE_CAP_RE.match(para):
                btype = BlockType.FIGURE_CAPTION
                reason = "figure_caption_prefix"
                conf = 0.92
            elif len(_REF_LINE_RE.findall(para)) >= 2 or (idx >= len(paragraphs) * 0.7 and _REF_LINE_RE.search(para) and "10." in para):
                btype = BlockType.REFERENCES
                current_section = BlockType.REFERENCES
                reason = "heuristic_reference_list_no_header"
                conf = 0.88
            else:
                btype = BlockType.BODY_PROSE
                reason = "body_prose"
                conf = 0.85

        h = _sha256_text(para)
        blocks.append(
            DocumentBlock(
                block_id=f"blk_{idx:04d}_{h[:10]}",
                block_type=btype,
                content=para,
                order=idx,
                source_file=source_file,
                page=None,
                content_sha256=h,
                classification_reason=reason,
                confidence=conf,
            )
        )

    return blocks


def partition_for_chunking(
    blocks: list[DocumentBlock],
) -> tuple[list[DocumentBlock], list[DocumentBlock]]:
    """Return (translatable_blocks, bypassed_blocks)."""
    translatable = [b for b in blocks if not b.bypass_translation]
    bypassed = [b for b in blocks if b.bypass_translation]
    return translatable, bypassed
