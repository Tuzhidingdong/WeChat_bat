from PIL import Image, ImageDraw, ImageFont
from pathlib import Path

def create_today_chenghue_cover(out_path: Path):
    W, H = 900, 383
    im = Image.new("RGB", (W, H), "#0b1528") # Deep cosmic sapphire/navy
    draw = ImageDraw.Draw(im)
    
    # Elegant vertical gradient accent
    for y in range(H):
        alpha = int(45 * (y / H))
        draw.line([(0, y), (W, y)], fill=(int(11 + alpha*0.4), int(21 + alpha*0.8), int(40 + alpha*1.2)))
        
    # Top banner bar in cyan-teal
    draw.rectangle([(0, 0), (W, 8)], fill="#00b4d8")
    
    # Outer subtle border
    draw.rectangle([(16, 16), (W - 16, H - 16)], outline="#1d3557", width=2)
    
    # Fonts
    font_path = "C:/Windows/Fonts/msyh.ttc"
    font_tag = ImageFont.truetype(font_path, 22)
    font_title = ImageFont.truetype(font_path, 33)
    font_sub = ImageFont.truetype(font_path, 31)
    font_meta = ImageFont.truetype(font_path, 20)
    
    # Tag Pill
    draw.rounded_rectangle([(48, 45), (420, 85)], radius=6, fill="#122b49", outline="#0077b6", width=1)
    draw.text((62, 51), "Nature Communications 2024 · 论文精读", font=font_tag, fill="#90e0ef")
    
    # Titles
    draw.text((48, 115), "Nat. Commun. 纯液态金属晶体生长动力学：", font=font_title, fill="#ffffff")
    draw.text((48, 175), "固-液界面两步耦合与联合扩散/碰撞理论模型", font=font_sub, fill="#48cae4")
    
    # Divider line
    draw.line([(48, 245), (W - 48, 245)], fill="#1f4068", width=2)
    
    # Footer Meta
    draw.text((48, 275), "英国布鲁奈尔大学 Hua Men ｜ 终结深过冷晶体生长速率经典学派百年争议", font=font_meta, fill="#a0c4e2")
    draw.text((48, 315), "【成核生长】专业学术专栏 ｜ 100% 深度全景图文精读", font=font_meta, fill="#5390d9")
    
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(str(out_path), "PNG")
    print(f"[+] Created Chenghue Liquid Metal Cover: {out_path} ({out_path.stat().st_size} bytes)")

if __name__ == "__main__":
    create_today_chenghue_cover(Path("data/covers/slot1_chenghue_liquid_metal_cover.png"))
