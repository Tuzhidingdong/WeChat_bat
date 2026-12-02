import sys, os
sys.path.insert(0, os.path.abspath("."))
from pathlib import Path
import json
from scripts.upload_assets import get_or_upload_file

cover_path = Path("data/covers/slot1_chenghue_liquid_metal_cover.png")
res = get_or_upload_file("research_subscription", cover_path)
print("Uploaded Cover Result:")
print(json.dumps(res, indent=2, ensure_ascii=False))

with open("data/chenghue_today_cover_info.json", "w", encoding="utf-8") as f:
    json.dump(res, f, ensure_ascii=False, indent=2)
