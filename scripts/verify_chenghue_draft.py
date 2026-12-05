import json
import re
from playwright.sync_api import sync_playwright

with open('config/accounts.json', 'r', encoding='utf-8') as f:
    acc = json.load(f)['accounts']['research_subscription']

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(acc['profile_dir'], channel='msedge', headless=True)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded')
    token = re.search(r'token=(\d+)', page.url).group(1)
    
    # Query appmsg info for 100000276
    res = page.evaluate("""async (t) => {
        const resp = await fetch('/cgi-bin/appmsg?action=edit&appmsgid=100000276&token=' + t + '&lang=zh_CN&f=json');
        return await resp.json();
    }""", token)
    appmsg = res.get('app_msg_info', {})
    items = appmsg.get('item', [])
    print(f'Items in draft 100000276: {len(items)}')
    if items:
        slot1 = items[0]
        print('Slot 1 Title:', slot1.get('title'))
        print('Slot 1 Cover cdn_url:', slot1.get('cdn_url'))
        content = slot1.get('content', '')
        imgs = re.findall(r'<img[^>]+(?:src|data-src)=["\'](.*?)["\']', content)
        print(f'Slot 1 Content length: {len(content)}, Images found: {len(imgs)}')
        for idx, img in enumerate(imgs, 1):
            print(f'  Img {idx}: {img[:80]}...')
            
    # Also take screenshot of draft box
    draft_box_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
    page.goto(draft_box_url, wait_until='domcontentloaded')
    page.wait_for_timeout(3000)
    ss_path = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_draft_box_fixed.png"
    page.screenshot(path=ss_path, full_page=False)
    print("Screenshot saved to:", ss_path)
    ctx.close()
