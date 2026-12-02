"""upload_standardized_assets.py
================================
Uploads all standardized covers and in-article figures for both accounts.
Outputs:
- data/guoke_standard_assets.json
- data/chenghue_standard_assets.json
"""
import sys, os
sys.path.insert(0, os.path.abspath("."))
from pathlib import Path
import json, shutil, re
from playwright.sync_api import sync_playwright

def stage_guoke_figures():
    src_dir = Path("data/literature_cache/10_1038_s41467-024-46553-9/pdf_extracted/figures")
    stage_dir = Path("data/literature_cache/10_1038_s41467-024-46553-9/pdf_extracted/standard_figures")
    stage_dir.mkdir(parents=True, exist_ok=True)
    
    staged = []
    # Fig 1 to Fig 5 from bundle
    for i in range(1, 6):
        src = src_dir / f"fig_{i}_full_pdf.png"
        dst_name = f"paper_guoke_10_1038_s41467-024-46553-9_20261111_fig{i}.png"
        dst = stage_dir / dst_name
        shutil.copy2(src, dst)
        staged.append(dst)
        print(f"Staged Guoke Fig {i}: {dst_name} ({dst.stat().st_size} bytes)")
    return staged

def upload_files_to_account(account_key: str, file_paths: list[Path]) -> dict[str, dict]:
    with open("config/accounts.json", "r", encoding="utf-8") as f:
        acc_config = json.load(f)
    acc = acc_config["accounts"][account_key]
    
    print(f"\n[Upload] Uploading {len(file_paths)} assets for 【{acc['display_name']}】...")
    result_map = {}
    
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
            raise RuntimeError(f"Session expired for {account_key}")
        token = m.group(1)
        
        filepage_url = f"https://mp.weixin.qq.com/cgi-bin/filepage?token={token}&lang=zh_CN&type=2"
        page.goto(filepage_url, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        
        res = page.evaluate("""async (t) => {
            const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=100');
            return await resp.json();
        }""", token)
        items = res.get("page_info", {}).get("file_item", [])
        
        for fp in file_paths:
            abs_p = fp.resolve()
            matched = [it for it in items if it.get("name") == abs_p.name and it.get("cdn_url")]
            if matched:
                fid = matched[0]["file_id"]
                cdn_url = matched[0]["cdn_url"]
                result_map[abs_p.name] = {"file_id": fid, "cdn_url": cdn_url, "name": abs_p.name}
                print(f"  [Cached] {abs_p.name} (fid={fid}) -> {cdn_url[:55]}...")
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
                fid = latest[0]["file_id"]
                cdn_url = latest[0]["cdn_url"]
                result_map[abs_p.name] = {"file_id": fid, "cdn_url": cdn_url, "name": abs_p.name}
                items.insert(0, latest[0])
                print(f"  [Uploaded] {abs_p.name} (fid={fid}) -> {cdn_url[:55]}...")
                page.wait_for_timeout(1000)
        ctx.close()
    return result_map

def main():
    covers_dir = Path("data/covers")
    
    # 1. Guoke uploads: 1 Head Cover + 3 Sub Covers + 5 Figures
    guoke_figs = stage_guoke_figures()
    guoke_files = [
        covers_dir / "cover_head_guoke_10_1038_s41467-024-46553-9_20261111.png",
        covers_dir / "cover_sub_guoke_industrial_rd_20261111.png",
        covers_dir / "cover_sub_guoke_research_data_20261111.png",
        covers_dir / "cover_sub_guoke_computational_chemistry_20261111.png",
    ] + guoke_figs
    
    guoke_results = upload_files_to_account("guoke_lowcarbon", guoke_files)
    with open("data/guoke_standard_assets.json", "w", encoding="utf-8") as f:
        json.dump(guoke_results, f, ensure_ascii=False, indent=2)
    print("\n[+] Guoke Assets Uploaded & Saved to data/guoke_standard_assets.json")
    
    # 2. Chenghue uploads: 3 Sub Covers (Slot 1 head cover and 5 figures are already in Chenghue's library)
    chenghue_files = [
        covers_dir / "cover_sub_chenghue_scientific_agents_20261111.png",
        covers_dir / "cover_sub_chenghue_research_data_20261111.png",
        covers_dir / "cover_sub_chenghue_computational_chemistry_20261111.png"
    ]
    chenghue_sub_results = upload_files_to_account("research_subscription", chenghue_files)
    
    # Load previously uploaded Chenghue head cover & figures
    with open("data/chenghue_today_cover_info.json", "r", encoding="utf-8") as f:
        c_head_info = json.load(f)
    with open("data/chenghue_genuine_cdn_map.json", "r", encoding="utf-8") as f:
        c_figs_map = json.load(f)
        
    chenghue_all_assets = {
        "head_cover": c_head_info,
        "figures": c_figs_map,
        "sub_covers": chenghue_sub_results
    }
    with open("data/chenghue_standard_assets.json", "w", encoding="utf-8") as f:
        json.dump(chenghue_all_assets, f, ensure_ascii=False, indent=2)
    print("\n[+] Chenghue Assets Saved to data/chenghue_standard_assets.json")

if __name__ == "__main__":
    main()
