"""upload_assets.py
================
Robust asset uploader for WeChat Official Accounts.
Uploads dedicated covers and in-article figures to WeChat CDN via Headless Edge persistent profile.
"""
from __future__ import annotations
import json
import re
from typing import Any
from pathlib import Path
from playwright.sync_api import sync_playwright


def _open_verified_filepage(pw, acc: dict[str, Any], account_name: str):
    project_root = Path(__file__).resolve().parents[1]
    profile_dir = Path(acc.get("profile_dir") or f"data/browser-profiles/{account_name}")
    if not profile_dir.is_absolute():
        profile_dir = project_root / profile_dir
    if not profile_dir.is_dir():
        raise RuntimeError(
            f"Persistent Edge profile does not exist for {account_name}: {profile_dir}. "
            "Upload will not create or replace a browser profile."
        )
    ctx = pw.chromium.launch_persistent_context(
        str(profile_dir),
        channel="msedge",
        headless=True,
        viewport={"width": 1440, "height": 960},
        args=["--no-first-run", "--disable-background-networking"],
    )
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        m = re.search(r"token=(\d+)", str(getattr(page, "url", "") or ""))
        if not m:
            raise RuntimeError(f"Session expired or no authenticated token for {account_name}")
        token = m.group(1)

        browser_cfg_path = project_root / "config" / "browser.json"
        if browser_cfg_path.is_file():
            browser_cfg = json.loads(browser_cfg_path.read_text(encoding="utf-8"))
            selector = (browser_cfg.get("selectors") or {}).get("account_name", "")
            if isinstance(selector, str) and selector.strip():
                from scripts.browser_control import read_account_identity_with_fallback, verify_account_identity
                observed, identity_error, matched_selector = read_account_identity_with_fallback(page, selector)
                if not observed:
                    raise RuntimeError(
                        f"Account identity selector not unique/visible for {account_name}: {identity_error}"
                    )
                verify_account_identity(str(acc.get("display_name") or ""), observed)

        filepage_url = f"https://mp.weixin.qq.com/cgi-bin/filepage?token={token}&lang=zh_CN&type=2"
        page.goto(filepage_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2000)
        return ctx, page, token
    except Exception:
        try:
            ctx.close()
        except Exception:
            pass
        raise


def get_or_upload_file(account_name: str, file_path: Path) -> dict[str, Any]:
    acc_file = Path(__file__).resolve().parents[1] / "config" / "accounts.json"
    with open(acc_file, "r", encoding="utf-8") as f:
        acc_config = json.load(f)
    accounts = acc_config.get("accounts", acc_config)
    acc = accounts[account_name]

    abs_p = file_path.resolve()
    print(f"[Upload] Resolving {abs_p.name} for 【{acc['display_name']}】...")

    with sync_playwright() as p:
        ctx, page, token = _open_verified_filepage(p, acc, account_name)
        try:
            res = page.evaluate("""async (t) => {
                const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=100');
                return await resp.json();
            }""", token)
            items = res.get("page_info", {}).get("file_item", [])
            matched = [it for it in items if it.get("name") == abs_p.name and it.get("cdn_url")]
            if matched:
                fid = matched[0]["file_id"]
                cdn = matched[0]["cdn_url"]
                print(f"  [Cached] Found {abs_p.name}: fid={fid}, cdn={cdn[:60]}...")
                return {"file_id": fid, "cdn_url": cdn, "name": abs_p.name}

            print(f"  Uploading {abs_p.name} ({abs_p.stat().st_size} bytes)...")
            page.locator('input[type="file"]').first.set_input_files(str(abs_p))
            page.wait_for_timeout(4500)
            res_up = page.evaluate("""async (t) => {
                const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=5');
                return await resp.json();
            }""", token)
            latest = res_up.get("page_info", {}).get("file_item", [])
            if not latest:
                raise RuntimeError(f"Failed to retrieve uploaded item for {abs_p.name}")
            fid = latest[0]["file_id"]
            cdn = latest[0]["cdn_url"]
            print(f"  [Success] Uploaded! fid={fid}, cdn={cdn[:60]}...")
            return {"file_id": fid, "cdn_url": cdn, "name": abs_p.name}
        finally:
            ctx.close()


def upload_batch_figures(account_name: str, fig_paths: list[Path]) -> dict[str, str]:
    """Uploads multiple figures and returns {filename: cdn_url}."""
    acc_file = Path(__file__).resolve().parents[1] / "config" / "accounts.json"
    with open(acc_file, "r", encoding="utf-8") as f:
        acc_config = json.load(f)
    accounts = acc_config.get("accounts", acc_config)
    acc = accounts[account_name]

    print(f"\n[BatchUpload] Processing {len(fig_paths)} figures for 【{acc['display_name']}】...")
    result_map = {}

    with sync_playwright() as p:
        ctx, page, token = _open_verified_filepage(p, acc, account_name)
        try:
            res = page.evaluate("""async (t) => {
                const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=100');
                return await resp.json();
            }""", token)
            items = res.get("page_info", {}).get("file_item", [])

            for fp in fig_paths:
                abs_p = fp.resolve()
                matched = [it for it in items if it.get("name") == abs_p.name and it.get("cdn_url")]
                if matched:
                    cdn_url = matched[0]["cdn_url"]
                    result_map[abs_p.name] = cdn_url
                    print(f"  [Cached] {abs_p.name} -> {cdn_url[:60]}...")
                else:
                    print(f"  Uploading {abs_p.name} ({abs_p.stat().st_size} bytes)...")
                    page.locator('input[type="file"]').first.set_input_files(str(abs_p))
                    page.wait_for_timeout(4500)
                    res_up = page.evaluate("""async (t) => {
                        const resp = await fetch('/cgi-bin/filepage?token=' + t + '&lang=zh_CN&f=json&ajax=1&type=2&begin=0&count=5');
                        return await resp.json();
                    }""", token)
                    latest = res_up.get("page_info", {}).get("file_item", [])
                    if not latest or not latest[0].get("cdn_url"):
                        raise RuntimeError(f"Upload verification failed for {abs_p.name}")
                    cdn_url = latest[0]["cdn_url"]
                    result_map[abs_p.name] = cdn_url
                    print(f"  [Uploaded] {abs_p.name} -> {cdn_url[:60]}...")
                    items.insert(0, latest[0])
                    page.wait_for_timeout(1000)
            return result_map
        finally:
            ctx.close()

