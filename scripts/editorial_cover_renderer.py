"""Offline, zero-cost, deterministic editorial cover renderer for WeChat_bat.

Generates publication-grade warm-tone academic journal covers:
- Slot 1 Head Covers: 900x383 (2.35:1)
- Slots 2-4 Sub Covers: 500x500 (1:1)

Design guarantees for autonomous production:
1. 100% offline & free: pure-Python procedural SVG + local Windows fonts + Playwright `set_content`.
2. Zero profile contention: uses an ephemeral headless browser context (never touches WeChat CDP profiles).
3. Deterministic per-article uniqueness: geometric scientific artwork (Voronoi polycrystal grains for
   《成核生长》, catalytic potential-energy contours for 《国科低碳视界》) is seeded by article metadata.
4. Safe fallback: callers catch any exception and transparently fall back to the legacy Pillow renderer.
"""
from __future__ import annotations

import hashlib
import html
import math
import random
import re
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

EDITORIAL_COVER_STYLE_VERSION = "editorial-warm-v1"

COMMON_CSS = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
    overflow: hidden;
  }
  .serif { font-family: "Noto Serif SC", "STSong", "SimSun", Georgia, serif; }
  .sans  { font-family: "Noto Sans SC", "Microsoft YaHei", "Segoe UI", sans-serif; }
  .mono  { font-family: "Consolas", "Bahnschrift", monospace; }
