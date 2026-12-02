"""generate_all_standard_covers.py
==================================
Generates publication-grade dedicated covers following strict naming conventions:
- Slot 1 Head Covers: 900x383 (2.35:1)
- Slots 2-4 Sub Covers: 500x500 (1:1)
"""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import shutil

FONT_PATH = "C:/Windows/Fonts/msyh.ttc"
COVERS_DIR = Path("data/covers")
COVERS_DIR.mkdir(parents=True, exist_ok=True)

def make_sub_cover(out_path: Path, bg_color: str, border_color: str, tag_text: str, title_text: str, heading_text: str, sub_text: str, tag_color="#64dfdf", accent_bar="#00b4d8"):
    W, H = 500, 500
    im = Image.new("RGB", (W, H), bg_color)
    draw = ImageDraw.Draw(im)
    
    # Subtle gradient
    for y in range(H):
        alpha = int(35 * (y / H))
        r, g, b = im.getpixel((0, y))
        draw.line([(0, y), (W, y)], fill=(min(255, r + alpha//2), min(255, g + alpha), min(255, b + alpha)))
        
    # Top accent line
    draw.rectangle([(0, 0), (W, 6)], fill=accent_bar)
    # Border
    draw.rectangle([(12, 12), (W - 12, H - 12)], outline=border_color, width=2)
    
    font_tag = ImageFont.truetype(FONT_PATH, 19)
    font_category = ImageFont.truetype(FONT_PATH, 24)
    font_heading = ImageFont.truetype(FONT_PATH, 36)
    font_sub = ImageFont.truetype(FONT_PATH, 24)
    
    # Category pill
    draw.rounded_rectangle([(36, 40), (220, 80)], radius=6, fill=border_color, outline=accent_bar, width=1)
    draw.text((48, 47), f"【 {title_text} 】", font=font_category, fill="#ffffff")
    
    # Heading & Sub
    draw.text((36, 125), heading_text, font=font_heading, fill="#ffffff")
    draw.text((36, 185), sub_text, font=font_sub, fill=tag_color)
    
    # Center divider
    draw.line([(36, 260), (W - 36, 260)], fill=border_color, width=2)
    
    # Bottom tag
    draw.text((36, 320), "前沿学术专栏 · 深度聚焦", font=font_tag, fill="#88a0b0")
    draw.text((36, 380), f"专栏：{tag_text}", font=font_tag, fill=accent_bar)
    draw.text((36, 430), "权威信源 ｜ 原创学术解读", font=font_tag, fill="#627888")
    
    im.save(str(out_path), "PNG")
    print(f"[+] Created Sub Cover: {out_path.name}")

def make_guoke_head_cover(out_path: Path):
    W, H = 900, 383
    im = Image.new("RGB", (W, H), "#0b231d") # Deep emerald
    draw = ImageDraw.Draw(im)
    
    for y in range(H):
        alpha = int(40 * (y / H))
        draw.line([(0, y), (W, y)], fill=(11, int(35 + alpha*0.8), int(29 + alpha*0.6)))
        
    draw.rectangle([(0, 0), (W, 8)], fill="#218c72")
    draw.rectangle([(16, 16), (W - 16, H - 16)], outline="#1e4e42", width=2)
    
    font_tag = ImageFont.truetype(FONT_PATH, 22)
    font_title = ImageFont.truetype(FONT_PATH, 32)
    font_sub = ImageFont.truetype(FONT_PATH, 30)
    font_meta = ImageFont.truetype(FONT_PATH, 20)
    
    # Tag Pill
    draw.rounded_rectangle([(48, 45), (420, 85)], radius=6, fill="#175043", outline="#29846d", width=1)
    draw.text((62, 51), "Nature Communications 2024 · 论文精读", font=font_tag, fill="#6fe3c5")
    
    # Titles
    draw.text((48, 115), "Nat. Commun. 工业级高电流密度析氢催化剂：", font=font_title, fill="#ffffff")
    draw.text((48, 175), "缺陷碳桥联 Ni 单原子与 Ru 纳米颗粒协同突破 1000 mA/cm²", font=font_sub, fill="#a3e6d5")
    
    draw.line([(48, 245), (W - 48, 245)], fill="#1f584b", width=2)
    
    draw.text((48, 275), "清华大学 & 中科大 ｜ 原位拉曼与理论计算揭示跨缺陷碳桥长程电子协同转移机制", font=font_meta, fill="#88b3a7")
    draw.text((48, 315), "【国科低碳视界】独家首发 ｜ 100% 深度全景图文精读", font=font_meta, fill="#529986")
    
    im.save(str(out_path), "PNG")
    print(f"[+] Created Guoke Head Cover: {out_path.name}")

def main():
    # 1. Guoke Head Cover
    g_head = COVERS_DIR / "cover_head_guoke_10_1038_s41467-024-46553-9_20261111.png"
    make_guoke_head_cover(g_head)
    
    # 2. Guoke Sub Covers (1:1, 500x500)
    make_sub_cover(
        COVERS_DIR / "cover_sub_guoke_industrial_rd_20261111.png",
        bg_color="#091f1a", border_color="#184a3e",
        tag_text="中国科学院大连化物所",
        title_text="科技要闻",
        heading_text="微反应器连续流动",
        sub_text="千吨级绿色甲醇电催化转化",
        tag_color="#6fe3c5", accent_bar="#218c72"
    )
    make_sub_cover(
        COVERS_DIR / "cover_sub_guoke_research_data_20261111.png",
        bg_color="#0a1d22", border_color="#1a4855",
        tag_text="科技部国家重点研发计划",
        title_text="政策解读",
        heading_text="2026 氢能与储能",
        sub_text="重点专项申报与产学研协同",
        tag_color="#70e2f5", accent_bar="#1798b0"
    )
    make_sub_cover(
        COVERS_DIR / "cover_sub_guoke_computational_chemistry_20261111.png",
        bg_color="#0b1b24", border_color="#1a4059",
        tag_text="CP2K 2025.1 · GAPW 算法",
        title_text="计算实战",
        heading_text="表面析氢自由能",
        sub_text="火山型活性曲线自动化计算",
        tag_color="#72c7f5", accent_bar="#1d84b8"
    )
    
    # 3. Chenghue Head Cover
    c_head_src = COVERS_DIR / "slot1_chenghue_liquid_metal_cover.png"
    c_head = COVERS_DIR / "cover_head_chenghue_10_1038_s41467-024-50182-7_20261111.png"
    shutil.copy2(c_head_src, c_head)
    print(f"[+] Chenghue Head Cover ready: {c_head.name}")
    
    # 4. Chenghue Sub Covers (1:1, 500x500)
    make_sub_cover(
        COVERS_DIR / "cover_sub_chenghue_scientific_agents_20261111.png",
        bg_color="#0b1626", border_color="#18365a",
        tag_text="原位冷冻电镜 · Cs-STEM",
        title_text="显微前沿",
        heading_text="Cryo-STEM 实景",
        sub_text="捕捉固液相界预成核团簇动态",
        tag_color="#90e0ef", accent_bar="#00b4d8"
    )
    make_sub_cover(
        COVERS_DIR / "cover_sub_chenghue_research_data_20261111.png",
        bg_color="#0d1b2a", border_color="#1d3f63",
        tag_text="国家自然科学基金 E 科学部",
        title_text="基金指南",
        heading_text="2026 国家自然科学基金",
        sub_text="金属结晶凝固与组织调控导向",
        tag_color="#90caf9", accent_bar="#1976d2"
    )
    make_sub_cover(
        COVERS_DIR / "cover_sub_chenghue_computational_chemistry_20261111.png",
        bg_color="#0a1824", border_color="#193854",
        tag_text="LAMMPS · OVITO 拓扑分析",
        title_text="模拟实操",
        heading_text="LAMMPS 凝固模拟",
        sub_text="Voronoi 多面体拓扑序参量计算",
        tag_color="#80deea", accent_bar="#0097a7"
    )

if __name__ == "__main__":
    main()
