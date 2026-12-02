from __future__ import annotations

import sys
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

import argparse
import json
import re
import sys
import subprocess
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    from .common import ROOT, html_to_text, read_json, sha256_text, write_json
    from .wechat_api import WeChatError, load_account
    from .profile_card import extract_native_profile_card
except ImportError:
    from common import ROOT, html_to_text, read_json, sha256_text, write_json
    from wechat_api import WeChatError, load_account
    from profile_card import extract_native_profile_card

AUTH_MARKERS = ("请重新登录", "扫码登录", "微信扫一扫", "使用账号登录", "选择公众号平台账号登录", "安全验证", "登录后继续")
# A bare "微信扫码" also appears on the authenticated dashboard
# ("微信扫码查看你的创作回顾"), so it is not login evidence by itself.
AUTH_MARKERS_WEAK = ("微信扫码",)
LOGIN_PAGE_PATH_SUFFIXES = ("/cgi-bin/loginpage", "/cgi-bin/login")
KNOWN_SAFE_MODAL_MARKERS = ("自动保存成功", "草稿保存成功", "已保存到草稿箱", "我知道了", "插入话题卡片")
DEFAULT_IMAGE_HOSTS = ("mmbiz.qpic.cn", "mmbiz.qlogo.cn", "wx.qlogo.cn")
LOCAL_IMAGE_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)


class BrowserStageError(RuntimeError):
    def __init__(self, stage: str, selector: str, attempts: int, detail: str):
        super().__init__(f"stage={stage}; selector={selector or '<none>'}; attempts={attempts}; {detail}")
        self.stage = stage
        self.selector = selector
        self.attempts = attempts
        self.detail = detail


class CircuitBreaker:
    """An individual interaction gets one initial attempt and at most two retries."""

    def __init__(self, max_retries: int = 2):
        self.max_retries = max_retries
        self.failures = 0

    def failed(self, stage: str, detail: str) -> None:
        self.failures += 1
        if self.failures > self.max_retries:
            raise RuntimeError(f"CIRCUIT_OPEN stage={stage} failures={self.failures}; {detail}")

    def run(self, stage: str, selector: str, action, retryable: bool = True):
        self.failures = 0
        for attempt in range(1, self.max_retries + 2):
            try:
                return action()
            except Exception as exc:
                self.failures += 1
                if not retryable or attempt > self.max_retries:
                    raise BrowserStageError(stage, selector, attempt, str(exc)[:300]) from exc
        raise BrowserStageError(stage, selector, self.max_retries + 1, "retry limit reached")


def page_probe(page) -> dict:
    # One compact DOM read; no per-node CDP attribute round trips.
    return page.evaluate("""() => ({
      url: location.href, title: document.title, readyState: document.readyState,
      bodyText: (document.body?.innerText || '').slice(0, 1600),
      activeTag: document.activeElement?.tagName || null,
      activeType: document.activeElement?.getAttribute?.('contenteditable') || document.activeElement?.getAttribute?.('type') || null,
      visibleEditors: [...document.querySelectorAll('[contenteditable=true],textarea,input[type=text]')]
        .filter(e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length)).length,
      fileInputs: document.querySelectorAll('input[type=file]').length,
      dialogs: [...document.querySelectorAll('[role=dialog],[aria-modal=true],.weui-desktop-dialog')]
        .filter(e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length))
        .map(e => (e.innerText || '').slice(0,160)).slice(0,4)
    })""")


def classify_auth_state(
    snapshot: dict,
    expected_account: str = "",
    observed_account: str | None = None,
) -> tuple[str, str]:
    """Classify the WeChat page without treating a missing login prompt as proof of authentication.

    Positive authentication requires the configured, visible account identity to match
    the account configuration exactly. URL tokens and dashboard-looking paths are
    deliberately not authentication evidence.
    """
    url = str(snapshot.get("url") or "")
    parts = urlsplit(url)
    path = parts.path.rstrip("/").lower()
    body = normalize_text(str(snapshot.get("bodyText") or ""))
    searchable = (body + " " + path).casefold()

    if path.endswith(LOGIN_PAGE_PATH_SUFFIXES) or any(
        marker.casefold() in searchable for marker in AUTH_MARKERS
    ):
        return "login_required", "login_or_verification_marker"
    if "验证码" in body and any(term in body for term in ("登录", "扫码")):
        return "login_required", "login_verification_marker"

    try:
        official_origin = (
            parts.scheme == "https"
            and parts.hostname == "mp.weixin.qq.com"
            and parts.port in (None, 443)
            and not parts.username
            and not parts.password
        )
    except ValueError:
        official_origin = False
    if not official_origin:
        return "unknown", "not_official_wechat_origin"
    if not normalize_text(expected_account):
        return "unknown", "expected_account_name_not_configured"
    if not normalize_text(observed_account or ""):
        return "unknown", "account_identity_not_visible"
    if normalize_text(expected_account).casefold() != normalize_text(observed_account).casefold():
        return "unknown", "account_identity_mismatch"
    return "authenticated", "configured_account_identity_match"


def needs_human(snapshot: dict) -> bool:
    """Return True only for explicit login or human-verification evidence."""
    state, _reason = classify_auth_state(snapshot)
    return state == "login_required"


def _read_configured_account_identity(page, selector: str) -> tuple[str | None, str | None]:
    """Read the one visible configured account-name element; never guess with .first."""
    if not isinstance(selector, str) or not selector.strip():
        return None, "account_name_selector_not_configured"
    try:
        locator = page.locator(selector)
        count = locator.count()
        if count == 0:
            return None, "account_name_selector_not_found"
        visible_values: list[str] = []
        for idx in range(count):
            item = locator.nth(idx)
            if not item.is_visible():
                continue
            value = item.evaluate(
                "(el) => ('value' in el ? el.value : (el.innerText || el.textContent || ''))"
            )
            observed = normalize_text(str(value or ""))
            if observed:
                visible_values.append(observed)
        if len(visible_values) == 0:
            return None, "account_name_selector_not_visible"
        if len(visible_values) > 1:
            return None, "account_name_selector_not_unique"
        return visible_values[0], None
    except Exception:
        return None, "account_name_selector_invalid_or_unreadable"


DEFAULT_ACCOUNT_IDENTITY_SELECTORS = (
    ".weui-desktop-account__info",
    ".weui-desktop-account__nickname",
    ".acount_box-nickname",
    ".appmsg_account_name",
)