"""


def _clip_polygon(
    poly: List[Tuple[float, float]],
    px: float,
    py: float,
    nx: float,
    ny: float,
) -> List[Tuple[float, float]]:
    """Sutherland-Hodgman half-plane clip: keep points with (p - p0) . n <= 0."""
    if not poly:
        return []
    out: List[Tuple[float, float]] = []
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        d1 = (x1 - px) * nx + (y1 - py) * ny
        d2 = (x2 - px) * nx + (y2 - py) * ny
        if d1 <= 0:
            out.append((x1, y1))
            if d2 > 0:
                t = d1 / (d1 - d2)
                out.append((x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
        elif d2 <= 0:
            t = d1 / (d1 - d2)
            out.append((x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    return out


def generate_voronoi_svg(
    seed_text: str,
    width: float,
    height: float,
    n_sites: int = 24,
    palette: List[str] | None = None,
    stroke_color: str = "#1D4ED8",
    node_color: str = "#1E40AF",
    bg_opacity: float = 1.0,
) -> str:
    """Pure-Python deterministic Voronoi polycrystal grain & nucleation-core SVG."""
    h = int(hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(h)

    cols = max(3, int(math.sqrt(n_sites * width / max(height, 1.0))))
    rows = max(3, int(n_sites / cols))
    cw, ch = width / cols, height / rows
    sites: List[Tuple[float, float]] = []
    for r in range(rows):
        for c in range(cols):
            sx = (c + 0.18 + 0.64 * rng.random()) * cw
            sy = (r + 0.18 + 0.64 * rng.random()) * ch
            sites.append((sx, sy))

    if palette is None:
        palette = ["#DAE6F8", "#E6EEF9", "#C5D9F5", "#EDE8DC", "#BFD4F2", "#F3EFE6"]

    elems: List[str] = []
    bbox = [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)]
    core_indices = set(rng.sample(range(len(sites)), min(3, len(sites))))

    for i, (x1, y1) in enumerate(sites):
        cell = list(bbox)
        for j, (x2, y2) in enumerate(sites):
            if i == j:
                continue
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            nx, ny = x2 - x1, y2 - y1
            cell = _clip_polygon(cell, mx, my, nx, ny)
            if not cell:
                break
        if len(cell) < 3:
            continue
        pts_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in cell)
        fill = palette[i % len(palette)]
        opacity = (0.88 if i in core_indices else rng.uniform(0.34, 0.72)) * bg_opacity
        sw = "1.35" if i in core_indices else "0.85"
        elems.append(
            f'<polygon points="{pts_str}" fill="{fill}" fill-opacity="{opacity:.2f}" '
            f'stroke="{stroke_color}" stroke-opacity="0.34" stroke-width="{sw}" />'
        )

    for idx in core_indices:
        cx, cy = sites[idx]
        elems.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="18" fill="none" '
            f'stroke="{node_color}" stroke-opacity="0.25" stroke-width="1" stroke-dasharray="3 3" />'
        )
        elems.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="9" fill="none" '
            f'stroke="{node_color}" stroke-opacity="0.45" stroke-width="1.2" />'
        )
        elems.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.2" fill="{node_color}" fill-opacity="0.92" />'
        )

    return "\n".join(elems)


def generate_energy_contour_svg(
    seed_text: str,
    width: float,
    height: float,
    primary: str = "#C26234",
    secondary: str = "#2F6F5B",
    highlight_fill: str = "#C26234",
) -> str:
    """Pure-Python deterministic topographic energy-contour & catalytic barrier SVG."""
    h = int(hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(h)
    phase1 = rng.uniform(0, math.pi * 2)
    phase2 = rng.uniform(0, math.pi * 2)

    elems: List[str] = []
    n_waves = 13
    for i in range(n_waves):
        y_base = 24 + i * (height - 48) / (n_waves - 1)
        pts = []
        steps = 48
        for s in range(steps + 1):
            x = (s / steps) * width
            t = s / steps
            amp = 24 * math.sin(t * math.pi)
            y = (
                y_base
                + amp * math.sin(t * 4.4 + phase1 + i * 0.24)
                + 10 * math.cos(t * 7.2 + phase2 - i * 0.19)
            )
            pts.append(f"{x:.1f},{y:.1f}")
        is_accent = i in (4, 6, 8)
        col = primary if is_accent else secondary
        op = 0.58 if is_accent else 0.24
        sw = 1.6 if is_accent else 1.0
        elems.append(
            f'<polyline points="{" ".join(pts)}" fill="none" stroke="{col}" '
            f'stroke-opacity="{op:.2f}" stroke-width="{sw}" />'
        )

    # Slight deterministic variation in reaction barrier heights
    sx = [width * 0.14, width * 0.36, width * 0.58, width * 0.80]
    sy = [
        height * rng.uniform(0.64, 0.74),
        height * rng.uniform(0.30, 0.42),
        height * rng.uniform(0.50, 0.60),
        height * rng.uniform(0.22, 0.32),
    ]
    for k in range(len(sx) - 1):
        mx = 0.5 * (sx[k] + sx[k + 1])
        elems.append(
            f'<path d="M {sx[k]:.1f} {sy[k]:.1f} C {mx:.1f} {sy[k]:.1f}, '
            f'{mx:.1f} {sy[k + 1]:.1f}, {sx[k + 1]:.1f} {sy[k + 1]:.1f}" '
            f'fill="none" stroke="{primary}" stroke-opacity="0.84" stroke-width="2.1" stroke-dasharray="5 3" />'
        )
    for x, y in zip(sx, sy):
        elems.append(
            f'<line x1="{x - 16:.1f}" y1="{y:.1f}" x2="{x + 16:.1f}" y2="{y:.1f}" '
            f'stroke="{primary}" stroke-width="2.6" stroke-linecap="round" />'
        )
        elems.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.4" fill="{highlight_fill}" '
            f'stroke="#F5F1E8" stroke-width="1.2" />'
        )

    return "\n".join(elems)


def _extract_issue_code(out_path: Path) -> str:
    m = re.search(r"(20\d{2})(\d{2})\d{2}", out_path.name)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    return datetime.now().strftime("%Y.%m")


def _extract_slot_number(out_path: Path) -> str:
    m = re.search(r"_s([2-9])_", out_path.name)
    if m:
        return f"0{m.group(1)}"
    return "02"


def _clean_text(value: str, fallback: str = "") -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text or fallback


def build_head_cover_html(
    account_name: str,
    journal_tag: str,
    headline_line1: str,
    headline_line2: str,
    meta_line: str,
    out_path: Path,
) -> str:
    """Build 900x383 warm-tone editorial HTML for Slot 1 head cover."""
    is_guoke = "guoke" in str(account_name or "").lower()
    seed = f"{account_name}|{journal_tag}|{headline_line1}|{out_path.name}"

    j_tag = html.escape(_clean_text(journal_tag, "NATURE PORTFOLIO · PAPER REVIEW")[:52].upper())
    title_raw = _clean_text(headline_line1, "前沿学术论文深度精读")
    sub_raw = _clean_text(headline_line2, "多模态原位表征与理论机制系统解析")
    meta_raw = _clean_text(meta_line, "前沿科研团队 · 深度图文精读")[:36]
    issue_code = html.escape(_extract_issue_code(out_path))

    # Dynamic title size so long headlines never clip
    t_len = len(title_raw)
    if t_len <= 17:
        title_size = 34
    elif t_len <= 24:
        title_size = 30
    else:
        title_size = 27

    title_esc = html.escape(title_raw)
    sub_esc = html.escape(sub_raw)
    meta_esc = html.escape(meta_raw)

    if is_guoke:
        # Warm Ivory & Pine Terracotta Review (《国科低碳视界》暖色调)
        bg = "#F5F1E8"
        art_bg = "#ECE6D9"
        border_line = "#D8CFBE"
        top_grad = "linear-gradient(90deg, #1B4D3E 0%, #C26234 58%, #E2A96B 100%)"
        eyebrow_col = "#B85A2E"
        title_col = "#13261F"
        sub_col = "#435950"
        seal_bg = "#1B4D3E"
        seal_fg = "#F5F1E8"
        brand_name = "国科低碳视界"
        fig_label = "POTENTIAL SURFACE · ENERGY"
        fig_col = "#1B4D3E"
        svg_art = generate_energy_contour_svg(
            seed_text=seed,
            width=335,
            height=383,
            primary="#C26234",
            secondary="#2F6F5B",
            highlight_fill="#C26234",
        )
    else:
        # Warm Archival Paper Crystallography (《成核生长》暖色调)
        bg = "#F6F3EC"
        art_bg = "#EFECE3"
        border_line = "#DCD6C8"
        top_grad = "linear-gradient(90deg, #1E3A8A 0%, #2563EB 55%, #93C5FD 100%)"
        eyebrow_col = "#1E40AF"
        title_col = "#111827"
        sub_col = "#475569"
        seal_bg = "#1E3A8A"
        seal_fg = "#F6F3EC"
        brand_name = "成核生长"
        fig_label = "VORONOI · NUCLEATION"
        fig_col = "#1E3A8A"
        svg_art = generate_voronoi_svg(
            seed_text=seed,
            width=335,
            height=383,
            n_sites=26,
            palette=["#DAE6F8", "#E6EEF9", "#C5D9F5", "#EDE8DC", "#BFD4F2", "#F3EFE6"],
            stroke_color="#1D4ED8",
            node_color="#1E40AF",
        )

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
{COMMON_CSS}
.canvas {{
  width: 900px; height: 383px; position: relative;
  background: {bg}; color: {title_col};
  display: flex;
}}
.top-accent {{
  position: absolute; top: 0; left: 0; right: 0; height: 5px;
  background: {top_grad}; z-index: 10;
}}
.left {{
  width: 565px; height: 383px; padding: 34px 34px 28px 44px;
  display: flex; flex-direction: column; justify-content: space-between;
  position: relative; z-index: 2;
}}
.eyebrow {{
  display: flex; align-items: center; gap: 10px;
  font-size: 12.5px; letter-spacing: 1.2px;
  color: {eyebrow_col}; font-weight: 700;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}}
.eyebrow-bar {{
  width: 22px; height: 2px; background: {eyebrow_col}; flex-shrink: 0;
}}
.title-block {{
  margin-top: 4px;
}}
.title {{
  font-size: {title_size}px; font-weight: 700; line-height: 1.28;
  color: {title_col}; letter-spacing: -0.3px;
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
}}
.subtitle {{
  margin-top: 12px; font-size: 17px; line-height: 1.48;
  color: {sub_col}; font-weight: 400;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}}
.footer {{
  border-top: 1px solid {border_line}; padding-top: 14px;
  display: flex; justify-content: space-between; align-items: center; gap: 12px;
}}
.brand {{
  display: flex; align-items: center; gap: 10px; min-width: 0;
}}
.seal {{
  background: {seal_bg}; color: {seal_fg};
  font-size: 13px; font-weight: 700; padding: 4px 10px;
  letter-spacing: 1.4px; border-radius: 2px; flex-shrink: 0;
}}
.meta {{
  font-size: 13px; color: {sub_col};
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}}
.right {{
  width: 335px; height: 383px; position: relative; overflow: hidden;
  border-left: 1px solid {border_line};
  background: {art_bg};
}}
.right-fade {{
  position: absolute; inset: 0;
  background: linear-gradient(90deg, {bg}66 0%, {bg}00 22%);
  pointer-events: none;
}}
.fig-tag {{
  position: absolute; bottom: 14px; right: 16px;
  font-size: 11px; letter-spacing: 1px; color: {fig_col};
  background: {bg}E6; padding: 3px 8px;
  border: 1px solid {border_line};
}}
</style></head>
<body>
<div class="canvas">
  <div class="top-accent"></div>
  <div class="left">
    <div class="eyebrow mono">
      <span class="eyebrow-bar"></span>
      <span>{j_tag}</span>
    </div>
    <div class="title-block">
      <div class="title serif">{title_esc}</div>
      <div class="subtitle sans">{sub_esc}</div>
    </div>
    <div class="footer">
      <div class="brand">
        <span class="seal serif">{brand_name}</span>
        <span class="meta sans">{meta_esc}</span>
      </div>
      <span class="mono" style="font-size:12px;color:#6B7280;flex-shrink:0;">{issue_code}</span>
    </div>
  </div>
  <div class="right">
    <svg width="335" height="383" viewBox="0 0 335 383" xmlns="http://www.w3.org/2000/svg">
      {svg_art}
    </svg>
    <div class="right-fade"></div>
    <div class="fig-tag mono">{fig_label}</div>
  </div>
</div>
</body></html>"""


