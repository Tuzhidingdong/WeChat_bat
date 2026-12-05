import sys
sys.stdout.reconfigure(encoding='utf-8')
from pathlib import Path
from playwright.sync_api import sync_playwright

profile_dir = Path("data/browser-profiles/guoke_lowcarbon")
profile_dir.mkdir(parents=True, exist_ok=True)

print("=" * 60)
print("正在为【国科低碳视界】启动专属登录窗口...")
print("请在弹出的 Edge 浏览器中，使用【国科低碳视界】的管理员微信扫码登录。")
print("=" * 60)

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=False,
        viewport={"width": 1280, "height": 850}
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")

    # Wait for login: check for token in URL or home element
    try:
        # Wait up to 180 seconds for human scan
        page.wait_for_url(lambda url: "token=" in url, timeout=180000)
        page.wait_for_timeout(3000)

        # Inspect logged in account name
        account_name = page.evaluate("""() => {
            const el = document.querySelector('.weui-desktop-account__info .weui-desktop-account__nickname, .appmsg_account_name, .weui-desktop-layout__account-name');
            return el ? el.innerText.trim() : document.title;
        }""")
        print("\n" + "=" * 60)
        print(f"登录成功！检测到登录账号: {account_name}")
        print(f"当前页面 URL: {page.url}")
        print("会话与凭证已持久化保存至: data/browser-profiles/guoke_lowcarbon")
        print("=" * 60 + "\n")
    except Exception as e:
        print(f"\n登录等待超时或中断: {e}")
    finally:
        context.close()