def read_account_identity_with_fallback(
    page,
    configured_selector: str,
    fallback_selectors: tuple[str, ...] = DEFAULT_ACCOUNT_IDENTITY_SELECTORS,
) -> tuple[str | None, str | None, str | None]:
    """Read the account identity from the configured selector, then known WeChat fallbacks.

    Returns (observed_name, error, matched_selector). WeChat has renamed the
    home-page account element over time; a stale configured selector must not
    block a valid session, but an identity read still has to come from exactly
    one visible element.
    """
    candidates: list[str] = []
    if isinstance(configured_selector, str) and configured_selector.strip():
        candidates.append(configured_selector)
    for selector in fallback_selectors:
        if selector and selector not in candidates:
            candidates.append(selector)
    last_error = "account_name_selector_not_configured"
    for selector in candidates:
        observed, error = _read_configured_account_identity(page, selector)
        if observed:
            return observed, None, selector
        if error:
            last_error = error
    return None, last_error, None


def _redact_auth_text(value: str, limit: int = 1600) -> str:
    """Redact token-like values before diagnostic text is emitted."""
    return re.sub(
        r"(?i)\b(access_token|refresh_token|token)\b\s*[:=]\s*[^\s,;&]+",
        r"\1=[REDACTED]",
        str(value or "")[:limit],
    )


def safe_auth_snapshot(snapshot: dict) -> dict:
    """Keep useful page diagnostics while removing query strings and token-like body values."""
    safe = dict(snapshot)
    safe["url"] = _safe_page_url(str(snapshot.get("url") or ""))
    safe["bodyText"] = _redact_auth_text(snapshot.get("bodyText") or "", 1600)
    if isinstance(safe.get("dialogs"), list):
        safe["dialogs"] = [
            _redact_auth_text(item, 160)
            for item in safe["dialogs"][:4]
        ]
    return safe

def safe_modal_guard(page) -> list[dict]:
    # Only harmless, explicitly allow-listed success notices may be dismissed.
    snapshot = page.evaluate("""() => [...document.querySelectorAll('[role=dialog],[aria-modal=true],.weui-desktop-dialog')]
      .map((e,index) => ({index,text:(e.innerText||'').slice(0,160),visible:!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length)}))
      .filter(e => e.visible).slice(0,8)""")
    results = []
    dialogs = page.locator('[role="dialog"], [aria-modal="true"], .weui-desktop-dialog')
    for item in snapshot:
        text = item.get("text", "")
        marker = next((m for m in KNOWN_SAFE_MODAL_MARKERS if m in text), None)
        if not marker:
            results.append({"action": "preserved_unknown", "text": text})
            continue
        dialog = dialogs.nth(item.get("index", 0))
        button = dialog.locator('button, [role="button"]').filter(
            has_text=re.compile("^(关闭|知道了|确定|完成|我知道了)$")
        ).first
        try:
            if button.count() == 1 and button.is_visible() and button.is_enabled():
                button.click(timeout=1500)
                results.append({"action": "dismissed_known_notice", "text": text})
            else:
                results.append({"action": "known_notice_no_safe_button", "text": text})
        except Exception:
            results.append({"action": "known_notice_click_failed", "text": text})
    return results


def _start_context(playwright, profile: Path, headless: bool):
    profile.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        str(profile), channel='msedge', headless=headless,
        args=["--no-first-run", "--disable-background-networking"],
        viewport={"width": 1440, "height": 1000},
    )


def _load_browser_config(browser_config_path: Path | None) -> dict:
    """Load local browser config. Missing config is allowed for status checks."""
    path = browser_config_path or (ROOT / "config" / "browser.json")
    try:
        payload = read_json(path, default={})
    except Exception as exc:
        raise ValueError(f"Cannot read browser config {path}: {exc}") from exc
    return payload if isinstance(payload, dict) else {}


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _query_summary(page, selectors: dict) -> dict:
    return page.evaluate("""(s) => {
      const read = (selector) => {
        if (!selector) return null;
        try {
          const nodes = [...document.querySelectorAll(selector)];
          const visible = nodes.filter(e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length));
          const e = nodes.length === 1 ? nodes[0] : null;
          const textValue = e ? (('value' in e) ? e.value : (e.innerText || e.textContent || '')) : null;
          return {count:nodes.length, visible:visible.length,
            value:textValue, text:textValue,
            html:e && e.isContentEditable ? e.innerHTML : null};
        } catch (err) { return {error:String(err)}; }
      };
      const dialogs = [...document.querySelectorAll('[role=dialog],[aria-modal=true],.weui-desktop-dialog')]
        .filter(e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length))
        .map(e => (e.innerText || '').slice(0,180));
      const dirty = read(s.dirty_marker);
      const body = read(s.body);
      return {url:location.href,title:document.title,form_title:read(s.title),
        form_author:read(s.author),form_digest:read(s.digest),body,
        dirty_visible:!!(dirty && dirty.visible),
        dirty_selector_error:dirty && dirty.error ? dirty.error : null,
        dialogs,account_name:read(s.account_name),
        body_image_urls: body && body.count === 1
          ? [...document.querySelector(s.body).querySelectorAll('img')].map(e=>e.currentSrc||e.src||'')
          : []};
    }""", selectors)


def inspect_editor_page(page) -> dict:
    return page.evaluate("""() => {
      const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
      const nodes = [...document.querySelectorAll('input,textarea,[contenteditable=true],[role=textbox],button,[role=button]')].filter(visible);
      return {
        url:location.href,title:document.title,
        candidates:nodes.slice(0,100).map(e => ({
          tag:e.tagName,id:e.id||null,type:e.getAttribute('type'),role:e.getAttribute('role'),
          placeholder:e.getAttribute('placeholder'),ariaLabel:e.getAttribute('aria-label'),
          title:e.getAttribute('title'),name:e.getAttribute('name'),
          testId:e.getAttribute('data-testid'),contenteditable:e.getAttribute('contenteditable'),
          text:(e.innerText||e.value||'').trim().slice(0,90),
          className:typeof e.className === 'string' ? e.className.slice(0,140) : ''
        })),
        fileInputs:[...document.querySelectorAll('input[type=file]')].map(e => ({
          id:e.id||null,name:e.getAttribute('name'),accept:e.getAttribute('accept'),
          multiple:e.multiple,className:typeof e.className === 'string' ? e.className.slice(0,140) : ''
        })),
        frames:[...document.querySelectorAll('iframe')].map(e => ({
          id:e.id||null,title:e.title||null,name:e.name||null,
          className:typeof e.className === 'string' ? e.className.slice(0,140) : ''
        }))
      };
    }""")


