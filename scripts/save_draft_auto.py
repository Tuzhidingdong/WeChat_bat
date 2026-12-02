import sys
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(r"E:\Agent\WeChat")
profile_dir = ROOT / "data" / "browser-profiles" / "research_subscription"
html_path = ROOT / "Nucleation" / "article.html"
cover_path = ROOT / "Nucleation" / "cover.png"

title_text = "打破经典成核假说：AI与微观模拟重塑晶体成核动力学认知"
author_text = "成核生长"
digest_text = "从经典成核理论到两步非经典假说，结合机器学习势函数与稀有事件增强采样，计算化学与材料模拟正在打破微观时空阻隔，揭示原子尺度下相变与临界晶核构建的全景自由能景观。"

print("=" * 60)
print("正在通过沙箱浏览器将文章自动灌入【成核生长】草稿箱...")
print("=" * 60)

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=True,
        viewport={"width": 1440, "height": 960},
        args=["--no-first-run", "--disable-background-networking"]
    )
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://mp.weixin.qq.com")
    page = context.pages[0] if context.pages else context.new_page()

    # 1. Open editor
    editor_url = "https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=77&lang=zh_CN&token=1040553549"
    page.goto(editor_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)

    # 2. Dismiss any guide modals safely
    guide_btns = page.locator('button:has-text("我知道了")')
    for i in range(guide_btns.count()):
        try:
            btn = guide_btns.nth(i)
            if btn.is_visible():
                btn.click()
                page.wait_for_timeout(500)
                print("[√] 已安全跳过引导提示弹窗")
        except Exception:
            pass

    # 3. Fill Title
    title_el = page.locator(".title-editor__input [contenteditable=true]").first
    title_el.click()
    title_el.fill(title_text)
    page.wait_for_timeout(500)
    print(f"[√] 标题填入成功: {title_text}")

    # 4. Fill Author
    author_el = page.locator("#author").first
    if author_el.is_visible():
        author_el.click()
        author_el.fill(author_text)
        page.wait_for_timeout(500)
        print(f"[√] 作者填入成功: {author_text}")

    # 5. Fill Digest
    digest_el = page.locator("#js_description").first
    if digest_el.is_visible():
        digest_el.click()
        digest_el.fill(digest_text)
        page.wait_for_timeout(500)
        print(f"[√] 摘要填入成功 (字数: {len(digest_text)})")

    # 6. Paste Body via Clipboard
    raw_html = html_path.read_text(encoding="utf-8")
    body_el = page.locator(".rich_media_content [contenteditable=true]").first
    body_el.click()
    page.wait_for_timeout(500)

    # Inject HTML via clipboard API
    page.evaluate("""async (html) => {
        const item = new ClipboardItem({
            'text/html': new Blob([html], {type: 'text/html'}),
            'text/plain': new Blob([html.replace(/<[^>]+>/g, '')], {type: 'text/plain'})
        });
        await navigator.clipboard.write([item]);
    }""", raw_html)
    page.keyboard.press("Control+V")
    page.wait_for_timeout(3000)
    print("[√] 正文富文本已全保真无损粘贴进编辑器")

    # 7. Click Save as Draft
    save_btn = page.locator('button:has-text("保存为草稿")').first
    if save_btn.is_visible():
        save_btn.click()
        page.wait_for_timeout(4000)
        print("[√] 已点击【保存为草稿】按钮！")

        # 8. Verify success
        toast = page.evaluate("""() => {
            return document.body.innerText.includes('保存成功') || 
                   document.body.innerText.includes('草稿保存成功') ||
                   document.body.innerText.includes('已保存');
        }""")
        if toast:
            print("[√] 微信后台已确认：草稿保存成功！")
        else:
            print("[*] 已触发保存操作，正在截取当前编辑器画面供核验...")
    else:
        print("[!] 未找到【保存为草稿】按钮")

    # Take confirmation screenshot
    confirm_screenshot = ROOT / "draft_saved_screenshot.png"
    page.screenshot(path=str(confirm_screenshot))
    print(f"[√] 保存终态截屏已输出至: {confirm_screenshot}")

    context.close()
    print("=" * 60)
    print("全套草稿注入流水线执行完毕！")
    print("=" * 60)
