"""capture_final_verification_screenshots.py
============================================
Captures comprehensive verification screenshots:
1. Draft box list for 【国科低碳视界】 (showing 4-article card)
2. Inside Editor for 【国科低碳视界】 Slot 1 (showing Fig 1 & Fig 2 & typography)
3. Draft box list for 【成核生长】 (showing 4-article card)
4. Inside Editor for 【成核生长】 Slot 1 (showing Fig 1 & Fig 3 & typography)
"""
from __future__ import annotations
import json
import re
from pathlib import Path
from playwright.sync_api import sync_playwright

BRAIN_DIR = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\f9c3db32-8c7f-4c6c-96af-c28d6ae391ed")

def capture_guoke():
    acc_file = Path("config/accounts.json")
    with open(acc_file, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    acc = cfg["accounts"]["guoke_lowcarbon"]
    
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            acc["profile_dir"],
            channel="msedge",
            headless=True,
            viewport={"width": 1440, "height": 960}
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        tok = re.search(r"token=(\d+)", page.url).group(1)
        
        # 1. Draft box list
        draft_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={tok}&lang=zh_CN"
        page.goto(draft_url, wait_until="networkidle")
        page.wait_for_timeout(3000)
        out_list = BRAIN_DIR / "final_verified_guoke_draft_box.png"
        page.screenshot(path=str(out_list))
        print(f"[+] Saved Guoke Draft Box List: {out_list}")
        
        # 2. Inside editor
        edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid=100000255&token={tok}&lang=zh_CN"
        page.goto(edit_url, wait_until="domcontentloaded")
        page.wait_for_timeout(5000)
        out_ed = BRAIN_DIR / "final_verified_guoke_editor_slot1.png"
        page.screenshot(path=str(out_ed))
        print(f"[+] Saved Guoke Editor Slot 1: {out_ed}")
        
        ctx.close()

def capture_chenghue():
    acc_file = Path("config/accounts.json")
    with open(acc_file, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    acc = cfg["accounts"]["research_subscription"]
    
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            acc["profile_dir"],
            channel="msedge",
            headless=True,
            viewport={"width": 1440, "height": 960}
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        tok = re.search(r"token=(\d+)", page.url).group(1)
        
        # 1. Draft box list
        draft_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={tok}&lang=zh_CN"
        page.goto(draft_url, wait_until="networkidle")
        page.wait_for_timeout(3000)
        out_list = BRAIN_DIR / "final_verified_chenghue_draft_box.png"
        page.screenshot(path=str(out_list))
        print(f"[+] Saved Chenghue Draft Box List: {out_list}")
        
        # 2. Inside editor
        edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid=100000276&token={tok}&lang=zh_CN"
        page.goto(edit_url, wait_until="domcontentloaded")
        page.wait_for_timeout(5000)
        out_ed = BRAIN_DIR / "final_verified_chenghue_editor_slot1.png"
        page.screenshot(path=str(out_ed))
        print(f"[+] Saved Chenghue Editor Slot 1: {out_ed}")
        
        ctx.close()

if __name__ == "__main__":
    capture_guoke()
    capture_chenghue()