def _is_selector_unique_visible(page, selector: str, label: str):
    if not selector:
        raise ValueError(f"Browser selector is not configured: {label}")
    locator = page.locator(selector)
    count = locator.count()
    if count != 1:
        raise ValueError(f"{label} selector must match exactly one element; matched={count}; selector={selector}")
    if not locator.is_visible():
        raise ValueError(f"{label} selector is not visible: {selector}")
    if not locator.is_enabled():
        raise ValueError(f"{label} selector is disabled: {selector}")
    return locator


def assert_focus(page, selector: str) -> None:
    focused = page.evaluate("""(selector) => {
      const nodes = [...document.querySelectorAll(selector)];
      if (nodes.length !== 1) return {ok:false,count:nodes.length};
      const node = nodes[0], active = document.activeElement;
      return {ok:active === node || node.contains(active),count:nodes.length,
        activeTag:active?.tagName||null,activeId:active?.id||null};
    }""", selector)
    if not focused.get("ok"):
        raise RuntimeError(f"focus assertion failed for selector={selector}: {focused}")


def editor_has_unsaved_content(state: dict) -> bool:
    title = normalize_text((state.get("form_title") or {}).get("value") or "")
    body = normalize_text((state.get("body") or {}).get("text") or "")
    placeholders = {"从这里开始写正文", "请在这里输入标题"}
    if title in placeholders:
        title = ""
    if body in placeholders:
        body = ""
    return bool(state.get("dirty_visible") or title or body)


def assert_editor_empty(state: dict) -> None:
    if editor_has_unsaved_content(state):
        raise RuntimeError("Editor contains content or a dirty marker; refusing navigation or overwrite")


def assert_text_readback(expected: str, actual: str, field: str) -> None:
    normalized_expected = normalize_text(expected)
    normalized_actual = normalize_text(actual)
    if normalized_expected and normalized_expected not in normalized_actual:
        raise RuntimeError(f"{field} read-back mismatch; expected_chars={len(normalized_expected)}, actual_chars={len(normalized_actual)}")


def assert_exact_readback(expected: str, actual: str, field: str) -> None:
    normalized_expected = normalize_text(expected)
    normalized_actual = normalize_text(actual)
    if normalized_expected != normalized_actual:
        raise RuntimeError(f"{field} exact read-back mismatch")


def present_save_markers(body_text: str, markers: list[str]) -> list[str]:
    return [marker for marker in markers if marker and marker in (body_text or "")]


def verify_account_identity(expected_name: str, observed_name: str) -> None:
    expected = normalize_text(expected_name).casefold()
    observed = normalize_text(observed_name).casefold()
    if not expected or "replace with" in expected or not observed:
        raise ValueError("Set the real account display_name and configure selectors.account_name before browser draft creation")
    if expected != observed:
        raise RuntimeError(f"WeChat account mismatch: expected configured account {expected_name!r}, observed {observed_name!r}")


def validate_editor_url(value: str) -> str:
    parts = urlsplit(value or "")
    try:
        valid_port = parts.port in (None, 443)
    except ValueError:
        valid_port = False
    if (parts.scheme != "https" or parts.hostname != "mp.weixin.qq.com" or
            parts.username or parts.password or not valid_port):
        raise ValueError("editor_url must be a clean HTTPS URL on mp.weixin.qq.com (default/443 port only)")
    return value


def _article_body(html: str) -> str:
    match = re.search(r"<body\b[^>]*>(.*?)</body\s*>", html, re.IGNORECASE | re.DOTALL)
    return match.group(1) if match else html