def build_sub_cover_html(
    account_name: str,
    category_label: str,
    heading_text: str,
    sub_text: str,
    source_tag: str,
    out_path: Path,
) -> str:
    """Build 500x500 warm-tone editorial HTML for Secondary Slots 2-4."""
    is_guoke = "guoke" in str(account_name or "").lower()
    seed = f"{account_name}|{category_label}|{heading_text}|{out_path.name}"
    slot_num = html.escape(_extract_slot_number(out_path))

    cat_esc = html.escape(_clean_text(category_label, "前沿专栏")[:10])
    head_raw = _clean_text(heading_text, "前沿科研进展")
    sub_raw = _clean_text(sub_text, "深度技术解析与前沿观察")
    src_esc = html.escape(_clean_text(source_tag, "RESEARCH BRIEF")[:28].upper())

    h_len = len(head_raw)
    if h_len <= 10:
        head_size = 38
    elif h_len <= 16:
        head_size = 34
    else:
        head_size = 30

    head_esc = html.escape(head_raw)
    sub_esc = html.escape(sub_raw)

    if is_guoke:
        bg = "#F5F1E8"
        art_bg = "#ECE6D9"
        accent = "#1B4D3E"
        secondary_accent = "#B85A2E"
        border_line = "#D8CFBE"
        title_col = "#13261F"
        sub_col = "#435950"
        brand_name = "国科低碳视界"
        svg_art = generate_energy_contour_svg(
            seed_text=seed,
            width=500,
            height=175,
            primary="#C26234",
            secondary="#2F6F5B",
            highlight_fill="#C26234",
        )
    else:
        bg = "#F6F3EC"
        art_bg = "#EFECE3"
        accent = "#1E3A8A"
        secondary_accent = "#1E40AF"
        border_line = "#DCD6C8"
        title_col = "#111827"
        sub_col = "#475569"
        brand_name = "成核生长"
        svg_art = generate_voronoi_svg(
            seed_text=seed,
            width=500,
            height=180,
            n_sites=18,
            palette=["#DAE6F8", "#E6EEF9", "#C5D9F5", "#EDE8DC", "#BFD4F2"],
            stroke_color="#1D4ED8",
            node_color="#1E40AF",
            bg_opacity=0.88,
        )

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
{COMMON_CSS}
.canvas {{
  width: 500px; height: 500px; position: relative;
  background: {bg}; color: {title_col};
  display: flex; flex-direction: column; justify-content: space-between;
}}
.top-accent {{ height: 6px; background: {accent}; width: 100%; }}
.body {{
  padding: 26px 34px 16px 34px; flex: 1;
  display: flex; flex-direction: column; justify-content: space-between;
}}
.header {{
  display: flex; justify-content: space-between; align-items: baseline;
  border-bottom: 1.5px solid {accent}; padding-bottom: 10px;
}}
.num {{ font-size: 26px; font-weight: 700; color: {secondary_accent}; }}
.cat {{ font-size: 15px; font-weight: 700; color: {accent}; letter-spacing: 2px; }}
.title {{
  font-size: {head_size}px; font-weight: 700; line-height: 1.25; color: {title_col};
  margin-top: 12px;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}}
