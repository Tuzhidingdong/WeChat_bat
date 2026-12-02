import json
from playwright.sync_api import sync_playwright

with open('config/accounts.json', 'r', encoding='utf-8') as f:
    cfg = json.load(f)
accs = cfg.get('accounts', cfg)

with sync_playwright() as p:
    for name, acc in accs.items():
        ctx = p.chromium.launch_persistent_context(acc['profile_dir'], channel='msedge', headless=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto('https://mp.weixin.qq.com/')
        page.wait_for_timeout(2000)
        tok = page.url.split('token=')[1].split('&')[0]
        res = page.evaluate('''async (t) => {
            const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=20');
            return await resp.json();
        }''', tok)
        items = res.get('page_info', {}).get('file_item', [])
        print(f"=== {acc['display_name']} ({name}) items: {len(items)} ===")
        for it in items[:10]:
            print(f"  name: {it.get('name')}, file_id: {it.get('file_id')}, url: {it.get('cdn_url', '')[:50]}")
        ctx.close()
