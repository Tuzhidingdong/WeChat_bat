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
    
    # Go to draft box list
    list_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?begin=0&count=10&type=77&action=list_card&token={token}&lang=zh_CN"
    page.goto(list_url, wait_until='domcontentloaded')
    page.wait_for_timeout(3500)
    
    # Save draft box screenshot
    ss1 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_live_draft_box.png"
    page.screenshot(path=ss1, full_page=False)
    print("Draft box screenshot saved to:", ss1)
    
    # Click to edit the first draft (or go to editor URL)
    edit_url = f"https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit&action=edit&type=77&appmsgid=100000276&token={token}&lang=zh_CN"
    page.goto(edit_url, wait_until='domcontentloaded')
    page.wait_for_timeout(5000)
    
    ss2 = "C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/chenghue_live_editor_slot1.png"
    page.screenshot(path=ss2, full_page=False)
    print("Editor Slot 1 screenshot saved to:", ss2)
    
    # Check editor DOM for cover and images
    eval_res = page.evaluate("""() => {
        const coverImg = document.querySelector('.js_cover_preview, .appmsg_thumb, .select_cover_img, .weui-desktop-form__control-group .img_preview');
        const editorImgs = document.querySelectorAll('#edui1_iframeholder iframe, .ProseMirror img, .rich_media_content img, [contenteditable] img');
        const imgSrcs = Array.from(editorImgs).map(img => img.src || img.getAttribute('data-src'));
        return {
            title: document.title,
            cover_found: !!coverImg,
            cover_src: coverImg ? (coverImg.src || coverImg.style.backgroundImage) : null,
            editor_imgs_count: editorImgs.length,
            img_srcs: imgSrcs.slice(0, 10)
        };
    }""")
    print("Editor Inspection Result:", json.dumps(eval_res, ensure_ascii=False, indent=2))
    ctx.close()
