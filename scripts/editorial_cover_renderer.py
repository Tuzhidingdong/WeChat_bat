"""Offline, zero-cost, deterministic Scheme-A magazine cover renderer for WeChat_bat.

Generates high-contrast publication-grade academic covers bound to each article's
actual Stage-6 Chinese title and real extracted paper figure:
- Slot 1 Head Covers: 900x383 (2.35:1) — Left deep-editorial typography + Right real paper figure plate
- Slots 2-4 Sub Covers: 500x500 (1:1) — High-contrast per-slot typographic editorial cards

Design guarantees for autonomous production:
1. 100% offline & free: local PNG figure embedding (Base64 data URI) + local Windows fonts + Playwright `set_content`.
2. Zero profile contention: uses an ephemeral headless browser context (never touches WeChat CDP profiles).
3. Title-faithful & readable: dynamically wraps real Chinese headlines without awkward mid-word chopping.
4. Safe fallback: if hero figure is unavailable, renders a crisp vector scientific emblem; callers still catch
   any rendering exception and fall back to Pillow.
"""
from __future__ import annotations

import base64
import hashlib
import html
import math
import random
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

EDITORIAL_COVER_STYLE_VERSION = "brand-artwork-notext-v4"
BRAND_COVERS_DIR = Path(__file__).resolve().parents[1] / "assets" / "brand_covers"


def get_static_brand_cover_path(account_name: str, *, is_head: bool) -> Path:
    """Return the pre-rendered zero-text brand cover asset for the given account and slot type."""
    is_guoke = "guoke" in str(account_name or "").lower()
    prefix = "guoke" if is_guoke else "chenghue"
    suffix = "head_900x383.png" if is_head else "sub_500x500.png"
    return BRAND_COVERS_DIR / f"{prefix}_{suffix}"

