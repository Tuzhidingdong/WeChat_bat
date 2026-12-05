"""Generates publication-grade dedicated covers (900x383) for WeChat Official Accounts.
"""
from PIL import Image, ImageDraw, ImageFont
from pathlib import Path

def create_guoke_cover(out_path: Path):
    W, H = 900, 383
    im = Image.new("RGB", (W, H), "#0b251e") # Deep emerald
    draw = ImageDraw.Draw(im)
    
    # Gradient accent
    for y in range(H):
        alpha = int(35 * (y / H))
        draw.line([(0, y), (W, y)], fill=(11, int(37 + alpha), int(30 + alpha*0.8)))
        
    # Top banner bar
    draw.rectangle([(0, 0), (W, 8)], fill="#218c72")
    
    # Border
    draw.rectangle([(16, 16), (W - 16, H - 16)], outline="#1e4e42", width=2)
    
    # Fonts
    font_path = "C:/Windows/Fonts/msyh.ttc"
    font_tag = ImageFont.truetype(font_path, 22)
    font_title = ImageFont.truetype(font_path, 34)
    font_sub = ImageFont.truetype(font_path, 32)
    font_meta = ImageFont.truetype(font_path, 20)
    
    # Tag Pill
    draw.rounded_rectangle([(48, 45), (420, 85)], radius=6, fill="#175043", outline="#29846d", width=1)
    draw.text((62, 51), "Nature Communications 2024 · 论文精读", font=font_tag, fill="#6fe3c5")
    
    # Titles
    draw.text((48, 115), "中科大高敏锐团队 Nat. Commun.：", font=font_title, fill="#ffffff")
    draw.text((48, 175), "铁-氮-碳催化剂远程序调控高效 CO2 电还原", font=font_sub, fill="#a3e6d5")
    
    # Divider line
    draw.line([(48, 245), (W - 48, 245)], fill="#1f584b", width=2)
    
    # Footer Meta
    draw.text((48, 275), "中国科学技术大学 ｜ 原位谱学与理论计算揭示邻近 Fe-N4 位点协同强化机制", font=font_meta, fill="#88b3a7")
    draw.text((48, 315), "【国科低碳视界】独家首发 ｜ 100% 深度全景图文精读", font=font_meta, fill="#529986")
    
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(str(out_path), "PNG")
    print(f"[+] Created Guoke cover: {out_path} ({out_path.stat().st_size} bytes)")

def create_chenghue_cover(out_path: Path):
    W, H = 900, 383
    im = Image.new("RGB", (W, H), "#0d1b2a") # Deep midnight blue
    draw = ImageDraw.Draw(im)
    
    # Gradient accent
    for y in range(H):
        alpha = int(40 * (y / H))
        draw.line([(0, y), (W, y)], fill=(int(13 + alpha*0.5), int(27 + alpha*0.8), int(42 + alpha)))
        
    # Top banner bar
    draw.rectangle([(0, 0), (W, 8)], fill="#1b9aaa")
    
    # Border
    draw.rectangle([(16, 16), (W - 16, H - 16)], outline="#204060", width=2)
    
    # Fonts
    font_path = "C:/Windows/Fonts/msyh.ttc"
    font_tag = ImageFont.truetype(font_path, 22)
    font_title = ImageFont.truetype(font_path, 34)
    font_sub = ImageFont.truetype(font_path, 32)
    font_meta = ImageFont.truetype(font_path, 20)
    
    # Tag Pill
    draw.rounded_rectangle([(48, 45), (420, 85)], radius=6, fill="#163854", outline="#206a9c", width=1)
    draw.text((62, 51), "Nature Communications 2024 · 论文精读", font=font_tag, fill="#64dfdf")
    
    # Titles
    draw.text((48, 115), "中科院宁波材料所姚霞银团队 Nat. Commun.：", font=font_title, fill="#ffffff")
    draw.text((48, 175), "调控锂电解质界面扩散能垒构筑无枝晶固态电池", font=font_sub, fill="#90e0ef")
    
    # Divider line
    draw.line([(48, 245), (W - 48, 245)], fill="#1d486e", width=2)
    
    # Footer Meta
    draw.text((48, 275), "宁波材料所 & UT Austin ｜ 经典成核动力学推演与固态相界原位表征", font=font_meta, fill="#8cb3d9")
    draw.text((48, 315), "【成核生长】专业学术专栏 ｜ 100% 深度全景图文精读", font=font_meta, fill="#538cb8")
    
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(str(out_path), "PNG")
    print(f"[+] Created Chenghue cover: {out_path} ({out_path.stat().st_size} bytes)")

if __name__ == "__main__":
    create_guoke_cover(Path("data/covers/slot1_guoke_co2_cover.png"))
    create_chenghue_cover(Path("data/covers/slot1_chenghue_lithium_cover.png"))
