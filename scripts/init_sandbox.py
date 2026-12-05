import time
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
profile_dir = ROOT / "data" / "browser-profiles" / "research_subscription"
profile_dir.mkdir(parents=True, exist_ok=True)

print("=" * 60)
print("正在为您启动【微信公众平台·独立沙箱浏览器】...")
print(f"沙箱存储路径: {profile_dir}")
print("请在弹出的 Edge 浏览器中，使用手机微信扫描屏幕上的二维码完成登录。")
print("脚本已延长等待时间至 10 分钟，扫码成功后将自动保存会话！")
print("=" * 60)

with sync_playwright() as pw:
    context = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=False,
        viewport={"width": 1440, "height": 960},
        args=["--no-first-run", "--disable-background-networking"]
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded")
    try:
        page.bring_to_front()
    except Exception:
        pass
    
    max_wait = 600 # 10 minutes
    start = time.time()
    logged_in = False
    
    while time.time() - start < max_wait:
        url = page.url
        if "token=" in url or "cgi-bin/home" in url:
            logged_in = True
            print(f"\n[√] 成功检测到登录凭据！URL: {url}")
            page.wait_for_timeout(3000)
            break
        time.sleep(2)
        print(".", end="", flush=True)
    
    if logged_in:
        print("\n[√] 沙箱浏览器初始化成功！会话已安全持久化至沙箱。")
    else:
        print("\n[!] 等待扫码超时，若已扫码请重新运行本初始化脚本。")
        
    context.close()
