import sys, os
sys.path.insert(0, os.path.abspath("."))
import re
from scripts.render_wechat import render
from scripts.build_and_ingest_today_drafts import CHENGHUE_SLOT1_MD

html = render(CHENGHUE_SLOT1_MD, metadata={'account_key': 'research_subscription', 'pillar_id': 'literature_manuscript'})
imgs = re.findall(r'<img[^>]+(?:src|data-src)="([^"]+)"', html)
print('Total figures in rendered HTML:', len(imgs))
for i, img in enumerate(imgs):
    print(i, img[:80])

with open("data/chenghue_slot1_rendered_sample.html", "w", encoding="utf-8") as f:
    f.write(html)
print("Saved rendered HTML to data/chenghue_slot1_rendered_sample.html")