def _img_attribute(tag: str, name: str) -> str | None:
    match = re.search(r"\b" + re.escape(name) + r"""\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag, re.IGNORECASE)
    if not match:
        return None
    return unescape(next((v for v in match.groups() if v is not None), ""))


def validate_article_html(html: str, source_dir: Path, allowed_image_hosts: tuple[str, ...] = DEFAULT_IMAGE_HOSTS) -> list[Path]:
    lower = html.lower()
    if re.search(r"<\s*(script|iframe|object|embed|form)\b", lower):
        raise ValueError("HTML contains a prohibited active/embedded element")
    if re.search(r"\son[a-z]+\s*=", lower) or "javascript:" in lower:
        raise ValueError("HTML contains an event-handler attribute or javascript URL")
    images = []
    for tag in LOCAL_IMAGE_RE.findall(html):
        local_path = _img_attribute(tag, "data-local-path")
        src = _img_attribute(tag, "src") or ""
        if local_path:
            path = Path(local_path).expanduser()
            if not path.is_absolute():
                path = source_dir / path
            path = path.resolve()
            if not path.is_file():
                raise ValueError(f"Local body image does not exist: {path}")
            data = path.read_bytes()
            if len(data) >= 1024 * 1024:
                raise ValueError(f"Body image must be smaller than 1 MiB: {path.name}")
            suffix = path.suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png"}:
                raise ValueError(f"Body image must be JPG/JPEG/PNG: {path.name}")
            if suffix in {".jpg", ".jpeg"} and not data.startswith(b"\xff\xd8\xff"):
                raise ValueError(f"Image extension/content mismatch: {path.name}")
            if suffix == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError(f"Image extension/content mismatch: {path.name}")
            images.append(path)
        else:
            if not src.startswith("https://"):
                raise ValueError("Browser publishing requires local images or trusted HTTPS WeChat CDN images")
            host = (urlsplit(src).hostname or "").lower()
            if not any(host == allowed or host.endswith("." + allowed) for allowed in allowed_image_hosts):
                raise ValueError(f"External body image host is not allow-listed: {host}")
    return images


def _write_clipboard_html(page, context, html: str) -> None:
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://mp.weixin.qq.com")
    plain = html_to_text(html)
    page.evaluate("""async ({html,text}) => {
      if (!navigator.clipboard || typeof ClipboardItem === 'undefined') throw new Error('HTML clipboard unavailable');
      const item = new ClipboardItem({
        'text/html': new Blob([html], {type:'text/html'}),
        'text/plain': new Blob([text], {type:'text/plain'})
      });
      await navigator.clipboard.write([item]);
    }""", {"html": html, "text": plain})
    page.keyboard.press("Control+V")


def _upload_image_at_caret(page, body_selector: str, file_selector: str, image_path: Path,
                           allowed_image_hosts: tuple[str, ...]) -> str:
    before = page.evaluate("""(selector) => {
      const root=document.querySelector(selector);
      return root ? [...root.querySelectorAll('img')].map(e=>e.currentSrc||e.src||'') : [];
    }""", body_selector)
    file_input = page.locator(file_selector)
    if file_input.count() != 1:
        raise ValueError(f"image_file_input must match exactly one input; matched={file_input.count()}")
    # Deliberately no retry: a repeated upload can duplicate a body image.
    file_input.set_input_files(str(image_path), timeout=10000)
    page.wait_for_function("""({selector,before,hosts}) => {
      const root=document.querySelector(selector); if(!root) return false;
      return [...root.querySelectorAll('img')].some(img => {
        const src=img.currentSrc||img.src||'';
        let host=''; try { host=new URL(src).hostname.toLowerCase(); } catch(e) {}
        return src.startsWith('https://') && !before.includes(src) &&
          hosts.some(h => host===h || host.endsWith('.'+h)) &&
          img.complete && img.naturalWidth > 0;
      });
    }""", arg={"selector": body_selector, "before": before, "hosts": list(allowed_image_hosts)}, timeout=30000)
    after = page.evaluate("""(selector) => {
      const root=document.querySelector(selector);
      return root ? [...root.querySelectorAll('img')].map(img=>({src:img.currentSrc||img.src||'',width:img.naturalWidth||0})) : [];
    }""", body_selector)
    old = set(before)
    candidates = [item for item in after if item["src"] not in old]
    if not candidates or candidates[-1]["width"] <= 0:
        raise RuntimeError("Image upload event completed without a decoded editor image")
    src = candidates[-1]["src"]
    host = (urlsplit(src).hostname or "").lower()
    if not any(host == allowed or host.endswith("." + allowed) for allowed in allowed_image_hosts):
        raise RuntimeError(f"Uploaded image did not resolve to an allow-listed WeChat CDN: {host}")
    return src


def _safe_page_url(value: str | None) -> str | None:
    if not value:
        return None
    parts = urlsplit(value)
    return parts._replace(query="", fragment="").geturl()


def _save_diagnostics(page, account_key: str, stage: str, profile: Path, selectors: dict) -> dict:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = ROOT / "data" / "browser-diagnostics" / account_key
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{stamp}-{re.sub(r'[^a-zA-Z0-9_-]+','-',stage)[:24]}"
    screenshot = directory / f"{stem}.png"
    snapshot_path = directory / f"{stem}.json"
    snapshot = _query_summary(page, selectors) if page else {}
    # Keep the diagnostic machine-readable but do not persist article text or input values.
    safe = {
        "stage": stage, "url": _safe_page_url(snapshot.get("url")), "title": snapshot.get("title"),
        "title_match": (snapshot.get("form_title") or {}).get("count"),
        "body_match": (snapshot.get("body") or {}).get("count"),
        "body_text_length": len((snapshot.get("body") or {}).get("text") or ""),
        "account_name_match": bool((snapshot.get("account_name") or {}).get("count") == 1),
        "dirty_visible": snapshot.get("dirty_visible"),
        "dialogs": snapshot.get("dialogs", []), "profile": str(profile),
    }
    try:
        page.screenshot(path=str(screenshot), full_page=True, timeout=10000)
        safe["screenshot"] = str(screenshot)
    except Exception as exc:
        safe["screenshot_error"] = str(exc)[:200]
    snapshot_path.write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
    safe["snapshot"] = str(snapshot_path)
    return safe


def _guard_navigation(page, selectors: dict) -> None:
    state = _query_summary(page, selectors)
    if state.get("dirty_selector_error"):
        raise RuntimeError(f"Configured dirty_marker selector is invalid: {state['dirty_selector_error']}")
    assert_editor_empty(state)


def _human_fallback(pw, context, page, profile: Path, no_interactive: bool):
    """Never convert an ordinary headless task into an implicit login window."""
    del pw, profile, no_interactive
    snapshot = page_probe(page)
    if not needs_human(snapshot):
        return context, page, False
    try:
        context.close()
    except Exception:
        pass
    return None, None, True


def run_status(
    account_key: str,
    accounts_config: Path | None,
    force_headed: bool = False,
    no_interactive: bool = False,
    browser_config: Path | None = None,
) -> int:
    try:
        account = load_account(account_key, accounts_config)
        browser_cfg = _load_browser_config(browser_config)
    except (WeChatError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({
            "status": "configuration_error",
            "account": account_key,
            "error_type": type(exc).__name__,
            "message": str(exc)[:300],
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
    if not profile.is_absolute():
        profile = ROOT / profile
    selectors = browser_cfg.get("selectors", {})
    if not isinstance(selectors, dict):
        selectors = {}
    account_selector = selectors.get("account_name", "")
    expected_account = str(account.get("display_name") or "")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright is not installed. Install: python -m pip install -e ".[browser]"', file=sys.stderr)
        return 2

    with sync_playwright() as pw:
        context = None
        try:
            context = _start_context(pw, profile, headless=not force_headed)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            used_headed_fallback = False
            snapshot = page_probe(page)

            if needs_human(snapshot):
                if not force_headed:
                    context, page, blocked = _human_fallback(
                        pw, context, page, profile, no_interactive
                    )
                    used_headed_fallback = True
                    if blocked:
                        print(json.dumps({
                            "status": "human_verification_required",
                            "account": account_key,
                            "profile": str(profile),
                            "auth_state": "login_required",
                            "page": safe_auth_snapshot(snapshot),
                            "action": "SESSION_EXPIRED: no QR/login window was opened. Reinitialization requires separate explicit user authorization.",
                        }, ensure_ascii=False, indent=2))
                        return 3
                elif no_interactive or not sys.stdin.isatty():
                    print(json.dumps({
                        "status": "human_verification_required",
                        "account": account_key,
                        "profile": str(profile),
                        "auth_state": "login_required",
                        "page": safe_auth_snapshot(snapshot),
                        "action": "SESSION_EXPIRED: no QR/login window was opened. Reinitialization requires separate explicit user authorization.",
                    }, ensure_ascii=False, indent=2))
                    return 3
                else:
                    input("Complete QR/2FA verification in the visible browser, then press Enter...")
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(1000)

            snapshot = page_probe(page)
            if needs_human(snapshot):
                print(json.dumps({
                    "status": "human_verification_required",
                    "account": account_key,
                    "profile": str(profile),
                    "auth_state": "login_required",
                    "page": safe_auth_snapshot(snapshot),
                }, ensure_ascii=False, indent=2))
                return 3

            observed_account, identity_problem, _matched = read_account_identity_with_fallback(
                page, account_selector
            )
            auth_state, reason = classify_auth_state(
                snapshot, expected_account, observed_account
            )
            if auth_state != "authenticated":
                print(json.dumps({
                    "status": "session_state_unknown",
                    "account": account_key,
                    "profile": str(profile),
                    "auth_state": "unknown",
                    "reason": identity_problem or reason,
                    "account_identity_verified": False,
                    "page": safe_auth_snapshot(snapshot),
                    "action": "Do not use this session for draft work. Configure selectors.account_name from the actual authenticated WeChat dashboard and rerun the read-only status check.",
                }, ensure_ascii=False, indent=2))
                return 3

            modals = safe_modal_guard(page)
            verified_snapshot = page_probe(page)
            verified_name, identity_problem, _matched = read_account_identity_with_fallback(
                page, account_selector
            )
            final_state, final_reason = classify_auth_state(
                verified_snapshot, expected_account, verified_name
            )
            if final_state != "authenticated":
                print(json.dumps({
                    "status": "session_state_unknown",
                    "account": account_key,
                    "profile": str(profile),
                    "auth_state": "unknown",
                    "reason": identity_problem or final_reason,
                    "account_identity_verified": False,
                    "page": safe_auth_snapshot(verified_snapshot),
                    "modal_guard": [{"action": item.get("action"), "text": _redact_auth_text(item.get("text", ""), 160)} for item in modals],
                }, ensure_ascii=False, indent=2))
                return 3

            print(json.dumps({
                "status": "session_ready",
                "auth_state": "authenticated",
                "account_identity_verified": True,
                "account": account_key,
                "profile": str(profile),
                "headless": not (force_headed or used_headed_fallback),
                "headed_requested": force_headed,
                "headed_fallback": used_headed_fallback,
                "page": safe_auth_snapshot(verified_snapshot),
                "modal_guard": modals,
                "note": "Session and configured account identity verified; no article edit or publication was performed.",
            }, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({
                "status": "browser_error",
                "account": account_key,
                "profile": str(profile),
                "error": _redact_auth_text(str(exc), 500),
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass


def run_inspect_editor(account_key: str, accounts_config: Path | None, browser_config: Path,
                       headed: bool = False, no_interactive: bool = False) -> int:
    cfg = read_json(browser_config, default={})
    try:
        account = load_account(account_key, accounts_config)
    except WeChatError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
    if not profile.is_absolute():
        profile = ROOT / profile
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright is not installed. Install: python -m pip install -e ".[browser]"', file=sys.stderr)
        return 2
    with sync_playwright() as pw:
        context = None
        try:
            context = _start_context(pw, profile, headless=not headed)
            page = context.pages[0] if context.pages else context.new_page()
            inspection_target = validate_editor_url(cfg["editor_url"]) if cfg.get("editor_url") else "https://mp.weixin.qq.com/"
            page.goto(inspection_target, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
            if needs_human(page_probe(page)):
                if not headed:
                    context, page, blocked = _human_fallback(pw, context, page, profile, no_interactive)
                    if blocked:
                        print(json.dumps({"status":"human_verification_required","profile":str(profile),"action":"SESSION_EXPIRED: no QR/login window was opened. Reinitialization requires separate explicit user authorization."},ensure_ascii=False,indent=2))
                        return 3
                elif no_interactive or not sys.stdin.isatty():
                    print(json.dumps({"status":"human_verification_required","profile":str(profile),
                                      "action":"complete verification in a headed interactive session"},ensure_ascii=False,indent=2))
                    return 3
                else:
                    input("Complete QR/2FA verification in the visible browser, then press Enter...")
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(1000)
            target = validate_editor_url(cfg["editor_url"]) if cfg.get("editor_url") else None
            if target and target not in page.url:
                page.goto(target, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(800)
            report = inspect_editor_page(page)
            report["status"] = "editor_inspection_only"
            report["instruction"] = "Select exact selectors from candidates and save them in the local browser config; no content was changed."
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"status":"inspect_failed","error":str(exc)[:400]},ensure_ascii=False,indent=2),file=sys.stderr)
            return 2
        finally:
            if context is not None:
                try: context.close()
                except Exception: pass


def browser_draft_attempt_path(account_key: str, title: str, article_html: str) -> Path:
    key = sha256_text(account_key + "\\0" + title + "\\0" + article_html)
    return ROOT / "data" / "browser-draft-ledger" / (key + ".json")


def ensure_browser_draft_not_attempted(path: Path) -> None:
    if not path.exists():
        return
    previous = read_json(path)
    status = previous.get("status")
    if status in {"editing_started", "editing_interrupted", "submitting", "draft_saved_ui_confirmed", "outcome_unknown"}:
        raise RuntimeError(
            f"Browser draft with this account/title/content was already attempted ({status}); "
            f"inspect WeChat draft box and ledger before any retry: {path}"
        )


def write_browser_draft_attempt(path: Path, status: str, account_key: str,
                                title: str, article_html: str, detail: str = "") -> None:
    write_json(path, {
        "status": status,
        "account": account_key,
        "title": title,
        "content_sha256": sha256_text(article_html),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "detail": detail[:240],
    })


def run_draft(account_key: str, accounts_config: Path | None, browser_config: Path,
              article_path: Path, metadata_path: Path, no_interactive: bool = False) -> int:
    cfg = read_json(browser_config, default={})
    selectors = cfg.get("selectors", {})
    required = ("account_name", "title", "body", "save_draft")
    missing = [key for key in required if not selectors.get(key)]
    save_markers = cfg.get("save_success_markers")
    if (not cfg.get("editor_url") or not isinstance(save_markers, list) or
            not save_markers or not all(isinstance(x, str) and x.strip() for x in save_markers) or missing):
        print(json.dumps({"status":"configuration_incomplete","missing_selectors":missing,
                          "requires":["editor_url","save_success_markers"],
                          "hint":"Run inspect-editor, then configure exact selectors in the local browser config."},
                         ensure_ascii=False,indent=2),file=sys.stderr)
        return 2
    try:
        account = load_account(account_key, accounts_config)
        metadata = read_json(metadata_path)
        article_html = article_path.read_text(encoding="utf-8")
        validator = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "preflight.py"), str(article_path),
             "--metadata", str(metadata_path), "--account", account_key],
            capture_output=True, text=True
        )
        if validator.returncode != 0:
            raise ValueError("Preflight blocked browser draft creation: " + validator.stdout[-1200:])
        title = str(metadata.get("title","")).strip()
        if not title:
            raise ValueError("metadata.title is required")
        body_html = _article_body(article_html)
        hosts = tuple(cfg.get("allowed_image_hosts") or DEFAULT_IMAGE_HOSTS)
        validate_editor_url(cfg.get("editor_url", ""))
        expected_body_text = normalize_text(html_to_text(body_html))
        if not expected_body_text:
            raise ValueError("Article HTML has no readable body text")
        image_paths = validate_article_html(body_html, article_path.parent, hosts)
        if image_paths and not selectors.get("image_file_input"):
            raise ValueError("Local images are present but selectors.image_file_input is not configured")
        if metadata.get("author") and not selectors.get("author"):
            raise ValueError("metadata.author is set but selectors.author is not configured")
        if metadata.get("digest") and not selectors.get("digest"):
            raise ValueError("metadata.digest is set but selectors.digest is not configured")
    except (WeChatError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc),file=sys.stderr)
        return 2
    ledger_path = browser_draft_attempt_path(account_key, title, article_html)
    try:
        ensure_browser_draft_not_attempted(ledger_path)
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
    if not profile.is_absolute():
        profile = ROOT / profile
    context = None
    used_headed_fallback = False
    editing_started = False
    save_attempt_started = False
    stage = "launch"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright is not installed. Install: python -m pip install -e ".[browser]"', file=sys.stderr)
        return 2
    with sync_playwright() as pw:
        try:
            context = _start_context(pw, profile, headless=True)
            page = context.pages[0] if context.pages else context.new_page()
            stage = "open_editor"
            _guard_navigation(page, selectors)
            page.goto(cfg["editor_url"], wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1200)
            if needs_human(page_probe(page)):
                context, page, blocked = _human_fallback(pw, context, page, profile, no_interactive)
                used_headed_fallback = True
                if blocked:
                    print(json.dumps({"status":"human_verification_required","profile":str(profile),
                                      "action":"SESSION_EXPIRED: no QR/login window was opened. Reinitialization requires separate explicit user authorization."},
                                     ensure_ascii=False,indent=2))
                    return 3
                stage = "reopen_editor_after_verification"
                if cfg["editor_url"] not in page.url:
                    _guard_navigation(page, selectors)
                    page.goto(cfg["editor_url"], wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(800)
            if needs_human(page_probe(page)):
                raise RuntimeError("Human verification remains active")
            stage = "modal_guard"
            modal_result = safe_modal_guard(page)
            if any(item["action"] != "dismissed_known_notice" for item in modal_result):
                raise RuntimeError(f"Modal state is not safely cleared; no editor action is allowed: {modal_result}")
            state = _query_summary(page, selectors)
            if ((state.get("account_name") or {}).get("count") != 1 or
                    (state.get("account_name") or {}).get("visible") != 1):
                raise RuntimeError("Configured account_name selector must match exactly one visible account identity")
            verify_account_identity(str(account.get("display_name", "")),
                                    str((state.get("account_name") or {}).get("value") or ""))
            if (state.get("form_title") or {}).get("count") != 1 or (state.get("body") or {}).get("count") != 1:
                raise RuntimeError("Configured title/body selectors are not unique on the editor page")
            assert_editor_empty(state)
            write_browser_draft_attempt(ledger_path, "editing_started", account_key, title, article_html,
                                        "The new editor passed identity and empty-state checks; content entry is beginning")
            editing_started = True
            breaker = CircuitBreaker()
            stage = "fill_title"
            title_locator = _is_selector_unique_visible(page, selectors["title"], "title")
            breaker.run(stage, selectors["title"], lambda: title_locator.click(timeout=5000))
            assert_focus(page, selectors["title"])
            breaker.run(stage, selectors["title"], lambda: title_locator.fill(title, timeout=10000))
            current = _query_summary(page, selectors)
            assert_exact_readback(title, str((current.get("form_title") or {}).get("value") or ""), "title")
            stage = "fill_author"
            if metadata.get("author") and selectors.get("author"):
                author = _is_selector_unique_visible(page, selectors["author"], "author")
                breaker.run(stage, selectors["author"], lambda: author.click(timeout=5000))
                assert_focus(page, selectors["author"])
                breaker.run(stage, selectors["author"], lambda: author.fill(str(metadata["author"]), timeout=8000))
                current = _query_summary(page, selectors)
                assert_exact_readback(str(metadata["author"]), str((current.get("form_author") or {}).get("value") or ""), "author")
            stage = "fill_digest"
            if metadata.get("digest") and selectors.get("digest"):
                digest = _is_selector_unique_visible(page, selectors["digest"], "digest")
                breaker.run(stage, selectors["digest"], lambda: digest.click(timeout=5000))
                assert_focus(page, selectors["digest"])
                breaker.run(stage, selectors["digest"], lambda: digest.fill(str(metadata["digest"]), timeout=8000))
                current = _query_summary(page, selectors)
                assert_exact_readback(str(metadata["digest"]), str((current.get("form_digest") or {}).get("value") or ""), "digest")
            stage = "focus_body"
            body = _is_selector_unique_visible(page, selectors["body"], "body")
            breaker.run(stage, selectors["body"], lambda: body.click(timeout=5000))
            assert_focus(page, selectors["body"])
            stage = "paste_body_and_upload_images"
            fragments = LOCAL_IMAGE_RE.split(body_html)
            for fragment in fragments:
                if not fragment:
                    continue
                if LOCAL_IMAGE_RE.fullmatch(fragment):
                    raw_path = _img_attribute(fragment, "data-local-path")
                    if raw_path:
                        path = Path(raw_path).expanduser()
                        if not path.is_absolute():
                            path = article_path.parent / path
                        image_path = path.resolve()
                        assert_focus(page, selectors["body"])
                        try:
                            _upload_image_at_caret(page, selectors["body"], selectors["image_file_input"], image_path, hosts)
                        except Exception as exc:
                            raise BrowserStageError("upload_image", selectors["image_file_input"], 1, str(exc)[:300]) from exc
                    else:
                        assert_focus(page, selectors["body"])
                        try:
                            _write_clipboard_html(page, context, fragment)
                        except Exception as exc:
                            raise BrowserStageError("paste_remote_image", selectors["body"], 1, str(exc)[:300]) from exc
                else:
                    assert_focus(page, selectors["body"])
                    try:
                        _write_clipboard_html(page, context, fragment)
                    except Exception as exc:
                        raise BrowserStageError("paste_body", selectors["body"], 1, str(exc)[:300]) from exc
            expected = expected_body_text
            current = _query_summary(page, selectors)
            actual = normalize_text((current.get("body") or {}).get("text") or "")
            assert_text_readback(expected, actual, "body")
            stage = "save_draft"
            markers = list(cfg["save_success_markers"])
            body_text_before_save = page.evaluate("() => document.body?.innerText || ''")
            already_visible = present_save_markers(body_text_before_save, markers)
            if already_visible:
                raise RuntimeError(f"Save-success marker was already visible before the save click: {already_visible}")
            save_button = _is_selector_unique_visible(page, selectors["save_draft"], "save_draft")
            write_browser_draft_attempt(ledger_path, "submitting", account_key, title, article_html,
                                        "Save button click is about to be attempted")
            save_attempt_started = True
            try:
                save_button.click(timeout=8000)
            except Exception as exc:
                raise BrowserStageError("save_draft", selectors["save_draft"], 1, str(exc)[:300]) from exc
            try:
                page.wait_for_function(
                    "(markers) => markers.some(marker => (document.body?.innerText || '').includes(marker))",
                    arg=markers, timeout=int(cfg.get("save_timeout_ms", 20000))
                )
            except Exception as exc:
                raise BrowserStageError("save_draft_confirmation", selectors["save_draft"], 1,
                                        "Save may have been accepted but confirmation is unknown; do not retry blindly. " + str(exc)[:240]) from exc
            current = _query_summary(page, selectors)
            assert_text_readback(expected, str((current.get("body") or {}).get("text") or ""), "saved body")
            write_browser_draft_attempt(ledger_path, "draft_saved_ui_confirmed", account_key, title, article_html,
                                        "Configured WeChat UI save marker observed; API media_id not independently verified")
            print(json.dumps({
                "status":"draft_saved_ui_confirmed","account":account_key,"title":title,
                "profile":str(profile),"headless":not used_headed_fallback,
                "headed_fallback":used_headed_fallback,"body_text_chars":len(actual),
                "images_uploaded":len(image_paths),"image_urls":current.get("body_image_urls",[]),
                "modal_guard":modal_result,
                "note":"The UI displayed a configured save-success marker. This is a browser-side confirmation, not an independently verified API media_id."
            },ensure_ascii=False,indent=2))
            return 0
        except Exception as exc:
            if save_attempt_started:
                try:
                    write_browser_draft_attempt(ledger_path, "outcome_unknown", account_key, title, article_html,
                                                f"Save attempt did not reach a fully verified success state: {exc}")
                except Exception:
                    pass
            elif editing_started:
                try:
                    write_browser_draft_attempt(ledger_path, "editing_interrupted", account_key, title, article_html,
                                                f"Editor content entry stopped before confirmed save: {exc}")
                except Exception:
                    pass
            diagnostics = _save_diagnostics(page, account_key, stage, profile, selectors) if page else {}
            print(json.dumps({"status":"draft_failed","stage":stage,"error":str(exc)[:600],
                              "diagnostics":diagnostics,"profile":str(profile),
                              "note":"No publish or mass-send action was attempted. Inspect the preserved screenshot/profile before retrying."},
                             ensure_ascii=False,indent=2),file=sys.stderr)
            return 2
        finally:
            if context is not None:
                try: context.close()
                except Exception: pass


def run_extract_profile_card(account_key: str, accounts_config: Path | None,
                             collections_config: Path, browser_config: Path,
                             headed: bool = False, no_interactive: bool = False,
                             overwrite: bool = False) -> int:
    """Read-only extraction of one native profile card from the configured test draft."""
    try:
        account = load_account(account_key, accounts_config)
        collection_cfg = read_json(collections_config)
        account_cfg = collection_cfg.get("accounts", {}).get(account_key)
        if not account_cfg:
            raise ValueError(f"No collection settings for account key: {account_key}")
        appmsgid = str(account_cfg.get("source_appmsgid") or "").strip()
        if not appmsgid.isdigit():
            raise ValueError("The source test-draft appmsgid is missing or invalid")
        target_path = Path(account_cfg.get("profile_card_template") or "")
        if not target_path.parts or target_path.is_absolute():
            raise ValueError("The configured profile-card output path is invalid")
        target_path = (ROOT / target_path).resolve()
        if not target_path.is_relative_to((ROOT / "data").resolve()):
            raise ValueError("The profile-card template must be saved under the gitignored data/ directory")
        if target_path.exists() and not overwrite:
            print(json.dumps({
                "status": "already_exists",
                "account": account_key,
                "source_appmsgid": appmsgid,
                "profile_card_path": str(target_path),
                "action": "Inspect the existing local template; pass --overwrite only to replace it intentionally."
            }, ensure_ascii=False, indent=2))
            return 4
        browser_cfg = read_json(browser_config, default={})
    except Exception as exc:
        print(json.dumps({
            "status": "configuration_error",
            "account": account_key,
            "error_type": type(exc).__name__,
            "message": str(exc)[:300]
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    profile = Path(account.get("profile_dir") or f"data/browser-profiles/{account_key}")
    if not profile.is_absolute():
        profile = ROOT / profile
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print('Playwright is not installed. Install: python -m pip install -e ".[browser]"', file=sys.stderr)
        return 2

    context = None
    with sync_playwright() as pw:
        try:
            context = _start_context(pw, profile, headless=not headed)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://mp.weixin.qq.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1200)
            used_headed_fallback = False
            if needs_human(page_probe(page)):
                if not headed:
                    context, page, blocked = _human_fallback(pw, context, page, profile, no_interactive)
                    used_headed_fallback = True
                    if blocked:
                        print(json.dumps({
                            "status": "human_verification_required",
                            "account": account_key,
                            "action": "The explicitly requested headed maintenance session did not complete verification. No draft was changed; stop and request explicit reinitialization authorization before retrying."
                        }, ensure_ascii=False, indent=2))
                        return 3
                elif no_interactive or not sys.stdin.isatty():
                    print(json.dumps({
                        "status": "human_verification_required",
                        "account": account_key,
                        "action": "No QR/login window was opened. Reinitialization requires separate explicit user authorization."
                    }, ensure_ascii=False, indent=2))
                    return 3
                else:
                    input("Complete QR/2FA verification in the visible browser, then press Enter...")
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(1000)

            token = page.evaluate("""() => {
              const current = new URL(location.href).searchParams.get("token");
              if (current) return current;
              for (const link of document.querySelectorAll('a[href*="token="]')) {
                try {
                  const value = new URL(link.href, location.href).searchParams.get("token");
                  if (value) return value;
                } catch (_) {}
              }
              return "";
            }""")
            if not token:
                print(json.dumps({
                    "status": "session_token_unavailable",
                    "account": account_key,
                    "action": "Run browser_control.py status for this account and confirm the official-account session is ready."
                }, ensure_ascii=False, indent=2))
                return 3

            editor_query = urlencode({
                "t": "media/appmsg_edit",
                "action": "edit",
                "type": "77",
                "appmsgid": appmsgid,
                "isMul": "1",
                "replaceScene": "0",
                "isSend": "0",
                "isFreePublish": "0",
                "token": token,
                "lang": "zh_CN",
            })
            editor_url = "https://mp.weixin.qq.com/cgi-bin/appmsg?" + editor_query
            page.goto(editor_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1400)
            opened_appmsgid = parse_qs(urlsplit(page.url).query).get("appmsgid", [""])[0]
            if opened_appmsgid != appmsgid:
                print(json.dumps({
                    "status": "source_draft_not_opened",
                    "account": account_key,
                    "source_appmsgid": appmsgid,
                    "action": "The configured test draft did not open in the authenticated account; verify the draft exists and the correct profile is selected."
                }, ensure_ascii=False, indent=2))
                return 3
            if needs_human(page_probe(page)):
                print(json.dumps({
                    "status": "human_verification_required",
                    "account": account_key,
                    "action": "The editor requested human verification; no page content was changed."
                }, ensure_ascii=False, indent=2))
                return 3

            selectors = browser_cfg.get("selectors", {})
            account_selector = selectors.get("account_name", "")
            body_selector = selectors.get("profile_card_body") or selectors.get("body", "")
            if not account_selector or not body_selector:
                report = inspect_editor_page(page)
                print(json.dumps({
                    "status": "selectors_required",
                    "account": account_key,
                    "source_appmsgid": appmsgid,
                    "candidates": report.get("candidates", []),
                    "frames": report.get("frames", []),
                    "required_local_browser_selectors": ["account_name", "profile_card_body (or body)"],
                    "instruction": "Set these two selectors in config/browser.json from this authenticated editor page, then rerun. No draft content was changed."
                }, ensure_ascii=False, indent=2))
                return 4

            account_locator = page.locator(account_selector)
            if account_locator.count() != 1 or not account_locator.is_visible():
                raise ValueError("Configured account_name selector is not unique and visible")
            observed_account = normalize_text(account_locator.evaluate(
                "(el) => ('value' in el ? el.value : (el.innerText || el.textContent || ''))"
            ))
            verify_account_identity(str(account.get("display_name") or ""), observed_account)

            body_locator = page.locator(body_selector)
            if body_locator.count() != 1 or not body_locator.is_visible():
                raise ValueError("Configured body selector is not unique and visible; iframe editors need a frame-aware adapter")
            body_html = body_locator.evaluate("(el) => el.innerHTML")
            card_html = extract_native_profile_card(body_html)

            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(card_html + "\n", encoding="utf-8")
            import hashlib
            digest = hashlib.sha256(card_html.encode("utf-8")).hexdigest()
            manifest = {
                "account_key": account_key,
                "account_display_name": account.get("display_name"),
                "source_appmsgid": appmsgid,
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "sha256": digest,
                "template_path": str(target_path.relative_to(ROOT)),
                "status": "captured_from_authenticated_test_draft",
                "secrets_stored": False,
            }
            write_json(target_path.with_suffix(".json"), manifest)
            print(json.dumps({
                "status": "profile_card_captured",
                "account": account_key,
                "source_appmsgid": appmsgid,
                "profile_card_path": str(target_path),
                "sha256": digest,
                "headless_fallback_used": used_headed_fallback,
                "page_modified": False
            }, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({
                "status": "profile_card_capture_failed",
                "account": account_key,
                "error_type": type(exc).__name__,
                "message": "Inspect the account session, browser selectors, and editor frame layout. No publication or save action was issued."
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass




def main() -> int:
    parser = argparse.ArgumentParser(description="Headless-first, guarded WeChat browser automation")
    sub = parser.add_subparsers(dest="cmd", required=True)
    status = sub.add_parser("status")
    status.add_argument("--account", required=True)
    status.add_argument("--accounts-config")
    status.add_argument("--browser-config", default=str(ROOT / "config" / "browser.json"))
    status.add_argument("--headed", action="store_true")
    status.add_argument("--no-interactive", action="store_true")
    status.set_defaults(func=lambda a: run_status(
        a.account,
        Path(a.accounts_config) if a.accounts_config else None,
        a.headed,
        a.no_interactive,
        Path(a.browser_config),
    ))
    inspect = sub.add_parser("inspect-editor")
    inspect.add_argument("--account", required=True)
    inspect.add_argument("--accounts-config")
    inspect.add_argument("--browser-config", default=str(ROOT / "config/browser.json"))
    inspect.add_argument("--headed", action="store_true")
    inspect.add_argument("--no-interactive", action="store_true")
    inspect.set_defaults(func=lambda a: run_inspect_editor(a.account,
        Path(a.accounts_config) if a.accounts_config else None, Path(a.browser_config), a.headed, a.no_interactive))
    draft = sub.add_parser("draft")
    draft.add_argument("--account", required=True)
    draft.add_argument("--accounts-config")
    draft.add_argument("--browser-config", default=str(ROOT / "config/browser.json"))
    draft.add_argument("--article", required=True)
    draft.add_argument("--metadata", required=True)
    draft.add_argument("--no-interactive", action="store_true")
    draft.set_defaults(func=lambda a: run_draft(a.account, Path(a.accounts_config) if a.accounts_config else None,
        Path(a.browser_config), Path(a.article), Path(a.metadata), a.no_interactive))
    capture = sub.add_parser("extract-profile-card")
    capture.add_argument("--account", required=True)
    capture.add_argument("--accounts-config")
    capture.add_argument("--collections-config", default=str(ROOT / "config" / "collections.json"))
    capture.add_argument("--browser-config", default=str(ROOT / "config" / "browser.json"))
    capture.add_argument("--headed", action="store_true")
    capture.add_argument("--no-interactive", action="store_true")
    capture.add_argument("--overwrite", action="store_true")
    capture.set_defaults(func=lambda a: run_extract_profile_card(
        a.account, Path(a.accounts_config) if a.accounts_config else None,
        Path(a.collections_config), Path(a.browser_config), a.headed, a.no_interactive, a.overwrite))
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
