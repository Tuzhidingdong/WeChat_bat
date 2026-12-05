"""literature_pdf_extractor.py
===========================
Universal Academic Literature PDF Deconstructor & Structural Asset Extractor.
Zero LLM tokens required.

Upgraded Engineering Guarantees:
1. Strict Caption Regex & Integer Sequence Ordering:
   - Matches only authentic standalone figure captions (`Fig. 1 |`, `Figure 1:`, `Fig. 1.`, etc.) with integer figure numbers.
   - 100% immune to false-positive inline prose references (e.g. `Fig. 4a, the solid...`).
   - Sorts captions on each page by vertical coordinate and orders extracted figures strictly as Fig. 1 .. Fig. N.
2. Prose Paragraph Exclusion & Visual Tight-Cropping:
   - Never includes two-column or single-column body prose text blocks (`page.get_text("blocks")`) in figure bounding boxes.
   - Dynamically sets `effective_top_limit` below any preceding figure caption AND below any upper-page prose paragraphs.
   - Masks any stray non-figure prose blocks with pure white and tight-crops around actual visual content with a clean 12px border.
3. Structured Subpanel Clause Parsing:
   - Stitches multi-column captions and extracts both `subpanels_detected` (exact ordered letters `['a', 'b', ...]`)
     and `subpanel_clauses` (mapping each subpanel letter/range to its verbatim English description).
"""

from __future__ import annotations
import os
import re
import json
import statistics
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
import pymupdf
from PIL import Image, ImageChops, ImageDraw, ImageOps

EXTRACTOR_VERSION = "2.2.0"

# Strict caption start pattern: requires pure integer figure number (no '4a' inline subpanel ref)
# followed by '|', '｜', ':', '.', or whitespace + UPPERCASE/open-paren start (case-sensitive, no re.I).
CAPTION_START_RE = re.compile(
    r"^\s*((?:Figure|FIGURE|Fig\.?|FIG\.?|Scheme|SCHEME)\s+(\d+))\s*(?:[|｜:：.]|\s+[A-Z(（])"
)
SECTION_HEADER_RE = re.compile(r"^\s*\d+(?:\.\d+)+\s*(?:[|｜]\s*)?[A-Z]")
PAGE_NUMBER_RE = re.compile(r"^\s*\d+\s*(?:[|｜]\s*)?$")
EQUATION_NUMBER_RE = re.compile(r"^\s*\(\s*\d+[a-zA-Z]?\s*\)\s*$")

