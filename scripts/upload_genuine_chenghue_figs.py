import sys, os
sys.path.insert(0, os.path.abspath("."))
from pathlib import Path
import json, shutil
from playwright.sync_api import sync_playwright
import re

fig_map = {
    "chenghue_2024_50182_fig1.png": Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures/fig_2_full_pdf.png"),
    "chenghue_2024_50182_fig2.png": Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures/fig_3_full_pdf.png"),
    "chenghue_2024_50182_fig3.png": Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures/fig_4_full_pdf.png"),
    "chenghue_2024_50182_fig4.png": Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures/fig_5_full_pdf.png"),
    "chenghue_2024_50182_fig5.png": Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures/fig_6_full_pdf.png")
}

stage_dir = Path("data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/staged_figures")
stage_dir.mkdir(parents=True, exist_ok=True)

staged_files = []
for new_name, src_path in fig_map.items():
    dst = stage_dir / new_name
    shutil.copy2(src_path, dst)
    staged_files.append(dst)
    print(f"Staged: {dst} ({dst.stat().st_size} bytes)")

with open("config/accounts.json", "r", encoding="utf-8") as f:
    acc_config = json.load(f)
acc = acc_config["accounts"]["research_subscription"]

cdn_result = {}

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(
        acc["profile_dir"],
        channel="msedge",
        headless=True,
        args=["--no-first-run", "--disable-background-networking"]
    )
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    m = re.search(r"token=(\d+)", page.url)
    if not m:
        ctx.close()
        raise RuntimeError("Session expired for research_subscription")
    token = m.group(1)
    
    filepage_url = f"https://mp.weixin.qq.com/cgi-bin/filepage?token={token}&lang=zh_CN&type=2"
    page.goto(filepage_url, wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    
    res = page.evaluate("""async (t) => {
        const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=100');
        return await resp.json();
    }""", token)
    items = res.get("page_info", {}).get("file_item", [])
    
    for fpath in staged_files:
        abs_p = fpath.resolve()
        matched = [it for it in items if it.get("name") == abs_p.name and it.get("cdn_url")]
        if matched:
            cdn_url = matched[0]["cdn_url"]
            cdn_result[abs_p.name] = cdn_url
            print(f"  [Cached] {abs_p.name} -> {cdn_url[:60]}...")
        else:
            print(f"  Uploading {abs_p.name} ({abs_p.stat().st_size} bytes)...")
            page.locator('input[type="file"]').first.set_input_files(str(abs_p))
            page.wait_for_timeout(4500)
            res_up = page.evaluate("""async (t) => {
                const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=5');
                return await resp.json();
            }""", token)
            latest = res_up.get("page_info", {}).get("file_item", [])
            if not latest or not latest[0].get("cdn_url"):
                raise RuntimeError(f"Upload failed for {abs_p.name}")
            cdn_url = latest[0]["cdn_url"]
            cdn_result[abs_p.name] = cdn_url
            items.insert(0, latest[0])
            print(f"  [Uploaded] {abs_p.name} -> {cdn_url[:60]}...")
            page.wait_for_timeout(1000)
            
    ctx.close()

with open("data/chenghue_genuine_cdn_map.json", "w", encoding="utf-8") as f:
    json.dump(cdn_result, f, ensure_ascii=False, indent=2)

print("\nAll genuine figures uploaded successfully:")
print(json.dumps(cdn_result, ensure_ascii=False, indent=2))
