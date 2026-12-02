import os
import sys
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
profile_dir = ROOT / "data" / "browser-profiles" / "research_subscription"
profile_dir.mkdir(parents=True, exist_ok=True)
qrcode_path = ROOT / "qrcode.png"

print("=" * 60)
print("正在连接微信公众平台并提取最新登录二维码...")
print("=" * 60)

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=True,
        viewport={"width": 1440, "height": 960},
        args=["--no-first-run", "--disable-background-networking"]
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)

    # Check if already logged in
    if "token=" in page.url or "cgi-bin/home" in page.url:
        print(f"\n[√] 该沙箱已处于登录状态！当前 URL: {page.url}")
        context.close()
        sys.exit(0)

    # Locate QR code
    qr_img = page.query_selector(".login__type__container__scan__qrcode") or page.query_selector("img.qrcode")
    if not qr_img:
        for img in page.query_selector_all("img"):
            src = img.get_attribute("src") or ""
            if "qrcode" in src.lower():
                qr_img = img
                break

    if qr_img:
        qr_img.screenshot(path=str(qrcode_path))
        print(f"\n[√] 登录二维码已保存至: {qrcode_path}")
        print("正在为您调起 Windows 默认看图软件展示二维码...")
        try:
            os.startfile(str(qrcode_path))
        except Exception as e:
            print(f"调起看图软件异常: {e}")
    else:
        page.screenshot(path=str(qrcode_path))
        print(f"\n[!] 未精确找到二维码元素，已保存完整页面截图至: {qrcode_path}")
        try:
            os.startfile(str(qrcode_path))
        except Exception:
            pass

    print("\n请拿起手机微信，扫描屏幕上弹出的图片中的二维码...")
    max_wait = 300 # 5 minutes
    start = time.time()
    logged_in = False

    while time.time() - start < max_wait:
        url = page.url
        if "token=" in url or "cgi-bin/home" in url:
            logged_in = True
            print(f"\n\n[√] 扫码成功！微信公众平台已授权登录！")
            print(f"后台地址: {url}")
            page.wait_for_timeout(4000)
            break
        time.sleep(2)
        print(".", end="", flush=True)

    if logged_in:
        print("[√] 会话与凭据已持久化保存至沙箱环境！")
    else:
        print("\n[!] 等待扫码超时，请重新运行。")

    context.close()
