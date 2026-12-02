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
    
    # Scroll the editor container or window
    page.evaluate("window.scrollBy(0, 1000)")
    page.wait_for_timeout(1500)
    s1 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_editor_fig1_verified.png"
    page.screenshot(path=s1, full_page=False)
    print("Scrolled 1 saved:", s1)
    
    page.evaluate("window.scrollBy(0, 1200)")
    page.wait_for_timeout(1500)
    s2 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_editor_fig23_verified.png"
    page.screenshot(path=s2, full_page=False)
    print("Scrolled 2 saved:", s2)
    
    page.evaluate("window.scrollBy(0, 1500)")
    page.wait_for_timeout(1500)
    s3 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_editor_fig4_verified.png"
    page.screenshot(path=s3, full_page=False)
    print("Scrolled 3 saved:", s3)
    
    ctx.close()
