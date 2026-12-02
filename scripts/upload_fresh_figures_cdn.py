"""Upload fresh figures to WeChat CDN for both accounts."""
import json
import re
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

def upload_account_figures(account_key: str, fig_dir: Path, fig_names: list[str]) -> dict[str, str]:
    with open('config/accounts.json', 'r', encoding='utf-8') as f:
        acc_config = json.load(f)
    acc = acc_config['accounts'][account_key]
    cdn_map = {}
    
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            acc['profile_dir'],
            channel='msedge',
            headless=True,
            args=['--no-first-run', '--disable-background-networking']
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded')
        page.wait_for_timeout(2000)
        m = re.search(r'token=(\d+)', page.url)
        if not m:
            ctx.close()
            raise RuntimeError(f"Session not logged in for {account_key}")
        token = m.group(1)
        
        filepage_url = f'https://mp.weixin.qq.com/cgi-bin/filepage?token={token}&lang=zh_CN&type=2'
        page.goto(filepage_url, wait_until='domcontentloaded')
        page.wait_for_timeout(2000)
        
        # Check existing items
        res = page.evaluate("""async (t) => {
            const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=50');
            return await resp.json();
        }""", token)
        items = res.get('page_info', {}).get('file_item', [])
        
        for name in fig_names:
            p_file = fig_dir / name
            matched = [it for it in items if it.get('name') == name and it.get('cdn_url')]
            if matched:
                cdn_map[name] = matched[0]['cdn_url']
                print(f"  [Cached] {name} -> {matched[0]['cdn_url'][:55]}...")
            else:
                print(f"  Uploading {name} ({p_file.stat().st_size} bytes)...")
                page.locator('input[type="file"]').first.set_input_files(str(p_file.resolve()))
                page.wait_for_timeout(3500)
                res_up = page.evaluate("""async (t) => {
                    const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=5');
                    return await resp.json();
                }""", token)
                latest = res_up.get('page_info', {}).get('file_item', [])
                if latest:
                    cdn_map[name] = latest[0]['cdn_url']
                    print(f"  -> Uploaded! {latest[0]['cdn_url'][:55]}...")
        ctx.close()
    return cdn_map

if __name__ == '__main__':
    print("Uploading Guoke figures...")
    guoke_figs = ['fig_1_full_pdf.png', 'fig_2_full_pdf.png', 'fig_3_full_pdf.png', 'fig_4_full_pdf.png', 'fig_5_full_pdf.png']
    g_map = upload_account_figures(
        'guoke_lowcarbon',
        Path('data/literature_cache/10_1038_s41467-024-46553-9/pdf_extracted/figures'),
        guoke_figs
    )
    with open('data/guoke_fresh_cdn_map.json', 'w', encoding='utf-8') as f:
        json.dump(g_map, f, indent=2)
    print("Guoke figures upload complete!\n")

    print("Uploading Chenghue figures...")
    chenghue_figs = ['fig_1_full_pdf.png', 'fig_2_full_pdf.png', 'fig_3_full_pdf.png', 'fig_4_full_pdf.png', 'fig_5_full_pdf.png']
    c_map = upload_account_figures(
        'research_subscription',
        Path('data/literature_cache/10_1038_s41467-024-50182-7/pdf_extracted/figures'),
        chenghue_figs
    )
    with open('data/chenghue_fresh_cdn_map.json', 'w', encoding='utf-8') as f:
        json.dump(c_map, f, indent=2)
    print("Chenghue figures upload complete!")