.sub {{
  font-size: 18px; line-height: 1.48; color: {sub_col}; margin-top: 12px;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}}
.meta {{
  font-size: 12.5px; color: #64748B; display: flex; justify-content: space-between; align-items: center;
  padding-top: 10px; gap: 8px;
}}
.art {{
  height: 168px; width: 500px; position: relative; overflow: hidden;
  border-top: 1px solid {border_line}; background: {art_bg};
}}
.art-fade {{
  position: absolute; inset: 0;
  background: linear-gradient(180deg, {bg}80 0%, {bg}00 38%);
}}
</style></head>
<body>
<div class="canvas">
  <div class="top-accent"></div>
  <div class="body">
    <div class="header">
      <span class="num mono">{slot_num}</span>
      <span class="cat sans">{cat_esc} · 专栏</span>
    </div>
    <div>
      <div class="title serif">{head_esc}</div>
      <div class="sub sans">{sub_esc}</div>
    </div>
    <div class="meta mono">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{src_esc}</span>
      <span class="serif" style="color:{accent};font-weight:700;flex-shrink:0;">{brand_name}</span>
    </div>
  </div>
  <div class="art">
    <svg width="500" height="175" viewBox="0 0 500 175" xmlns="http://www.w3.org/2000/svg">
      {svg_art}
    </svg>
    <div class="art-fade"></div>
  </div>