COMMON_CSS = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
    overflow: hidden;
  }
  .serif { font-family: "Noto Serif SC", "STSong", "SimSun", Georgia, serif; }
  .sans  { font-family: "Noto Sans SC", "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif; }
  .mono  { font-family: "Consolas", "Bahnschrift", monospace; }
"""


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


def _strip_leading_bracket_tag(text: str) -> Tuple[str, str]:
    """Extract optional leading 【Tag】 or [Tag] prefix from an article title."""
    s = _clean_text(text)
    m = re.match(r"^[【\[]([^】\]]{1,12})[】\]]\s*(.+)$", s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", s


def split_article_title_for_cover(
    full_title: str,
    fallback_sub: str = "",
    *,
    is_head: bool = True,
) -> Tuple[str, str, str]:
    """Split a real Stage-6 Chinese article title into (badge_hint, main_headline, sub_line).

    Preserves authentic meaning without blind mid-word truncation.
    """
    badge_hint, core = _strip_leading_bracket_tag(full_title)
    if not core:
        return badge_hint, "前沿科研成果深度解读", _clean_text(fallback_sub)

    # Split on Chinese/English colon or em-dash when both sides are meaningful
    sep_match = re.search(r"^(.{4,28}?)(?:：|:\s+|——|—)\s*(.{6,})$", core)
    if sep_match:
        left = sep_match.group(1).strip()
        right = sep_match.group(2).strip()
        if is_head:
            # For head cover: if left side is "XX团队最新发表于YY", promote right side (core finding) to main headline
            if re.search(r"(团队|课题组|发表于|最新|Nature|Science|Nano|JACS|Angew|Adv\.|自然|科学|EES|Energy)", left, re.I):
                main = right
                sub = left
            else:
                main = left
                sub = right
        else:
            # For sub cover: lead with the punchy hook (left) and use right as crisp subtitle
            main = left
            sub = right
    else:
        main = core
        sub = _clean_text(fallback_sub)

    max_main = 34 if is_head else 26
    if len(main) > max_main:
        # Prefer breaking at a natural punctuation boundary near the limit
        cut = main[:max_main]
        punct = max(cut.rfind("，"), cut.rfind("、"), cut.rfind("："), cut.rfind(" "))
        if punct >= max_main - 10:
            main = cut[:punct].rstrip("，、： ")
        else:
            main = cut.rstrip("，、： ") + "…"

    max_sub = 30 if is_head else 28
    if len(sub) > max_sub:
        sub = sub[: max_sub - 1].rstrip("，、： ") + "…"

    return badge_hint, main, sub


def _encode_figure_data_uri(figure_path: Optional[Path | str]) -> Optional[str]:
    """Encode a local PNG/JPG paper figure as a data URI for offline Playwright rendering."""
    if not figure_path:
        return None
    p = Path(figure_path)
    if not p.is_file():
        return None
    try:
        raw = p.read_bytes()
        if len(raw) < 1024:
            return None
        ext = p.suffix.lower()
        mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except Exception:
        return None


def _generate_fallback_science_svg(seed_text: str, accent: str, accent_soft: str) -> str:
    """Clean dark-mode scientific lattice/contour emblem used only when no paper figure is supplied."""
    h = int(hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(h)
    elems: List[str] = []

    # Concentric scientific diffraction rings + orbital nodes
    cx, cy = 195.0, 165.0
    for r, op, dash in [(125, 0.14, "4 6"), (92, 0.22, ""), (60, 0.30, "2 4"), (30, 0.45, "")]:
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        elems.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{accent}" '
            f'stroke-opacity="{op}" stroke-width="1.2"{dash_attr} />'
        )

    pts: List[Tuple[float, float]] = []
    for k in range(7):
        ang = (k / 7.0) * math.pi * 2 + rng.uniform(-0.18, 0.18)
        rad = rng.uniform(52.0, 118.0)
        pts.append((cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))

    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        elems.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{accent_soft}" stroke-opacity="0.35" stroke-width="1.2" />'
        )
        elems.append(
            f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" '
            f'stroke="{accent}" stroke-opacity="0.20" stroke-width="1" />'
        )

    for idx, (x, y) in enumerate(pts):
        r = 5.5 if idx % 2 == 0 else 3.8
        elems.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{accent}" fill-opacity="0.88" />'
        )
    elems.append(f'<circle cx="{cx}" cy="{cy}" r="7.5" fill="{accent_soft}" />')
    return "\n".join(elems)


def build_head_cover_html(
    account_name: str,
    journal_tag: str,
    headline_line1: str,
    headline_line2: str,
    meta_line: str,
    out_path: Path,
    hero_figure_path: Optional[Path | str] = None,
) -> str:
    """Build 900x383 Scheme-A magazine head cover HTML (Left high-contrast title + Right real figure plate)."""
    is_guoke = "guoke" in str(account_name or "").lower()
    seed = f"{account_name}|{journal_tag}|{headline_line1}|{out_path.name}"

    j_tag = html.escape(_clean_text(journal_tag, "NATURE PORTFOLIO · PAPER REVIEW")[:46].upper())
    title_raw = _clean_text(headline_line1, "前沿学术论文深度精读")
    sub_raw = _clean_text(headline_line2, "")
    meta_raw = _clean_text(meta_line, "前沿科研团队 · 深度图文精读")[:34]
    issue_code = html.escape(_extract_issue_code(out_path))

    # Dynamic typography sizing so real Chinese headlines are large, crisp, and never overflow
    t_len = len(title_raw)
    if t_len <= 16:
        title_size = 33
    elif t_len <= 23:
        title_size = 29
    elif t_len <= 30:
        title_size = 25.5
    else:
        title_size = 23

    title_esc = html.escape(title_raw)
    sub_esc = html.escape(sub_raw)
    meta_esc = html.escape(meta_raw)

    if is_guoke:
        # Deep Pine Emerald & Warm Terracotta-Gold Magazine Theme (《国科低碳视界》)
        bg_grad = "linear-gradient(135deg, #0D2622 0%, #133630 58%, #0A1E1B 100%)"
        glow_color = "rgba(232, 122, 74, 0.22)"
        accent = "#E87A4A"
        accent_soft = "#F6B48F"
        pill_bg = "rgba(232, 122, 74, 0.18)"
        pill_border = "rgba(246, 180, 143, 0.45)"
        masthead = "国科低碳视界"
        masthead_sub = "CARBON & CATALYSIS"
    else:
        # Deep Prussian Navy & Warm Amber Magazine Theme (《成核生长》)
        bg_grad = "linear-gradient(135deg, #0F1D33 0%, #172B4B 58%, #0B1526 100%)"
        glow_color = "rgba(245, 158, 11, 0.20)"
        accent = "#F59E0B"
        accent_soft = "#FCD34D"
        pill_bg = "rgba(245, 158, 11, 0.16)"
        pill_border = "rgba(252, 211, 77, 0.45)"
        masthead = "成核生长"
        masthead_sub = "NUCLEATION & GROWTH"

    fig_uri = _encode_figure_data_uri(hero_figure_path)
    if fig_uri:
        right_panel_html = f"""
        <div class="figure-plate">
          <img class="figure-img" src="{fig_uri}" alt="Paper Figure" />
          <div class="figure-badge mono">ORIGINAL FIGURE · 原文机制图</div>
        </div>
        """
    else:
        fallback_svg = _generate_fallback_science_svg(seed, accent, accent_soft)
        right_panel_html = f"""
        <div class="figure-plate figure-plate-fallback">
          <svg viewBox="0 0 390 330" width="100%" height="100%" preserveAspectRatio="xMidYMid meet">
            {fallback_svg}
          </svg>
          <div class="figure-badge mono">RESEARCH BRIEF · {issue_code}</div>
        </div>
        """

    sub_block = f'<p class="sub sans">{sub_esc}</p>' if sub_esc else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
{COMMON_CSS}
.card {{
  width: 900px; height: 383px;
  position: relative;
  background: {bg_grad};
  display: flex;
  overflow: hidden;
  color: #F8FAFC;
}}
.glow {{
  position: absolute;
  left: -80px; top: -110px;
  width: 420px; height: 420px;
  background: radial-gradient(circle, {glow_color} 0%, rgba(0,0,0,0) 70%);
  pointer-events: none;
}}
.top-stripe {{
  position: absolute; left: 0; top: 0; right: 0; height: 5px;
  background: linear-gradient(90deg, {accent} 0%, {accent_soft} 52%, rgba(255,255,255,0.12) 100%);
  z-index: 5;
}}
.left {{
  width: 492px;
  padding: 26px 26px 22px 34px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  position: relative;
  z-index: 2;
}}
.top-row {{
  display: flex;
  align-items: center;
  gap: 10px;
}}
.journal-pill {{
  display: inline-flex;
  align-items: center;
  gap: 7px;
  background: {pill_bg};
  border: 1px solid {pill_border};
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.7px;
  color: {accent_soft};
  max-width: 420px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.dot {{
  width: 7px; height: 7px; border-radius: 50%;
  background: {accent};
  flex-shrink: 0;
}}
.headline-wrap {{
  border-left: 4px solid {accent};
  padding-left: 16px;
  margin: 6px 0;
}}
.headline {{
  font-size: {title_size}px;
  line-height: 1.32;
  font-weight: 800;
  color: #FFFFFF;
  letter-spacing: -0.2px;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}}
.sub {{
  margin-top: 10px;
  font-size: 14px;
  line-height: 1.45;
  color: #CBD5E1;
  font-weight: 500;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}}
.footer {{
  border-top: 1px solid rgba(255,255,255,0.14);
  padding-top: 11px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}}
.brand {{
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-shrink: 0;
}}
.brand-zh {{
  font-size: 15px;
  font-weight: 800;
  color: {accent_soft};
  letter-spacing: 1px;
}}
.brand-en {{
  font-size: 9.5px;
  letter-spacing: 1.4px;
  color: rgba(255,255,255,0.52);
}}
.meta {{
  font-size: 11.5px;
  color: rgba(255,255,255,0.72);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: right;
}}
.right {{
  flex: 1;
  padding: 20px 22px 20px 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  position: relative;
  z-index: 2;
}}
.figure-plate {{
  width: 100%;
  height: 100%;
  background: #FFFFFF;
  border-radius: 12px;
  padding: 10px 10px 28px 10px;
  box-shadow: 0 14px 32px rgba(0, 0, 0, 0.42), 0 0 0 1px rgba(255,255,255,0.18);
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}}
.figure-plate-fallback {{
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.14);
  padding: 12px;
}}
.figure-img {{
  max-width: 100%;
  max-height: 100%;
  width: auto;
  height: auto;
  object-fit: contain;
  display: block;
}}
.figure-badge {{
  position: absolute;
  right: 10px;
  bottom: 7px;
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.9px;
  color: #475569;
  background: rgba(241, 245, 249, 0.92);
  border: 1px solid rgba(148, 163, 184, 0.35);
  padding: 2px 8px;
  border-radius: 4px;
}}
.figure-plate-fallback .figure-badge {{
  color: {accent_soft};
  background: rgba(15, 23, 42, 0.72);
  border-color: {pill_border};
}}
</style>
</head>
<body>
<div class="card">
  <div class="top-stripe"></div>
  <div class="glow"></div>
  <div class="left">
    <div class="top-row">
      <div class="journal-pill mono"><span class="dot"></span>{j_tag}</div>
    </div>
    <div class="headline-wrap">
      <h1 class="headline sans">{title_esc}</h1>
      {sub_block}
    </div>
    <div class="footer">
      <div class="brand">
        <span class="brand-zh sans">{masthead}</span>
        <span class="brand-en mono">{masthead_sub}</span>
      </div>
      <div class="meta sans">{meta_esc}</div>
    </div>
  </div>
  <div class="right">
    {right_panel_html}
  </div>
</div>
</body>
</html>
"""


def build_sub_cover_html(
    account_name: str,
    category_label: str,
    heading_text: str,
    sub_text: str,
    source_tag: str,
    out_path: Path,
) -> str:
    """Build 500x500 Scheme-A high-contrast typographic editorial card for Slots 2-4."""
    is_guoke = "guoke" in str(account_name or "").lower()
    slot_num = _extract_slot_number(out_path)
    issue_code = html.escape(_extract_issue_code(out_path))

    cat = html.escape(_clean_text(category_label, "前沿专栏")[:10])
    head_raw = _clean_text(heading_text, "前沿科研进展")
    sub_raw = _clean_text(sub_text, "深度解析 · 原创精选")
    src = html.escape(_clean_text(source_tag, "EDITORIAL")[:26].upper())

    h_len = len(head_raw)
    if h_len <= 10:
        head_size = 46
    elif h_len <= 16:
        head_size = 40
    elif h_len <= 22:
        head_size = 34
    else:
        head_size = 30

    head_esc = html.escape(head_raw)
    sub_esc = html.escape(sub_raw)

    # Distinct coordinated accent per slot so Slots 2/3/4 don't look identical
    if is_guoke:
        slot_themes = {
            "02": ("#0F2B26", "#163D36", "#E87A4A", "#FBD0B8"),
            "03": ("#12292E", "#193A42", "#2DD4BF", "#99F6E4"),
            "04": ("#1E2620", "#2A362C", "#F59E0B", "#FDE68A"),
        }
        masthead = "国科低碳视界"
    else:
        slot_themes = {
            "02": ("#111F36", "#1A2F52", "#F59E0B", "#FDE68A"),
            "03": ("#132238", "#1C3454", "#38BDF8", "#BAE6FD"),
            "04": ("#1E1C33", "#2D294D", "#FB7185", "#FECDD3"),
        }
        masthead = "成核生长"

    bg1, bg2, accent, accent_soft = slot_themes.get(slot_num, next(iter(slot_themes.values())))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
{COMMON_CSS}
.card {{
  width: 500px; height: 500px;
  position: relative;
  background: linear-gradient(145deg, {bg1} 0%, {bg2} 100%);
  padding: 34px 36px 28px 36px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  overflow: hidden;
  color: #FFFFFF;
}}
.top-accent {{
  position: absolute; left: 0; top: 0; right: 0; height: 8px;
  background: linear-gradient(90deg, {accent} 0%, {accent_soft} 100%);
}}
.corner-glow {{
  position: absolute; right: -70px; bottom: -70px;
  width: 260px; height: 260px;
  border-radius: 50%;
  background: radial-gradient(circle, {accent}33 0%, rgba(0,0,0,0) 70%);
  pointer-events: none;
}}
.grid-overlay {{
  position: absolute; inset: 0;
  background-image: radial-gradient(rgba(255,255,255,0.06) 1px, transparent 1px);
  background-size: 22px 22px;
  pointer-events: none;
}}
.header {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  position: relative;
  z-index: 2;
}}
.cat-pill {{
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: rgba(255, 255, 255, 0.10);
  border: 1px solid {accent}88;
  border-radius: 8px;
  padding: 6px 14px;
  font-size: 16px;
  font-weight: 700;
  color: {accent_soft};
  letter-spacing: 0.8px;
}}
.cat-dot {{
  width: 8px; height: 8px; border-radius: 50%;
  background: {accent};
}}
.slot-num {{
  font-size: 38px;
  font-weight: 800;
  line-height: 1;
  color: rgba(255, 255, 255, 0.20);
  letter-spacing: -1px;
}}
.center {{
  position: relative;
  z-index: 2;
  margin: 10px 0;
  border-left: 5px solid {accent};
  padding-left: 20px;
}}
.heading {{
  font-size: {head_size}px;
  line-height: 1.28;
  font-weight: 800;
  color: #FFFFFF;
  letter-spacing: -0.3px;
  display: -webkit-box;
  -webkit-line-clamp: 4;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}}
