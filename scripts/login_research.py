import sys
sys.stdout.reconfigure(encoding="utf-8")
from pathlib import Path
from playwright.sync_api import sync_playwright

PROFILE_DIR = Path(__file__).resolve().parents[1] / "data" / "browser-profiles" / "research_subscription"
EXPECTED_ACCOUNT = "成核生长"


def main() -> int:
    if not PROFILE_DIR.exists():
        print(f"错误: 持久化 Profile 目录不存在: {PROFILE_DIR}")
        return 1

    print("=" * 60)
    print(f"正在为【{EXPECTED_ACCOUNT}】启动专属扫码登录窗口...")
    print(f"使用现有持久化 Profile: {PROFILE_DIR}")
    print("请在弹出的 Edge 浏览器中，使用【成核生长】的管理员微信扫码登录。")
    print("=" * 60)

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            channel="msedge",
            headless=False,
            viewport={"width": 1280, "height": 850},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
            page.wait_for_url(lambda url: "token=" in url, timeout=180000)
            page.wait_for_timeout(3000)

            account_name = page.evaluate(
                """() => {
                    const el = document.querySelector('.weui-desktop-account__info .weui-desktop-account__nickname, .appmsg_account_name, .weui-desktop-layout__account-name');
                    return el ? el.innerText.trim() : document.title;
                }"""
            )
            if EXPECTED_ACCOUNT not in (account_name or ""):
                print("\n" + "=" * 60)
                print(f"账号身份验证失败！期望: {EXPECTED_ACCOUNT}，实际检测到: {account_name}")
                print("未修改或删除任何 Profile 数据，请确认扫码账号是否正确。")
                print("=" * 60 + "\n")
                return 2

            print("\n" + "=" * 60)
            print(f"登录并验证成功！当前登录账号: {account_name}")
            print(f"当前页面 URL: {page.url}")
            print(f"会话与凭证已持久化保存至: {PROFILE_DIR}")
            print("=" * 60 + "\n")
            return 0
        except Exception as exc:
            print(f"\n登录等待超时或中断: {exc}")
            return 1
        finally:
            context.close()


if __name__ == "__main__":
    raise SystemExit(main())