</div>
</body></html>"""


def _render_html_to_png(html_content: str, out_path: Path, width: int, height: int) -> Path:
    """Render local HTML string to an exact WxH PNG via ephemeral headless Playwright."""
    if sync_playwright is None:
        raise RuntimeError("Playwright is not installed.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = None
        try:
            browser = p.chromium.launch(channel="msedge", headless=True, timeout=15000)
        except Exception:
            browser = p.chromium.launch(headless=True, timeout=15000)
        try:
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
            )
            page = context.new_page()
            page.set_content(html_content, wait_until="load", timeout=10000)
            page.screenshot(path=str(out_path), type="png", timeout=10000)
            context.close()
        finally:
            browser.close()
    return out_path


def render_editorial_head_cover(
    out_path: Path,
    account_name: str,
    journal_tag: str,
    headline_line1: str,
    headline_line2: str,
    meta_line: str,
) -> Path:
    html_str = build_head_cover_html(
        account_name=account_name,
        journal_tag=journal_tag,
        headline_line1=headline_line1,
        headline_line2=headline_line2,
        meta_line=meta_line,
        out_path=out_path,
    )
    return _render_html_to_png(html_str, out_path, width=900, height=383)


def render_editorial_sub_cover(
    out_path: Path,
    account_name: str,
    category_label: str,
    heading_text: str,
    sub_text: str,
    source_tag: str,
) -> Path:
    html_str = build_sub_cover_html(
        account_name=account_name,
        category_label=category_label,
        heading_text=heading_text,
        sub_text=sub_text,
        source_tag=source_tag,
        out_path=out_path,
    )
    return _render_html_to_png(html_str, out_path, width=500, height=500)
