import sys, os
sys.path.insert(0, os.path.abspath("."))
import json, re
from playwright.sync_api import sync_playwright

def verify_account(account_key: str, appmsgid: str, out_prefix: str):
    with open('config/accounts.json', 'r', encoding='utf-8') as f:
        acc = json.load(f)['accounts'][account_key]

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(acc['profile_dir'], channel='msedge', headless=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto('https://mp.weixin.qq.com/', wait_until='domcontentloaded')
        token = re.search(r'token=(\d+)', page.url).group(1)
        
        # 1. Draft box screenshot
        list_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
        page.goto(list_url, wait_until='domcontentloaded')
        page.wait_for_timeout(3500)
        ss1 = f"C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/{out_prefix}_final_draft_box.png"
        page.screenshot(path=ss1, full_page=False)
        print(f"[{account_key}] Draft box saved: {ss1}")
        
        # 2. Editor Slot 1 screenshot
        edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid={appmsgid}&token={token}&lang=zh_CN"
        page.goto(edit_url, wait_until='domcontentloaded')
        page.wait_for_timeout(4500)
        ss2 = f"C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/{out_prefix}_final_editor_slot1.png"
        page.screenshot(path=ss2, full_page=False)
        print(f"[{account_key}] Editor Slot 1 saved: {ss2}")
        
        # 3. Editor Scrolled screenshot (to see figures)
        page.evaluate("window.scrollBy(0, 1100)")
        page.wait_for_timeout(1500)
        ss3 = f"C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/{out_prefix}_final_editor_scrolled.png"
        page.screenshot(path=ss3, full_page=False)
        print(f"[{account_key}] Editor Scrolled saved: {ss3}")
        
        ctx.close()

if __name__ == '__main__':
    verify_account('guoke_lowcarbon', '100000255', 'guoke')
    verify_account('research_subscription', '100000276', 'chenghue')
