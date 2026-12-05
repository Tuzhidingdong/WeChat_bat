import sys, os
sys.path.insert(0, os.path.abspath("."))
import json, re
from playwright.sync_api import sync_playwright

with open('config/accounts.json', 'r', encoding='utf-8') as f:
    acc = json.load(f)['accounts']['guoke_lowcarbon']

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(acc['profile_dir'], channel='msedge', headless=True)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded')
    token = re.search(r'token=(\d+)', page.url).group(1)
    
    # Save draft box screenshot
    list_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
    page.goto(list_url, wait_until='domcontentloaded')
    page.wait_for_timeout(3500)
    ss1 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/guoke_current_draft_box.png"
    page.screenshot(path=ss1, full_page=False)
    print("Guoke draft box screenshot saved to:", ss1)
    
    # Save editor Slot 1 screenshot
    edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid=100000255&token={token}&lang=zh_CN"
    page.goto(edit_url, wait_until='domcontentloaded')
    page.wait_for_timeout(4500)
    ss2 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/guoke_current_editor_slot1.png"
    page.screenshot(path=ss2, full_page=False)
    print("Guoke editor Slot 1 screenshot saved to:", ss2)
    ctx.close()