.sub {{
  margin-top: 16px;
  font-size: 17px;
  line-height: 1.48;
  color: #CBD5E1;
  font-weight: 500;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}}
.footer {{
  position: relative;
  z-index: 2;
  border-top: 1px solid rgba(255, 255, 255, 0.16);
  padding-top: 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}}
.brand {{
  font-size: 16px;
  font-weight: 800;
  color: {accent_soft};
  letter-spacing: 1px;
}}
.meta-right {{
  font-size: 11px;
  color: rgba(255, 255, 255, 0.56);
  letter-spacing: 0.8px;
}}
</style>
</head>
<body>
<div class="card">
  <div class="top-accent"></div>
  <div class="grid-overlay"></div>
  <div class="corner-glow"></div>
  <div class="header">
    <div class="cat-pill sans"><span class="cat-dot"></span>{cat}</div>
    <div class="slot-num mono">{slot_num}</div>
  </div>
  <div class="center">
    <h1 class="heading sans">{head_esc}</h1>
    <p class="sub sans">{sub_esc}</p>
  </div>
  <div class="footer">
    <span class="brand sans">{masthead}</span>
    <span class="meta-right mono">{src} · {issue_code}</span>
  </div>
</div>
</body>
</html>
"""


def _render_html_to_png(html_doc: str, out_path: Path, width: int, height: int) -> Path:
    """Render an offline HTML document to a deterministic PNG via ephemeral headless Chromium/Edge."""
    if sync_playwright is None:
        raise RuntimeError("Playwright is not installed; cannot render editorial cover.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        launch_errors = []
        browser = None
        for kwargs in (
            {"channel": "msedge", "headless": True},
            {"headless": True},
        ):
            try:
                browser = p.chromium.launch(**kwargs)
                break
            except Exception as exc:
                launch_errors.append(str(exc))
        if browser is None:
            raise RuntimeError(f"Failed to launch headless browser for cover render: {launch_errors}")
        try:
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            page.set_content(html_doc, wait_until="load")
            page.screenshot(path=str(out_path), type="png", clip={"x": 0, "y": 0, "width": width, "height": height})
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
    hero_figure_path: Optional[Path | str] = None,
) -> Path:
    """Copy the zero-text static brand head cover (900x383) if available; fallback to HTML render."""
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    static_src = get_static_brand_cover_path(account_name, is_head=True)
    if static_src.is_file():
        if static_src.resolve() != dst.resolve():
            shutil.copy2(static_src, dst)
        return dst
    html_doc = build_head_cover_html(
        account_name=account_name,
        journal_tag=journal_tag,
        headline_line1=headline_line1,
        headline_line2=headline_line2,
        meta_line=meta_line,
        out_path=dst,
        hero_figure_path=hero_figure_path,
    )
    return _render_html_to_png(html_doc, dst, 900, 383)


def render_editorial_sub_cover(
    out_path: Path,
    account_name: str,
    category_label: str,
    heading_text: str,
    sub_text: str,
    source_tag: str,
) -> Path:
    """Copy the zero-text static brand sub cover (500x500) if available; fallback to HTML render."""
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    static_src = get_static_brand_cover_path(account_name, is_head=False)
    if static_src.is_file():
        if static_src.resolve() != dst.resolve():
            shutil.copy2(static_src, dst)
        return dst
    html_doc = build_sub_cover_html(
        account_name=account_name,
        category_label=category_label,
        heading_text=heading_text,
        sub_text=sub_text,
        source_tag=source_tag,
        out_path=dst,
    )
    return _render_html_to_png(html_doc, dst, 500, 500)