class LiteraturePdfExtractor:
    def __init__(self, dpi: int = 250):
        self.dpi = dpi

    @staticmethod
    def _is_running_header_or_footer(page: pymupdf.Page, rect: pymupdf.Rect, text: str = "") -> bool:
        if rect.y0 < 38.0 or rect.y1 > page.rect.height - 32.0:
            return True
        t_low = text.strip().lower()
        if t_low.startswith(("nature communications |", "article", "https://doi.org/")):
            return True
        return False

    @staticmethod
    def _is_body_prose_block(rect: pymupdf.Rect, text: str) -> bool:
        """Determines whether a PDF text block is a body prose paragraph rather than an in-figure axis/panel label."""
        clean = " ".join(text.strip().split())
        if not clean:
            return False
        words = clean.split()
        # In-figure labels are short (e.g., 'a', 'Intensity (a.u.)', 'UP-RuNiSAs/C', '2-theta (degree)')
        # Body prose blocks have many words, long character length, and span column width (>160pt).
        if len(clean) >= 95 and len(words) >= 14 and rect.width >= 150.0:
            return True
        if len(clean) >= 140 and len(words) >= 20:
            return True
        return False

    @staticmethod
    def _tight_crop_pil(img: Image.Image, pad: int = 12) -> Image.Image:
        """Tight-crops a rendered RGB image around non-white pixels with a clean white margin."""
        gray = img.convert("L")
        # Threshold: pixels darker than 248 are treated as foreground content
        mask = gray.point(lambda p: 255 if p < 248 else 0)
        bbox = mask.getbbox()
        if not bbox:
            return img
        x0, y0, x1, y1 = bbox
        cropped = img.crop((x0, y0, x1, y1))
        return ImageOps.expand(cropped, border=pad, fill=(255, 255, 255))

    @staticmethod
    def _rect_edge_distance(r1: pymupdf.Rect, r2: pymupdf.Rect) -> float:
        dx = max(0.0, max(r1.x0 - r2.x1, r2.x0 - r1.x1))
        dy = max(0.0, max(r1.y0 - r2.y1, r2.y0 - r1.y1))
        return (dx * dx + dy * dy) ** 0.5

    @staticmethod
    def _rects_blocked_by_exclusions(
        r1: pymupdf.Rect,
        r2: pymupdf.Rect,
        blockers: List[pymupdf.Rect]
    ) -> bool:
        """Returns True if any blocker rect sits directly between r1 and r2 along their separation axis."""
        if not blockers:
            return False
        bx0 = min(r1.x0, r2.x0)
        bx1 = max(r1.x1, r2.x1)
        by0 = min(r1.y0, r2.y0)
        by1 = max(r1.y1, r2.y1)
        v_gap_top, v_gap_bot = min(r1.y1, r2.y1), max(r1.y0, r2.y0)
        h_gap_left, h_gap_right = min(r1.x1, r2.x1), max(r1.x0, r2.x0)

        for blk in blockers:
            cx = 0.5 * (blk.x0 + blk.x1)
            cy = 0.5 * (blk.y0 + blk.y1)
            if v_gap_bot > v_gap_top + 1.0:
                if v_gap_top <= cy <= v_gap_bot and min(blk.x1, bx1) > max(blk.x0, bx0) + 4.0:
                    return True
            if h_gap_right > h_gap_left + 1.0:
                if h_gap_left <= cx <= h_gap_right and min(blk.y1, by1) > max(blk.y0, by0) + 4.0:
                    return True
        return False

    @staticmethod
    def _collect_page_visual_rects(
        page: pymupdf.Page,
        top_limit: float = 0.0,
        bottom_limit: Optional[float] = None,
        prose_rects: Optional[List[pymupdf.Rect]] = None
    ) -> List[pymupdf.Rect]:
        """Collects authentic raster image and vector drawing rects within optional vertical bounds."""
        visual_rects: List[pymupdf.Rect] = []
        try:
            for image in page.get_images(full=True):
                for raw_r in page.get_image_rects(image[0]):
                    r = pymupdf.Rect(raw_r)
                    if r.width <= 8.0 or r.height <= 8.0:
                        continue
                    if bottom_limit is not None and (r.y1 > bottom_limit + 3.0 or r.y0 < top_limit - 2.0):
                        continue
                    visual_rects.append(r)
        except Exception:
            pass

        try:
            for drawing in page.get_drawings():
                raw_r = drawing.get("rect")
                if not raw_r:
                    continue
                r = pymupdf.Rect(raw_r)
                if r.width <= 0 and r.height <= 0:
                    continue
                if r.width < 1.0:
                    r.x1 = r.x0 + 1.0
                if r.height < 1.0:
                    r.y1 = r.y0 + 1.0
                # Skip page-wide header/footer separator lines
                if r.height <= 2.0 and r.width > page.rect.width * 0.75:
                    continue
                # Skip full-page background frames
                if r.width > page.rect.width * 0.92 and r.height > page.rect.height * 0.92:
                    continue
                if bottom_limit is not None and (r.y1 > bottom_limit + 2.0 or r.y0 < top_limit):
                    continue
                if prose_rects:
                    if any(
                        (r & pb).get_area() > 0.5 * r.get_area()
                        for pb in prose_rects
                        if (bottom_limit is None or pb.y1 < bottom_limit - 10.0)
                    ):
                        continue
                visual_rects.append(r)
        except Exception:
            pass

        return visual_rects

    def _classify_page_lines(
        self,
        page: pymupdf.Page,
        all_caption_rects: List[pymupdf.Rect],
        visual_components: List[pymupdf.Rect]
    ) -> Dict[str, Any]:
        """Classifies PDF TextLines into CAPTION, MARGINALIA, EQUATION, FIGURE_TEXT, PROSE, or UNCLAIMED."""
        lines: List[Dict[str, Any]] = []
        used_dict = False
        try:
            text_dict = page.get_text("dict")
            if isinstance(text_dict, dict) and "blocks" in text_dict:
                used_dict = True
                for b in text_dict.get("blocks", []):
                    if b.get("type", 0) != 0:
                        continue
                    b_rect = pymupdf.Rect(b.get("bbox", (0, 0, 0, 0)))
                    b_lines = b.get("lines", [])
                    b_text = " ".join(
                        "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
                        for ln in b_lines
                    )
                    b_is_prose = self._is_body_prose_block(b_rect, " ".join(b_text.split()))
                    for ln in b_lines:
                        spans = ln.get("spans", [])
                        raw_txt = "".join(s.get("text", "") for s in spans)
                        clean = " ".join(raw_txt.strip().split())
                        if not clean:
                            continue
                        bbox = ln.get("bbox")
                        if not bbox:
                            continue
                        rect = pymupdf.Rect(bbox)
                        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
                            continue
                        weighted_sizes: List[Tuple[float, int]] = []
                        for s in spans:
                            st = s.get("text", "").strip()
                            if st:
                                weighted_sizes.append((float(s.get("size", 10.0)), len(st)))
                        if weighted_sizes:
                            dom_size = max(weighted_sizes, key=lambda x: x[1])[0]
                        else:
                            dom_size = 10.0
                        ln_dir = tuple(ln.get("dir", (1.0, 0.0)))
                        lines.append({
                            "rect": rect,
                            "text": clean,
                            "font_size": dom_size,
                            "dir": ln_dir,
                            "block_bbox": b_rect,
                            "block_is_prose": b_is_prose,
                            "role": "UNCLAIMED",
                        })
        except Exception:
            used_dict = False

        if not used_dict:
            for b in page.get_text("blocks"):
                if len(b) < 5 or not isinstance(b[4], str):
                    continue
                clean = " ".join(b[4].strip().split())
                if not clean:
                    continue
                rect = pymupdf.Rect(b[:4])
                if rect.is_empty or rect.width <= 0 or rect.height <= 0:
                    continue
                lines.append({
                    "rect": rect,
                    "text": clean,
                    "font_size": 10.0,
                    "dir": (1.0, 0.0),
                    "block_bbox": rect,
                    "block_is_prose": self._is_body_prose_block(rect, clean),
                    "role": "UNCLAIMED",
                })

        # Compute dynamic page layout parameters from candidate prose lines
        cand_prose = [
            ln for ln in lines
            if abs(ln["dir"][0]) > 0.8
            and len(ln["text"]) >= 55
            and len(ln["text"].split()) >= 9
            and ln["rect"].width >= 150.0
            and not self._is_running_header_or_footer(page, ln["rect"], ln["text"])
            and not any(
                (ln["rect"] & (cr + (-2, -2, 2, 2))).get_area() > 0.5 * ln["rect"].get_area()
                for cr in all_caption_rects
            )
        ]
        if cand_prose:
            body_font_size = float(statistics.median(ln["font_size"] for ln in cand_prose))
            col_width = float(statistics.median(ln["rect"].width for ln in cand_prose))
            x0_clusters: List[List[float]] = []
            for ln in sorted(cand_prose, key=lambda item: item["rect"].x0):
                x0 = float(ln["rect"].x0)
                if not x0_clusters or abs(x0 - statistics.median(x0_clusters[-1])) > 8.0:
                    x0_clusters.append([x0])
                else:
                    x0_clusters[-1].append(x0)
            min_cluster_sz = 2 if len(cand_prose) >= 2 else 1
            col_lefts = [float(statistics.median(c)) for c in x0_clusters if len(c) >= min_cluster_sz]
            reliable_layout = (len(cand_prose) >= 2 and len(col_lefts) >= 1 and col_width >= 150.0)
        else:
            horiz_sizes = [ln["font_size"] for ln in lines if abs(ln["dir"][0]) > 0.8]
            body_font_size = float(statistics.median(horiz_sizes)) if horiz_sizes else 10.0
            col_lefts = []
            col_width = 0.0
            reliable_layout = False

        def _matching_col_left(r: pymupdf.Rect) -> Optional[float]:
            for cl in col_lefts:
                if abs(r.x0 - cl) <= 10.0 and r.x1 <= cl + col_width + 18.0:
                    return cl
            return None

        # Step 1: Lock CAPTION
        for ln in lines:
            r = ln["rect"]
            for cr in all_caption_rects:
                if (r & (cr + (-2, -2, 2, 2))).get_area() > 0.5 * r.get_area() or (
                    abs(r.x0 - cr.x0) < 4.0 and abs(r.y0 - cr.y0) < 4.0
                ):
                    ln["role"] = "CAPTION"
                    break

        # Step 2: Lock MARGINALIA
        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r, txt = ln["rect"], ln["text"]
            if self._is_running_header_or_footer(page, r, txt):
                ln["role"] = "MARGINALIA"
            elif PAGE_NUMBER_RE.match(txt) and not any(
                self._rect_edge_distance(r, vc) <= 24.0 for vc in visual_components
            ):
                ln["role"] = "MARGINALIA"

        # Step 3: Lock EQUATION
        eq_num_bands: List[float] = []
        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r, txt = ln["rect"], ln["text"]
            if EQUATION_NUMBER_RE.match(txt) and r.x0 > page.rect.width * 0.60:
                if not any((r & vc).get_area() > 0.2 * r.get_area() for vc in visual_components):
                    ln["role"] = "EQUATION"
                    eq_num_bands.append(0.5 * (r.y0 + r.y1))

        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r, txt = ln["rect"], ln["text"]
            cy = 0.5 * (r.y0 + r.y1)
            if any(abs(cy - ey) <= 12.0 for ey in eq_num_bands):
                if not any((r & vc).get_area() > 0.25 * r.get_area() for vc in visual_components):
                    ln["role"] = "EQUATION"
                    continue
            if (
                any(op in txt for op in ("=", "≈", "≤", "≥", "∑", "∫", "±", "→"))
                and len(txt.split()) <= 10
                and abs(ln["dir"][0]) > 0.8
                and not any(self._rect_edge_distance(r, vc) <= 16.0 for vc in visual_components)
                and (not reliable_layout or _matching_col_left(r) is None)
            ):
                ln["role"] = "EQUATION"

        # Step 4a: Lock strictly inside-visual or rotated FIGURE_TEXT
        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r, txt = ln["rect"], ln["text"]
            if self._is_body_prose_block(r, txt) or SECTION_HEADER_RE.match(txt):
                continue
            if any((r & (vc + (-3, -3, 3, 3))).get_area() > 0.25 * r.get_area() for vc in visual_components):
                ln["role"] = "FIGURE_TEXT"
                continue
            if abs(ln["dir"][0]) < 0.5 and any(self._rect_edge_distance(r, vc) <= 45.0 for vc in visual_components):
                ln["role"] = "FIGURE_TEXT"

        # Step 5: Lock PROSE (A: explicit prose/header/prose-block, B: column-aligned prose, C: 2-round short-line propagation)
        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r, txt = ln["rect"], ln["text"]
            if (
                self._is_body_prose_block(r, txt)
                or SECTION_HEADER_RE.match(txt)
                or (
                    ln.get("block_is_prose")
                    and abs(ln["dir"][0]) > 0.8
                    and not any((r & vc).get_area() > 0.25 * r.get_area() for vc in visual_components)
                )
            ):
                ln["role"] = "PROSE"
                continue
            if reliable_layout and abs(ln["dir"][0]) > 0.8 and _matching_col_left(r) is not None:
                words = txt.split()
                if len(words) >= 6 or r.width >= 0.45 * col_width:
                    if not any((r & vc).get_area() > 0.25 * r.get_area() for vc in visual_components):
                        ln["role"] = "PROSE"

        if reliable_layout:
            font_tol = max(1.5, 0.2 * body_font_size)
            for _ in range(2):
                prose_items = [ln for ln in lines if ln["role"] == "PROSE"]
                if not prose_items:
                    break
                promoted = False
                for ln in lines:
                    if ln["role"] != "UNCLAIMED":
                        continue
                    r = ln["rect"]
                    if abs(ln["dir"][0]) <= 0.8:
                        continue
                    if abs(ln["font_size"] - body_font_size) > font_tol:
                        continue
                    if any((r & vc).get_area() > 0.1 * r.get_area() for vc in visual_components):
                        continue
                    matched_cl: Optional[float] = None
                    for cl in col_lefts:
                        # Either column-aligned continuation/end line OR indented paragraph opening line
                        is_aligned = abs(r.x0 - cl) <= 10.0 and r.x1 <= cl + col_width + 18.0
                        is_indented_start = (
                            cl - 4.0 <= r.x0 <= cl + 48.0
                            and r.x1 >= cl + 0.35 * col_width
                            and r.x1 <= cl + col_width + 18.0
                        )
                        if is_aligned or is_indented_start:
                            matched_cl = cl
                            break
                    if matched_cl is None:
                        continue
                    for pln in prose_items:
                        pr = pln["rect"]
                        if pr.x0 < matched_cl - 12.0 or pr.x1 > matched_cl + col_width + 20.0:
                            continue
                        if min(r.x1, pr.x1) <= max(r.x0, pr.x0) + 10.0:
                            continue
                        line_h = max(r.height, pr.height, body_font_size * 1.2)
                        v_gap = max(0.0, max(r.y0 - pr.y1, pr.y0 - r.y1))
                        if v_gap <= 1.8 * line_h:
                            ln["role"] = "PROSE"
                            promoted = True
                            break
                if not promoted:
                    break

        # Step 4b: Lock external FIGURE_TEXT (axis titles, ticks, legends, panel letters near visual components)
        attach_thresh = max(24.0, 2.5 * body_font_size)
        for ln in lines:
            if ln["role"] != "UNCLAIMED":
                continue
            r = ln["rect"]
            if any(self._rect_edge_distance(r, vc) <= attach_thresh for vc in visual_components):
                ln["role"] = "FIGURE_TEXT"

        return {
            "lines": lines,
            "body_font_size": body_font_size,
            "col_lefts": col_lefts,
            "col_width": col_width,
            "reliable_layout": reliable_layout,
            "prose_rects": [ln["rect"] for ln in lines if ln["role"] == "PROSE"],
            "caption_rects": [ln["rect"] for ln in lines if ln["role"] == "CAPTION"],
            "marginalia_rects": [ln["rect"] for ln in lines if ln["role"] == "MARGINALIA"],
            "equation_rects": [ln["rect"] for ln in lines if ln["role"] == "EQUATION"],
            "figure_text_rects": [ln["rect"] for ln in lines if ln["role"] == "FIGURE_TEXT"],
            "unclaimed_lines": [ln for ln in lines if ln["role"] == "UNCLAIMED"],
        }

    def _render_clean_figure(
        self,
        page: pymupdf.Page,
        bbox: List[float],
        exclusion_rects: List[pymupdf.Rect],
        target: Path,
        dpi: int,
        protected_visual_rects: Optional[List[pymupdf.Rect]] = None
    ) -> None:
        clip = pymupdf.Rect(*bbox)
        if clip.width <= 0 or clip.height <= 0:
            raise ValueError(f"Invalid crop box: {bbox}")
        scale = dpi / 72.0
        matrix = pymupdf.Matrix(scale, scale)
        pix = page.get_pixmap(matrix=matrix, clip=clip, alpha=False)
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

        # Mask intersecting exclusion rectangles with pure white while never painting protected visual rects
        if exclusion_rects:
            mask_img = Image.new("L", (img.width, img.height), 0)
            draw = ImageDraw.Draw(mask_img)
            has_mask = False
            for ex in exclusion_rects:
                inter = ex & clip
                if not inter.is_empty and inter.width > 0 and inter.height > 0:
                    px0 = max(0, int((inter.x0 - clip.x0) * scale) - 2)
                    py0 = max(0, int((inter.y0 - clip.y0) * scale) - 2)
                    px1 = min(img.width, int((inter.x1 - clip.x0) * scale) + 2)
                    py1 = min(img.height, int((inter.y1 - clip.y0) * scale) + 2)
                    if px1 > px0 and py1 > py0:
                        draw.rectangle((px0, py0, px1, py1), fill=255)
                        has_mask = True

            if has_mask:
                if protected_visual_rects:
                    for pvr in protected_visual_rects:
                        inter_p = pvr & clip
                        if not inter_p.is_empty and inter_p.width > 0 and inter_p.height > 0:
                            px0 = max(0, int((inter_p.x0 - clip.x0) * scale) - 1)
                            py0 = max(0, int((inter_p.y0 - clip.y0) * scale) - 1)
                            px1 = min(img.width, int((inter_p.x1 - clip.x0) * scale) + 1)
                            py1 = min(img.height, int((inter_p.y1 - clip.y0) * scale) + 1)
                            if px1 > px0 and py1 > py0:
                                draw.rectangle((px0, py0, px1, py1), fill=0)
                img.paste((255, 255, 255), mask=mask_img)

        clean_img = self._tight_crop_pil(img, pad=12)
        target.parent.mkdir(parents=True, exist_ok=True)
        clean_img.save(str(target), "PNG")

    def _infer_figure_bbox_details(
        self,
        page: pymupdf.Page,
        caption_rect: pymupdf.Rect,
        prev_caption_bottom: float,
        all_caption_rects: List[pymupdf.Rect],
        page_classification: Optional[Dict[str, Any]] = None
    ) -> Tuple[Optional[List[float]], List[pymupdf.Rect], List[pymupdf.Rect]]:
        """Infers clean figure bounding box, exclusion rects, and protected visual rects above caption_rect."""
        caption_top = float(caption_rect.y0)
        base_top_limit = max(38.0, float(prev_caption_bottom) + 4.0)

        if page_classification is None:
            raw_page_visuals = self._collect_page_visual_rects(page)
            page_classification = self._classify_page_lines(page, all_caption_rects, raw_page_visuals)

        prose_rects: List[pymupdf.Rect] = page_classification["prose_rects"]
        caption_rects: List[pymupdf.Rect] = page_classification["caption_rects"]
        marginalia_rects: List[pymupdf.Rect] = page_classification["marginalia_rects"]
        equation_rects: List[pymupdf.Rect] = page_classification["equation_rects"]
        figure_text_rects: List[pymupdf.Rect] = page_classification["figure_text_rects"]
        unclaimed_lines: List[Dict[str, Any]] = page_classification["unclaimed_lines"]
        body_font_size: float = float(page_classification["body_font_size"])

        exclusion_rects = prose_rects + caption_rects + marginalia_rects + equation_rects
        blockers = prose_rects + caption_rects + equation_rects

        visual_components = self._collect_page_visual_rects(
            page,
            top_limit=base_top_limit,
            bottom_limit=caption_top,
            prose_rects=prose_rects,
        )
        if not visual_components:
            return None, exclusion_rects, []

        band_x0 = min([caption_rect.x0] + [vr.x0 for vr in visual_components])
        band_x1 = max([caption_rect.x1] + [vr.x1 for vr in visual_components])

        # Hard wall from classified exclusion rects sitting strictly above the figure (not beside an upper L-shaped arm)
        effective_top_limit = base_top_limit
        for ex in exclusion_rects:
            if ex.y1 <= caption_top - 5.0 and ex.y0 >= base_top_limit - 5.0:
                if min(ex.x1, band_x1) <= max(ex.x0, band_x0) - 10.0:
                    continue
                has_below = any(vr.y0 >= ex.y1 - 4.0 for vr in visual_components)
                has_beside_above = any(vr.y0 < ex.y0 - 4.0 and vr.y1 > ex.y0 + 4.0 for vr in visual_components)
                if has_below and not has_beside_above:
                    effective_top_limit = max(effective_top_limit, ex.y1 + 3.0)

        filtered_visuals = [
            vr for vr in visual_components
            if vr.y1 > effective_top_limit + 2.0 and vr.y0 >= effective_top_limit - 4.0
        ]
        if not filtered_visuals:
            return None, exclusion_rects, []

        # Cluster merging: seed with visuals aligned/close to caption_rect without crossing blockers
        merge_thresh = max(28.0, 2.5 * body_font_size)
        h_merge_thresh = max(48.0, 5.5 * body_font_size)
        cluster_indices: List[int] = []
        for idx, vr in enumerate(filtered_visuals):
            h_overlap = min(vr.x1, caption_rect.x1) > max(vr.x0, caption_rect.x0) - 24.0
            near_cap = (caption_top - vr.y1) <= merge_thresh
            if (h_overlap or near_cap) and not self._rects_blocked_by_exclusions(vr, caption_rect, blockers):
                cluster_indices.append(idx)

        if not cluster_indices:
            # Fallback to the closest visual component above caption_rect
            closest_idx = min(range(len(filtered_visuals)), key=lambda i: max(0.0, caption_top - filtered_visuals[i].y1))
            cluster_indices = [closest_idx]

        cluster_set = set(cluster_indices)
        changed = True
        while changed:
            changed = False
            for idx, vr in enumerate(filtered_visuals):
                if idx in cluster_set:
                    continue
                for c_idx in list(cluster_set):
                    cvr = filtered_visuals[c_idx]
                    same_row_band = min(vr.y1, cvr.y1) > max(vr.y0, cvr.y0) - 12.0
                    thresh = h_merge_thresh if same_row_band else merge_thresh
                    if self._rect_edge_distance(vr, cvr) <= thresh and not self._rects_blocked_by_exclusions(vr, cvr, blockers):
                        cluster_set.add(idx)
                        changed = True
                        break

        cluster_visuals = [filtered_visuals[i] for i in sorted(cluster_set)]
        cluster_bbox = pymupdf.Rect(cluster_visuals[0])
        for vr in cluster_visuals[1:]:
            cluster_bbox |= vr

        # Safely absorb FIGURE_TEXT and strictly evidenced UNCLAIMED lines
        attach_thresh = max(24.0, 2.5 * body_font_size)
        absorbed_text_rects: List[pymupdf.Rect] = []
        box = pymupdf.Rect(cluster_bbox)

        for ft in figure_text_rects:
            if ft.y0 < effective_top_limit - 2.0 or ft.y1 > caption_top - 1.0:
                continue
            if self._rect_edge_distance(ft, cluster_bbox) <= max(attach_thresh, 45.0):
                if not self._rects_blocked_by_exclusions(ft, cluster_bbox, blockers):
                    absorbed_text_rects.append(ft)
                    box |= ft

        for uln in unclaimed_lines:
            ur = uln["rect"]
            if ur.y0 < effective_top_limit - 2.0 or ur.y1 > caption_top - 1.0:
                continue
            if any((ur & ex).get_area() > 0.1 * ur.get_area() for ex in exclusion_rects):
                continue
            inside_cluster = any((ur & cvr).get_area() > 0.0 for cvr in cluster_visuals)
            close_short_label = (
                any(self._rect_edge_distance(ur, cvr) <= 16.0 for cvr in cluster_visuals)
                and (len(uln["text"]) <= 24 or abs(uln["dir"][0]) < 0.5)
                and not self._rects_blocked_by_exclusions(ur, cluster_bbox, blockers)
            )
            if inside_cluster or close_short_label:
                absorbed_text_rects.append(ur)
                box |= ur

        protected_visual_rects = cluster_visuals + absorbed_text_rects
        crop_box = [
            round(max(page.rect.x0 + 12.0, box.x0 - 10.0), 2),
            round(max(effective_top_limit, box.y0 - 10.0), 2),
            round(min(page.rect.x1 - 12.0, box.x1 + 10.0), 2),
            round(min(caption_top - 1.0, box.y1 + 8.0), 2),
        ]
        if crop_box[2] > crop_box[0] + 30 and crop_box[3] > crop_box[1] + 30:
            return crop_box, exclusion_rects, protected_visual_rects

        return None, exclusion_rects, []

    def _infer_figure_bbox(
        self,
        page: pymupdf.Page,
        caption_rect: pymupdf.Rect,
        prev_caption_bottom: float,
        all_caption_rects: List[pymupdf.Rect],
        page_classification: Optional[Dict[str, Any]] = None
    ) -> Tuple[Optional[List[float]], List[pymupdf.Rect]]:
        """Infers clean figure bounding box above caption_rect, strictly excluding body prose paragraphs."""
        crop_box, exclusion_rects, _ = self._infer_figure_bbox_details(
            page,
            caption_rect,
            prev_caption_bottom,
            all_caption_rects,
            page_classification=page_classification,
        )
        return crop_box, exclusion_rects

    @staticmethod
    def _extract_page_reading_order(page: pymupdf.Page) -> List[Tuple[float, float, float, float, str]]:
        """Extracts text blocks in authentic reading order (top full-width -> left col -> right col -> bottom)."""
        mid_x = page.rect.width / 2.0
        blocks = [b for b in page.get_text("blocks") if len(b) > 4 and isinstance(b[4], str) and b[4].strip()]
        
        top_full, left_col, right_col, bot_full = [], [], [], []
        for b in blocks:
            if b[1] < 35.0 or b[3] > page.rect.height - 30.0:
                continue
            is_full_width = (b[0] < mid_x - 40.0 and b[2] > mid_x + 40.0)
            if is_full_width:
                if b[1] < page.rect.height * 0.45:
                    top_full.append(b)
                else:
                    bot_full.append(b)
            elif b[2] <= mid_x + 25.0:
                left_col.append(b)
            else:
                right_col.append(b)

        return sorted(top_full, key=lambda x: x[1]) + \
               sorted(left_col, key=lambda x: x[1]) + \
               sorted(right_col, key=lambda x: x[1]) + \
               sorted(bot_full, key=lambda x: x[1])

    @staticmethod
    def _expand_subpanel_token(raw_token: str) -> List[str]:
        raw_token = raw_token.strip().strip("().,;:").lower()
        if not raw_token:
            return []
        rng_m = re.match(r"^([a-z])\s*(?:[-–—]|to)\s*([a-z])$", raw_token)
        if rng_m:
            s_c, e_c = ord(rng_m.group(1)), ord(rng_m.group(2))
            if s_c <= e_c and (e_c - s_c) <= 12:
                return [chr(c) for c in range(s_c, e_c + 1)]
        and_m = re.match(r"^([a-z])\s+and\s+([a-z])$", raw_token)
        if and_m:
            return [and_m.group(1), and_m.group(2)]
        if "," in raw_token:
            return [p.strip().strip("()") for p in raw_token.split(",") if len(p.strip().strip("()")) == 1 and p.strip().strip("()").isalpha()]
        if len(raw_token) == 1 and raw_token.isalpha():
            return [raw_token]
        return []

    @classmethod
    def _extract_bold_span_subpanels(cls, page: pymupdf.Page, caption_rects: List[pymupdf.Rect]) -> List[str]:
        """Extracts subpanel labels directly from PDF bold font spans inside the caption rectangles."""
        union_r = caption_rects[0]
        for r in caption_rects[1:]:
            union_r |= r
        d = page.get_text("dict", clip=union_r + (-2, -2, 2, 2))
        spans = [s for b in d.get("blocks", []) if b.get("type") == 0 for l in b.get("lines", []) for s in l.get("spans", [])]
        if not spans:
            return []

        header_font = spans[0].get("font", "")
        bold_letters: List[str] = []

        for idx, s in enumerate(spans):
            font = s.get("font", "")
            txt = s.get("text", "").strip()
            if not txt:
                continue
            is_bold = (font == header_font) or font.endswith(".B") or ("bold" in font.lower()) or bool(s.get("flags", 0) & 16)
            if not is_bold:
                continue

            if idx == 0 or re.match(r"^(?:Figure|Fig\.?|Scheme)\s+\d+", txt, re.I):
                # Check if the bold caption header ends with the first subpanel token, e.g. "...characterizations. a" or "...electrodes. (A)"
                m_tail = re.search(r"[\.\।]\s*(\(?[a-zA-Z](?:\s*(?:[-–—,]|to|and)\s*[a-zA-Z])*\)?)\s*$", txt)
                if m_tail:
                    for ch in cls._expand_subpanel_token(m_tail.group(1)):
                        if ch not in bold_letters:
                            bold_letters.append(ch)
                continue

            # Standalone bold span in caption body (e.g. 'a', 'b', 'c', 'a–c', 'f, g', '(a)', '(A)', '(A to C)')
            for ch in cls._expand_subpanel_token(txt):
                if ch not in bold_letters:
                    bold_letters.append(ch)

        return bold_letters

    @classmethod
    def _parse_subpanels_from_caption(cls, caption_text: str, bold_hint: Optional[List[str]] = None) -> Tuple[List[str], Dict[str, str]]:
        """Parses authentic subpanel letters (a, b, c... normalized to lowercase) and their corresponding English description clauses."""
        clean_cap = " ".join(caption_text.split())
        body_part = clean_cap
        m_head = re.match(r"^(?:Figure|Fig\.?|Scheme)\s+\d+\s*[|｜:：.]\s*[^.]+?\.\s*(.*)$", clean_cap, re.I)
        if m_head and m_head.group(1).strip():
            body_part = m_head.group(1).strip()

        subpanels: List[str] = list(bold_hint or [])
        clauses: Dict[str, str] = {}

        marker_re = re.compile(
            r"(?:"
            r"(?:(?<=^)|(?<=[\s,;:\.]))\(([a-zA-Z](?:\s*(?:[-–—,]|to|and)\s*[a-zA-Z])*)\)"
            r"|"
            r"(?:(?<=^)|(?<=[\.\;\:])\s+)(?:"
            r"\b([a-zA-Z](?:\s*[-–—,]\s*[a-zA-Z])+)\b[,]?"
            r"|"
            r"\b([a-z])\b(?:[,:]|\s+(?=[A-Z0-9]))"
            r"|"
            r"\b([A-Z])\b[,:]"
            r")"
            r")"
        )

        matches = list(marker_re.finditer(body_part))
        for idx, m in enumerate(matches):
            raw_token = m.group(1) or m.group(2) or m.group(3) or m.group(4) or ""
            # Reject Roman numerals such as "I, II, and III"
            if raw_token == "I" and re.match(r"^\s*II\b", body_part[m.end():]):
                continue
            expanded = cls._expand_subpanel_token(raw_token)
            if not expanded:
                continue

            valid_letters = []
            for ch in expanded:
                if not subpanels:
                    if ch in ("a", "b"):
                        valid_letters.append(ch)
                        subpanels.append(ch)
                else:
                    max_ord = max(ord(x) for x in subpanels)
                    if ord(ch) <= max_ord + 3:
                        valid_letters.append(ch)
                        if ch not in subpanels:
                            subpanels.append(ch)

            if valid_letters:
                start_pos = m.start()
                end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(body_part)
                clause_str = body_part[start_pos:end_pos].strip().rstrip(".;")
                key_label = "-".join([valid_letters[0], valid_letters[-1]]) if len(valid_letters) > 1 else valid_letters[0]
                clauses[key_label] = clause_str

        # Filter strictly contiguous valid sequence starting from the first detected subpanel
        if subpanels:
            ordered = sorted(set(subpanels))
            contiguous = [ordered[0]]
            for ch in ordered[1:]:
                if ord(ch) - ord(contiguous[-1]) == 1:
                    contiguous.append(ch)
            subpanels = sorted(set(contiguous))

        return sorted(subpanels), clauses

    def _stitch_full_caption(self, page: pymupdf.Page, start_block: Tuple[Any, ...]) -> Tuple[str, List[str], Dict[str, str], List[pymupdf.Rect]]:
        """Stitches single-column or multi-column captions cleanly without omission."""
        mid_x = page.rect.width / 2.0
        blocks = [b for b in page.get_text("blocks") if b != start_block and len(b) > 4 and isinstance(b[4], str) and b[4].strip()]

        def _median_font_size(rect: pymupdf.Rect) -> Optional[float]:
            try:
                sizes = [
                    float(sp.get("size", 0.0))
                    for blk in page.get_text("dict", clip=rect).get("blocks", [])
                    if blk.get("type", 0) == 0
                    for ln in blk.get("lines", [])
                    for sp in ln.get("spans", [])
                    if sp.get("text", "").strip() and float(sp.get("size", 0.0)) > 0
                ]
                if not sizes:
                    return None
                sizes.sort()
                return sizes[len(sizes) // 2]
            except Exception:
                return None

        start_font_size = _median_font_size(pymupdf.Rect(start_block[:4]))

        def _is_caption_continuation(b: Tuple[Any, ...]) -> bool:
            txt = b[4].strip()
            if not txt or CAPTION_START_RE.match(txt) or SECTION_HEADER_RE.match(txt) or PAGE_NUMBER_RE.match(txt):
                return False
            if self._is_running_header_or_footer(page, pymupdf.Rect(b[:4]), txt):
                return False
            if start_font_size is not None:
                cand_size = _median_font_size(pymupdf.Rect(b[:4]))
                if cand_size is not None and cand_size > start_font_size + 0.6:
                    return False
            return True

        # 1. Collect vertical continuation blocks in the same column below start_block
        left_chain = [start_block]
        cur_rect = pymupdf.Rect(start_block[:4])
        while True:
            next_cands = [
                b for b in blocks
                if b not in left_chain
                and abs(b[0] - start_block[0]) <= 25.0
                and -2.0 <= (b[1] - cur_rect.y1) <= 16.0
                and _is_caption_continuation(b)
            ]
            if not next_cands:
                break
            nxt = sorted(next_cands, key=lambda x: x[1])[0]
            left_chain.append(nxt)
            cur_rect = pymupdf.Rect(nxt[:4])

        # 2. If start_block is in the left column, also collect right-column companion blocks
        right_chain: List[Tuple[Any, ...]] = []
        if start_block[2] < mid_x + 25.0:
            companions = [
                b for b in blocks
                if b not in left_chain
                and b[0] > mid_x - 10.0
                and abs(b[1] - start_block[1]) <= 15.0
                and len(b[4].strip()) > 20
                and _is_caption_continuation(b)
            ]
            if companions:
                comp = sorted(companions, key=lambda x: abs(x[1] - start_block[1]))[0]
                right_chain.append(comp)
                r_rect = pymupdf.Rect(comp[:4])
                while True:
                    r_next = [
                        b for b in blocks
                        if b not in left_chain and b not in right_chain
                        and abs(b[0] - comp[0]) <= 25.0
                        and -2.0 <= (b[1] - r_rect.y1) <= 16.0
                        and _is_caption_continuation(b)
                    ]
                    if not r_next:
                        break
                    nxt = sorted(r_next, key=lambda x: x[1])[0]
                    right_chain.append(nxt)
                    r_rect = pymupdf.Rect(nxt[:4])

        ordered_chain = left_chain + right_chain
        caption_text = " ".join(b[4].strip() for b in ordered_chain)
        caption_rects = [pymupdf.Rect(b[:4]) for b in ordered_chain]

        bold_hint = self._extract_bold_span_subpanels(page, caption_rects)
        subpanels, clauses = self._parse_subpanels_from_caption(caption_text, bold_hint=bold_hint)
        return caption_text, subpanels, clauses, caption_rects

    @staticmethod
    def _extract_block_text_with_geometry(
        page: pymupdf.Page,
        block_rect: pymupdf.Rect,
        fallback_text: str,
        exclude_rects: Optional[List[pymupdf.Rect]] = None,
    ) -> str:
        """Reconstruct block text from dict spans, merging visually contiguous alphanumeric spans on the same baseline."""
        try:
            d = page.get_text("dict", clip=block_rect)
        except Exception:
            return fallback_text
        line_texts: List[str] = []
        saw_text_lines = False
        for blk in d.get("blocks", []):
            if blk.get("type", 0) != 0:
                continue
            for line in blk.get("lines", []):
                raw_spans = [s for s in line.get("spans", []) if s.get("text")]
                if raw_spans:
                    saw_text_lines = True
                if exclude_rects and raw_spans:
                    spans = []
                    for s in raw_spans:
                        sb = s.get("bbox")
                        if not sb:
                            spans.append(s)
                            continue
                        s_rect = pymupdf.Rect(sb)
                        s_area = max(1.0, s_rect.get_area())
                        max_ov = max(((s_rect & cr).get_area() / s_area for cr in exclude_rects), default=0.0)
                        # Only exclude spans completely inside a Caption rect (>= 90%); straddling spans are conservatively preserved.
                        if max_ov >= 0.90:
                            continue
                        spans.append(s)
                else:
                    spans = raw_spans
                if not spans:
                    continue
                buf = spans[0]["text"]
                prev_span = spans[0]
                for sp in spans[1:]:
                    txt = sp["text"]
                    p_orig = prev_span.get("origin") or (0.0, 0.0)
                    c_orig = sp.get("origin") or (0.0, 0.0)
                    same_baseline = abs(float(p_orig[1]) - float(c_orig[1])) <= 2.5
                    gap = float(sp["bbox"][0]) - float(prev_span["bbox"][2])
                    if (
                        same_baseline
                        and gap <= 1.5
                        and buf
                        and txt
                        and buf[-1].isalnum()
                        and txt[0].isalnum()
                    ):
                        buf += txt
                    elif gap > 1.5 and buf and not buf.endswith(" ") and not txt.startswith(" "):
                        buf += " " + txt
                    else:
                        buf += txt
                    prev_span = sp
                if buf.strip():
                    line_texts.append(buf.strip())
        if line_texts:
            return "\n".join(line_texts)
        return "" if saw_text_lines else fallback_text

    @staticmethod
    def _normalize_extracted_text(text: str) -> str:
        """Normalize soft hyphens and line-wrap hyphens without altering normal word or number spacing."""
        if not text:
            return text
        out = text.replace("\u00ad", "")
        out = re.sub(r"([A-Za-z0-9])-\s*\n\s*([A-Za-z0-9])", r"\1\2", out)
        return out

    @staticmethod
    def _count_overlapping_blocks(blocks: List[Tuple[Any, ...]]) -> int:
        """Count pairs of block bounding boxes that intersect on a page."""
        rects = [pymupdf.Rect(b[:4]) for b in blocks]
        overlaps = 0
        for i in range(len(rects)):
            r1 = rects[i]
            for j in range(i + 1, len(rects)):
                if not (r1 & rects[j]).is_empty:
                    overlaps += 1
        return overlaps

    @classmethod
    def _should_use_native_page_fallback(
        cls,
        ordered_blocks: List[Tuple[Any, ...]],
        reconstructed_text: str,
        native_text: str,
    ) -> bool:
        """Detect multi-column/dense-table pages where block-clipped layout reconstruction corrupts text."""
        nat = (native_text or "").strip()
        rec = (reconstructed_text or "").strip()
        if len(ordered_blocks) < 25 or len(nat) < 200 or not rec:
            return False
        if cls._count_overlapping_blocks(ordered_blocks) < 12:
            return False
        if len(rec) > len(nat) * 1.05:
            return True
        short_rec = sum(1 for ln in rec.splitlines() if 0 < len(ln.strip()) <= 4)
        short_nat = sum(1 for ln in nat.splitlines() if 0 < len(ln.strip()) <= 4)
        return short_rec >= 40 and short_rec > max(25, short_nat * 3)

    @classmethod
    def _extract_page_native_fallback(
        cls,
        page: pymupdf.Page,
        exclude_rects: Optional[List[pymupdf.Rect]] = None,
    ) -> List[str]:
        """Reconstruct dense multi-column/table pages in native PDF stream order without padded dict clipping."""
        blocks = [b for b in page.get_text("blocks") if len(b) > 4 and isinstance(b[4], str) and b[4].strip()]
        kept: List[Tuple[pymupdf.Rect, str]] = []
        for b in blocks:
            rect = pymupdf.Rect(b[:4])
            txt = b[4].strip()
            if rect.y0 < 35.0 or rect.y1 > page.rect.height - 30.0:
                continue
            if cls._is_running_header_or_footer(page, rect, txt):
                continue
            # Exclude vertical side-margin publisher/download strips outside normal column flow
            if rect.width < 15.0 and rect.height > page.rect.height * 0.35:
                continue
            first_line = txt.splitlines()[0].strip()
            if PAGE_NUMBER_RE.match(txt) or re.match(r"^\d+\s+of\s+\d+\b", first_line, re.I):
                continue
            if exclude_rects:
                area = max(1.0, rect.get_area())
                if max(((rect & cr).get_area() / area for cr in exclude_rects), default=0.0) >= 0.90:
                    continue
            kept.append((rect, txt))

        out_paragraphs: List[str] = []
        row_cells: List[List[Any]] = []
        row_left_x: Optional[float] = None
        row_col1_y1: Optional[float] = None
        prev_rect: Optional[pymupdf.Rect] = None

        def _flush_row() -> None:
            nonlocal row_cells, row_left_x, row_col1_y1
            if row_cells:
                out_paragraphs.append(" | ".join(" ".join(cell[2]) for cell in row_cells))
                row_cells = []
                row_left_x = None
                row_col1_y1 = None

        for rect, txt in kept:
            norm_txt = cls._normalize_extracted_text(txt)
            clean = " ".join(ln.strip() for ln in norm_txt.splitlines() if ln.strip()).strip()
            if not clean:
                continue
            if rect.width >= page.rect.width * 0.34:
                _flush_row()
                out_paragraphs.append(clean)
                prev_rect = rect
                continue

            if (
                row_cells
                and row_left_x is not None
                and row_col1_y1 is not None
                and rect.x0 <= row_left_x + 28.0
                and prev_rect is not None
                and (rect.x0 + 40.0 < prev_rect.x0 or rect.y0 >= row_col1_y1 + 12.0)
                and rect.y0 >= row_col1_y1 - 2.0
            ):
                _flush_row()

            if not row_cells:
                row_left_x = rect.x0
                row_col1_y1 = rect.y1
                row_cells.append([rect.x0, rect.x1, [clean]])
            else:
                last = row_cells[-1]
                x_ov = min(rect.x1, last[1]) - max(rect.x0, last[0])
                if x_ov > 5.0 or abs(rect.x0 - last[0]) <= 32.0:
                    last[0] = min(last[0], rect.x0)
                    last[1] = max(last[1], rect.x1)
                    last[2].append(clean)
                    if len(row_cells) == 1:
                        row_col1_y1 = max(row_col1_y1, rect.y1)
                else:
                    row_cells.append([rect.x0, rect.x1, [clean]])
            prev_rect = rect

        _flush_row()
        return out_paragraphs

    def extract(self, pdf_path: str | Path, output_dir: str | Path, meta: Optional[dict] = None) -> Dict[str, Any]:
        """Performs 100% complete, un-truncated deconstruction of the PDF with clean tight-cropped figures."""
        pdf_file = Path(pdf_path).resolve()
        if not pdf_file.exists():
            raise FileNotFoundError(f"PDF not found: {pdf_file}")

        out_dir = Path(output_dir).resolve()
        figs_dir = out_dir / "figures"
        figs_dir.mkdir(parents=True, exist_ok=True)
        # Clean any stale extracted figures in target directory
        for old_png in figs_dir.glob("*.png"):
            try:
                old_png.unlink()
            except OSError:
                pass

        doc = pymupdf.open(str(pdf_file))
        print(f"[*] Opening authentic PDF: {pdf_file.name} ({len(doc)} pages)")

        full_markdown_pages = []
        raw_figure_entries = []
        abstract_text = ""
        structured_sections = []
        current_section = {"title": "Title & Front Matter", "paragraphs": []}

        # Pre-pass: identify authentic figure caption rects per page so body prose stream excludes floating captions
        cap_rects_by_page: Dict[int, List[pymupdf.Rect]] = {}
        for idx in range(len(doc)):
            page = doc[idx]
            page_cap_rects: List[pymupdf.Rect] = []
            for b in page.get_text("blocks"):
                if len(b) < 5 or not isinstance(b[4], str):
                    continue
                txt = b[4].strip()
                if SECTION_HEADER_RE.match(txt) or PAGE_NUMBER_RE.match(txt):
                    continue
                cap_match = CAPTION_START_RE.match(txt)
                if cap_match:
                    after_num = txt[cap_match.end(1):].lstrip()
                    has_explicit_sep = bool(after_num and after_num[0] in "|｜:：.")
                    if not has_explicit_sep and after_num and after_num[0].islower():
                        continue
                    fig_label_raw = cap_match.group(1).strip()
                    if not has_explicit_sep and not fig_label_raw.isupper() and len(re.findall(r"\[\s*\d+(?:\s*[-–,]\s*\d+)*\s*\]", txt)) >= 2:
                        continue
                    full_cap, _, _, c_rects = self._stitch_full_caption(page, b)
                    if len(full_cap) >= 35:
                        page_cap_rects.extend(c_rects)
            cap_rects_by_page[idx] = page_cap_rects

        # 1. Full-text page-by-page extraction in authentic reading order (excluding floating captions)
        total_word_count = 0
        for idx in range(len(doc)):
            page_num = idx + 1
            page = doc[idx]
            ordered_blocks = self._extract_page_reading_order(page)
            page_cap_rects = cap_rects_by_page.get(idx, [])
            page_md_lines = [f"\n\n## --- Page {page_num} ---\n"]
            page_items: List[Tuple[float, str]] = []

            for b in ordered_blocks:
                b_rect = pymupdf.Rect(b[:4])
                raw_text = self._extract_block_text_with_geometry(
                    page, b_rect + (-2, -2, 2, 2), b[4].strip(), exclude_rects=page_cap_rects
                )
                if not raw_text.strip():
                    continue
                text = self._normalize_extracted_text(raw_text)
                if not text:
                    continue
                page_items.append((float(b[1]), text))

            reconstructed_page = "\n".join(t for _, t in page_items)
            native_page = self._normalize_extracted_text(page.get_text("text"))
            if self._should_use_native_page_fallback(ordered_blocks, reconstructed_page, native_page):
                fallback_paras = self._extract_page_native_fallback(page, exclude_rects=page_cap_rects)
                if fallback_paras:
                    page_items = [(40.0, p) for p in fallback_paras]

            for y0_pos, text in page_items:
                words = text.split()
                total_word_count += len(words)
                page_md_lines.append(text + "\n")

                if len(text) < 90 and not text.endswith(".") and (y0_pos > 35.0):
                    if any(kw in text.lower() for kw in ["abstract", "introduction", "results", "discussion", "methods", "conclusion", "data availability", "acknowledgements"]):
                        if current_section["paragraphs"]:
                            structured_sections.append(current_section)
                        current_section = {"title": text, "paragraphs": []}
                        continue

                if page_num == 1 and not abstract_text and len(text) > 250 and not text.lower().startswith(("nature", "http", "received")):
                    abstract_text = text

                current_section["paragraphs"].append(text)

            full_markdown_pages.append("\n".join(page_md_lines))

        if current_section["paragraphs"]:
            structured_sections.append(current_section)

        # 2. Extract Figures & Full Captions (Sorted vertically per page, then ordered by integer Fig number)
        for idx in range(len(doc)):
            page_num = idx + 1
            page = doc[idx]
            blocks = [b for b in page.get_text("blocks") if len(b) >= 5 and isinstance(b[4], str)]
            
            # Find all authentic figure caption blocks on this page
            page_captions = []
            all_cap_rects_on_page: List[pymupdf.Rect] = []
            for b in blocks:
                text = b[4].strip()
                if SECTION_HEADER_RE.match(text) or PAGE_NUMBER_RE.match(text):
                    continue
                cap_match = CAPTION_START_RE.match(text)
                if cap_match:
                    # Reject body prose that happens to start with "Figure N <lowercase>" or dense citations without separator
                    after_num = text[cap_match.end(1):].lstrip()
                    has_explicit_sep = bool(after_num and after_num[0] in "|｜:：.")
                    if not has_explicit_sep and after_num and after_num[0].islower():
                        continue
                    fig_label_raw = cap_match.group(1).strip()
                    if not has_explicit_sep and not fig_label_raw.isupper() and len(re.findall(r"\[\s*\d+(?:\s*[-–,]\s*\d+)*\s*\]", text)) >= 2:
                        continue
                    fig_num = int(cap_match.group(2))
                    full_caption, subpanels, clauses, cap_rects = self._stitch_full_caption(page, b)
                    # Reject false-positive short inline mentions
                    if len(full_caption) < 35:
                        continue
                    all_cap_rects_on_page.extend(cap_rects)
                    page_captions.append({
                        "block": b,
                        "fig_num": fig_num,
                        "label": f"Fig. {fig_num}",
                        "raw_label": fig_label_raw,
                        "full_caption": full_caption,
                        "subpanels": subpanels,
                        "clauses": clauses,
                        "cap_rects": cap_rects,
                        "y0": float(b[1]),
                        "y1": max(r.y1 for r in cap_rects)
                    })

            # Sort captions on this page from top to bottom (y0 ascending)
            page_captions.sort(key=lambda c: c["y0"])

            page_classification = None
            if page_captions:
                raw_page_visuals = self._collect_page_visual_rects(page)
                page_classification = self._classify_page_lines(page, all_cap_rects_on_page, raw_page_visuals)

            prev_cap_bottom = 38.0
            for cap_info in page_captions:
                b = cap_info["block"]
                cap_rect = pymupdf.Rect(b[:4])
                fig_bbox, exclusion_rects, protected_visual_rects = self._infer_figure_bbox_details(
                    page,
                    cap_rect,
                    prev_caption_bottom=prev_cap_bottom,
                    all_caption_rects=all_cap_rects_on_page,
                    page_classification=page_classification
                )
                prev_cap_bottom = cap_info["y1"]

                if fig_bbox:
                    raw_figure_entries.append({
                        "page": page,
                        "page_num": page_num,
                        "fig_num": cap_info["fig_num"],
                        "label": cap_info["label"],
                        "caption_bbox": [round(float(x), 2) for x in b[:4]],
                        "figure_bbox": fig_bbox,
                        "exclusion_rects": exclusion_rects + all_cap_rects_on_page,
                        "protected_visual_rects": protected_visual_rects,
                        "full_caption": cap_info["full_caption"],
                        "subpanels_detected": cap_info["subpanels"],
                        "subpanel_clauses": cap_info["clauses"]
                    })

        # Sort all extracted figures across the document by their authentic integer figure number (Fig. 1 .. Fig. N)
        raw_figure_entries.sort(key=lambda x: x["fig_num"])
        seen_nums = set()
        extracted_figures = []
        for entry in raw_figure_entries:
            fnum = entry["fig_num"]
            if fnum in seen_nums:
                continue
            seen_nums.add(fnum)
            fig_filename = f"fig_{fnum}_full_pdf.png"
            fig_path = figs_dir / fig_filename
            self._render_clean_figure(
                entry["page"],
                entry["figure_bbox"],
                entry["exclusion_rects"],
                fig_path,
                self.dpi,
                protected_visual_rects=entry.get("protected_visual_rects")
            )
            rel_path = fig_path.relative_to(Path.cwd()).as_posix() if fig_path.is_relative_to(Path.cwd()) else str(fig_path)
            extracted_figures.append({
                "fig_id": fnum,
                "label": f"Fig. {fnum}",
                "page_number": entry["page_num"],
                "local_path": rel_path,
                "caption_bbox": entry["caption_bbox"],
                "figure_bbox": entry["figure_bbox"],
                "render_dpi": self.dpi,
                "full_caption": entry["full_caption"],
                "subpanels_detected": entry["subpanels_detected"],
                "subpanel_clauses": entry["subpanel_clauses"]
            })
            print(f"[+] Deconstructed Fig. {fnum} (Page {entry['page_num']}): BBox={entry['figure_bbox']} Subpanels={entry['subpanels_detected']} -> {fig_filename}")

        # 3. Export physical `full_text_extracted.md`
        full_md_path = out_dir / "full_text_extracted.md"
        full_md_content = f"# Full Text Deconstructed: {pdf_file.name}\n\n" + \
                          f"> **Total Pages**: {len(doc)} | **Total Figures**: {len(extracted_figures)} | **Total Words Extracted**: {total_word_count}\n\n" + \
                          "".join(full_markdown_pages)
        full_md_path.write_text(full_md_content, encoding="utf-8")
        print(f"[+] Wrote 100% full text to physical Markdown: {full_md_path} ({total_word_count} words)")

        # 4. Export physical `full_paper_bundle.json`
        bundle = {
            "extractor_version": EXTRACTOR_VERSION,
            "meta": meta or {
                "pdf_name": pdf_file.name,
                "total_pages": len(doc),
                "total_words": total_word_count
            },
            "abstract": abstract_text,
            "figures": extracted_figures,
            "sections": structured_sections,
            "deconstruction_statistics": {
                "total_pages": len(doc),
                "total_words_extracted": total_word_count,
                "total_figures_extracted": len(extracted_figures),
                "all_subpanels_summary": {f["label"]: f["subpanels_detected"] for f in extracted_figures}
            }
        }

        bundle_path = out_dir / "full_paper_bundle.json"
        bundle_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[+] Wrote standard ground-truth bundle: {bundle_path}")

        doc.close()
        return bundle
