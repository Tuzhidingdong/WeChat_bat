import sys, os
sys.path.insert(0, os.path.abspath("."))
import json, re
from playwright.sync_api import sync_playwright

with open('config/accounts.json', 'r', encoding='utf-8') as f:
    acc = json.load(f)['accounts']['research_subscription']

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(acc['profile_dir'], channel='msedge', headless=True)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded')
    token = re.search(r'token=(\d+)', page.url).group(1)
    
    edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid=100000276&token={token}&lang=zh_CN"
    page.goto(edit_url, wait_until='domcontentloaded')
    page.wait_for_timeout(4500)
    
    # Scroll to the bottom of the editor window
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(2000)
    s_bottom = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_editor_bottom_verified.png"
    page.screenshot(path=s_bottom, full_page=False)
    print("Bottom screenshot saved:", s_bottom)
    
    ctx.close()
