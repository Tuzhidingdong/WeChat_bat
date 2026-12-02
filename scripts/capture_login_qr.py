import sys
import time
sys.stdout.reconfigure(encoding='utf-8')
from pathlib import Path
from playwright.sync_api import sync_playwright

profile_dir = Path("data/browser-profiles/guoke_lowcarbon")
profile_dir.mkdir(parents=True, exist_ok=True)

qr_dest = Path("C:/Users/Administrator/.gemini/antigravity/brain/f9c3db32-8c7f-4c6c-96af-c28d6ae391ed/wechat_login_qrcode.png")

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=True,
        viewport={"width": 1280, "height": 850}
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
    page.wait_for_timeout(3000)

    # Locate QR code
    qr_img = page.locator(".login__type__container__scan-qrcode, .login__type__container__scan img, .qrcode_wrp img, .login_frame img").first
    if qr_img.is_visible():
        qr_img.screenshot(path=str(qr_dest))
        print(f"QR code cropped and saved: {qr_dest}")
    else:
        # Save login frame or entire page
        login_box = page.locator(".login__type__container__scan, .login_frame, .login__panel").first
        if login_box.is_visible():
            login_box.screenshot(path=str(qr_dest))
            print(f"Login box saved: {qr_dest}")
        else:
            page.screenshot(path=str(qr_dest))
            print(f"Full page saved: {qr_dest}")

    print("QR_READY")
    sys.stdout.flush()

    # Now wait up to 180 seconds for login redirect
    try:
        page.wait_for_url(lambda u: "token=" in u, timeout=180000)
        page.wait_for_timeout(3000)

        # Inspect account name
        account_name = page.evaluate("""() => {
            const el = document.querySelector('.weui-desktop-account__info .weui-desktop-account__nickname, .appmsg_account_name, .weui-desktop-layout__account-name');
            return el ? el.innerText.trim() : document.title;
        }""")
        print("\n" + "=" * 60)
        print(f"LOGIN_SUCCESS: 检测到登录账号: {account_name}")
        print(f"URL: {page.url}")
        print("会话与凭证已持久化保存至: data/browser-profiles/guoke_lowcarbon")
        print("=" * 60 + "\n")
    except Exception as e:
        print(f"等待扫码超时或中断: {e}")
    finally:
        context.close()
